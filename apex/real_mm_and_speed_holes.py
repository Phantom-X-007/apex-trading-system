"""Real Two-Sided Market-Making (H3) and Speed Holes (H14 Backrun, H15 Cross-Chain
Congestion Gaps, H16 Slow Prediction Markets) — Wave 23-B (Track E #4-#5, Pure Lane A).

Pure offline / paper-shadow research, quoting & pricing engine:
``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``.
Zero ``apex.live`` imports, zero network I/O, zero key/signing imports, zero
wall-clock reads, exact ``decimal.Decimal`` arithmetic, fail-closed validation.

Hard Line 1 Invariants (Non-Negotiable)
---------------------------------------
1. **H3 Real Two-Sided Market-Making (``xyz_mm`` #274, ``leadlag_mm`` #273,
   ``maker_46_243`` #293, PumpSwap/Raydium pools):** Genuine two-sided post-only
   liquidity at our own risk. Strictly enforces ``bid < ask``, post-only
   non-crossing against both the public touch and our own resting opposite side,
   and ``no_wash_self_match = True`` (any self-matched fill fails closed).
2. **H14 Post-Swap Backrun Arbitrage:** Backrun-only clean MEV closing pool
   dislocation *after* an observed swap (``is_backrun_only = True``; any
   non-backrun / frontrun flag fails closed). Exact CPMM & CLMM closed-form
   sizing, Jito/PGA tip cap, and zero-capital net profit after all fees & tip.
3. **H15 Cross-Chain Bridge-Congestion Gap (``dex_twins`` #276 & canonical
   tokens/stablecoins):** Executable bid/ask divergence net of trailing basis,
   trade fees, variable & fixed bridge/rebalance costs, and dual-leg capital
   carry over ``bridge_delay_min``. Fails closed on paused bridges or excessive
   congestion.
4. **H16 Slow Prediction Markets (Polymarket & Kalshi):** Strictly **public
   official data only** (``source_visibility == "PUBLIC_OFFICIAL"`` and
   ``is_publicly_verifiable is True``; any non-public, leaked, insider, or
   unverified source fails closed immediately).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import random
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import (
    ROUND_CEILING,
    ROUND_DOWN,
    ROUND_FLOOR,
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from typing import Any

# ---------------------------------------------------------------------------
# Module-level lane & safety boundaries
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
SCHEMA = "apex.real_mm_and_speed_holes.w23b.v1"

_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_TWO = _D("2")
_HUNDRED = _D("100")
_BPS = _D("10000")
_MINUTES_PER_YEAR = _D("525600")  # 365 * 24 * 60
_USD_QUANT = _D("0.01")
_BP_QUANT = _D("0.0001")
_RATE_QUANT = _D("1e-8")
_PROB_QUANT = _D("1e-12")
_MAX_EPOCH_MS = 253_402_300_799_999

_CTX = Context(
    prec=50,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)

H3_PROFILES = frozenset({"xyz_mm", "leadlag_mm", "maker_46_243", "pumpswap_raydium_mm"})
H14_POOL_TYPES = frozenset({"CPMM", "CLMM"})
H15_EVENT_KINDS = frozenset({"cross_chain_token", "stablecoin_bridge", "dex_twins"})
H16_VENUES = frozenset({"polymarket", "kalshi"})
H16_ALLOWED_VISIBILITY = "PUBLIC_OFFICIAL"
H16_FEED_CATEGORIES = frozenset({
    "OFFICIAL_WEATHER_STATION",
    "OFFICIAL_SPORTS_FEED",
    "OFFICIAL_RESULTS_PAGE",
    "OFFICIAL_MACRO_RELEASE",
    "OFFICIAL_ONCHAIN_FINALITY",
})

SAMPLE_DECISION_TS_MS = 1_795_953_600_000  # 2026-11-29T12:00:00Z


class MMSpeedHolesValidationError(ValueError):
    """Fail-closed validation error for H3, H14, H15, and H16 calculations."""


# ---------------------------------------------------------------------------
# Strict Decimal, clock & canonical JSON helpers (fail-closed)
# ---------------------------------------------------------------------------


def _strict_decimal(value: Any, field: str) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float) or not isinstance(value, (Decimal, int, str)):
        raise MMSpeedHolesValidationError(
            f"{field} must be a finite Decimal/int/str (floats and bools are forbidden)"
        )
    if isinstance(value, str):
        raw: Any = value.strip()
        if not raw:
            raise MMSpeedHolesValidationError(f"{field} cannot be an empty string")
    else:
        raw = value
    try:
        num = Decimal(raw)
    except (InvalidOperation, ValueError) as exc:
        raise MMSpeedHolesValidationError(f"{field} is not a valid Decimal: {value!r}") from exc
    if not num.is_finite() or (num != _ZERO and abs(num.adjusted()) > 999):
        raise MMSpeedHolesValidationError(f"{field} must be a finite Decimal within safe range")
    return _ZERO if num == _ZERO else num


def _strict_positive(value: Any, field: str) -> Decimal:
    num = _strict_decimal(value, field)
    if num <= _ZERO:
        raise MMSpeedHolesValidationError(f"{field} must be strictly positive")
    return num


def _strict_nonneg(value: Any, field: str) -> Decimal:
    num = _strict_decimal(value, field)
    if num < _ZERO:
        raise MMSpeedHolesValidationError(f"{field} must be non-negative")
    return num


def _strict_unit(value: Any, field: str) -> Decimal:
    num = _strict_decimal(value, field)
    if num < _ZERO or num > _ONE:
        raise MMSpeedHolesValidationError(f"{field} must lie in [0, 1]")
    return num


def _strict_open_unit(value: Any, field: str) -> Decimal:
    num = _strict_decimal(value, field)
    if num <= _ZERO or num >= _ONE:
        raise MMSpeedHolesValidationError(f"{field} must lie strictly inside (0, 1)")
    return num


def _strict_int(
    value: Any,
    field: str,
    min_val: int = 0,
    max_val: int = _MAX_EPOCH_MS,
) -> int:
    if type(value) is not int:
        raise MMSpeedHolesValidationError(f"{field} must be an exact int (got {type(value).__name__})")
    if value < min_val or value > max_val:
        raise MMSpeedHolesValidationError(f"{field} out of bounds [{min_val}, {max_val}]: {value}")
    return value


def _strict_bool(value: Any, field: str) -> bool:
    if type(value) is not bool:
        raise MMSpeedHolesValidationError(f"{field} must be an exact bool (got {type(value).__name__})")
    return value


def _strict_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise MMSpeedHolesValidationError(f"{field} must be a non-empty string")
    return value.strip()


def _check_freshness(
    event_ts_ms: int,
    decision_ts_ms: int,
    max_age_ms: int,
    field: str,
) -> int:
    if event_ts_ms > decision_ts_ms:
        raise MMSpeedHolesValidationError(
            f"{field} ({event_ts_ms}) lies after decision_ts_ms ({decision_ts_ms}): lookahead rejected"
        )
    age_ms = decision_ts_ms - event_ts_ms
    if age_ms > max_age_ms:
        raise MMSpeedHolesValidationError(
            f"{field} is stale (age {age_ms} ms > max_age_ms {max_age_ms} ms)"
        )
    return age_ms


def _dec_ln(x: Decimal) -> Decimal:
    with localcontext(_CTX):
        return x.ln()


def _dec_sqrt(x: Decimal) -> Decimal:
    with localcontext(_CTX):
        return x.sqrt()


def _floor_to_step(value: Decimal, step: Decimal) -> Decimal:
    with localcontext(_CTX):
        ticks = (value / step).to_integral_value(rounding=ROUND_FLOOR)
        out = ticks * step
        return _ZERO if out == _ZERO else out


def _ceil_to_step(value: Decimal, step: Decimal) -> Decimal:
    with localcontext(_CTX):
        ticks = (value / step).to_integral_value(rounding=ROUND_CEILING)
        out = ticks * step
        return _ZERO if out == _ZERO else out


def _q_usd(value: Decimal, rounding: str = ROUND_HALF_EVEN) -> Decimal:
    with localcontext(_CTX):
        out = value.quantize(_USD_QUANT, rounding=rounding)
        return _ZERO if out == _ZERO else out


def _q_bp(value: Decimal) -> Decimal:
    with localcontext(_CTX):
        out = value.quantize(_BP_QUANT, rounding=ROUND_HALF_EVEN)
        return _ZERO if out == _ZERO else out


def _q_rate(value: Decimal) -> Decimal:
    with localcontext(_CTX):
        out = value.quantize(_RATE_QUANT, rounding=ROUND_HALF_EVEN)
        return _ZERO if out == _ZERO else out


def _q_prob(value: Decimal) -> Decimal:
    with localcontext(_CTX):
        out = value.quantize(_PROB_QUANT, rounding=ROUND_HALF_EVEN)
        return _ZERO if out == _ZERO else out


def _dec_str(value: Decimal) -> str:
    with localcontext(_CTX):
        if value == _ZERO:
            return "0"
        norm = value.normalize()
        rendered = format(norm, "f")
        if "." in rendered:
            rendered = rendered.rstrip("0").rstrip(".")
        return "0" if rendered in ("", "-0") else rendered


def _canonicalize(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return _dec_str(obj)
    if isinstance(obj, bool) or obj is None or isinstance(obj, (int, str)):
        return obj
    if isinstance(obj, float):
        raise MMSpeedHolesValidationError("float encountered during canonicalization")
    if isinstance(obj, Mapping):
        return {str(k): _canonicalize(obj[k]) for k in sorted(obj.keys(), key=str)}
    if isinstance(obj, (list, tuple)):
        return [_canonicalize(item) for item in obj]
    raise MMSpeedHolesValidationError(f"unsupported type in canonical payload: {type(obj).__name__}")


def _sha256_canonical(payload: Mapping[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k != "snapshot_sha256"}
    encoded = json.dumps(
        _canonicalize(body),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _prefix_sha256(encoded_items: Sequence[str]) -> str:
    h = hashlib.sha256()
    for item in encoded_items:
        b = item.encode("utf-8")
        h.update(len(b).to_bytes(4, "big"))
        h.update(b)
    return h.hexdigest()


# ===========================================================================
# H3: REAL TWO-SIDED MARKET-MAKING (xyz_mm #274, leadlag_mm #273, maker_46_243 #293)
# ===========================================================================


@dataclass(frozen=True)
class H3FillRecord:
    """Single own passive fill used for causal maker P&L & markout attribution."""

    fill_id: str
    side: str
    qty: Decimal
    fill_price: Decimal
    ref_mid: Decimal
    markout_mid: Decimal
    maker_fee_bp: Decimal
    fill_ts_ms: int
    markout_ts_ms: int
    counterparty_is_self: bool = False


@dataclass(frozen=True)
class H3MarketState:
    """Public book & own-inventory state for H3 real two-sided quoting."""

    symbol: str
    venue: str
    profile: str
    best_bid: Decimal
    best_ask: Decimal
    tick_size: Decimal
    lot_size: Decimal
    sigma_per_sqrt_s: Decimal
    kappa: Decimal
    inventory_units: Decimal
    maker_fee_bp: Decimal
    taker_fee_bp: Decimal
    quote_ts_ms: int
    min_notional_usd: Decimal = _D("10")
    lead_venue_move_bp: Decimal = _ZERO
    jump_vol_ratio: Decimal = _ONE
    vpin_toxicity: Decimal = _ZERO
    resting_own_bid: Decimal | None = None
    resting_own_ask: Decimal | None = None
    recent_fills: tuple[H3FillRecord, ...] = ()


@dataclass(frozen=True)
class H3QuoterConfig:
    """Risk, Avellaneda-Stoikov, inventory-cap, and toxic-flow parameters for H3."""

    risk_aversion_gamma: Decimal = _D("100")
    horizon_seconds: Decimal = _D("60")
    max_inventory_usd: Decimal = _D("25000")
    soft_inventory_frac: Decimal = _D("0.60")
    base_quote_notional_usd: Decimal = _D("2500")
    min_half_spread_bp: Decimal = _D("1.5")
    fee_buffer_multiplier: Decimal = _ONE
    lead_widen_threshold_bp: Decimal = _D("1.0")
    lead_pull_threshold_bp: Decimal = _D("2.0")
    jump_widen_ratio: Decimal = _D("2.0")
    jump_pull_ratio: Decimal = _D("4.0")
    vpin_widen_threshold: Decimal = _D("0.55")
    vpin_pull_threshold: Decimal = _D("0.80")
    toxicity_widen_slope: Decimal = _D("2.0")
    max_quote_age_ms: int = 5_000
    enforce_post_only: bool = True


def _validate_h3_cfg(cfg: H3QuoterConfig | None) -> H3QuoterConfig:
    c = H3QuoterConfig() if cfg is None else cfg
    if not isinstance(c, H3QuoterConfig):
        raise MMSpeedHolesValidationError("h3_cfg must be an H3QuoterConfig instance")
    gamma = _strict_positive(c.risk_aversion_gamma, "h3_cfg.risk_aversion_gamma")
    horizon = _strict_positive(c.horizon_seconds, "h3_cfg.horizon_seconds")
    max_inv = _strict_positive(c.max_inventory_usd, "h3_cfg.max_inventory_usd")
    soft_frac = _strict_open_unit(c.soft_inventory_frac, "h3_cfg.soft_inventory_frac")
    base_ntl = _strict_positive(c.base_quote_notional_usd, "h3_cfg.base_quote_notional_usd")
    min_hs = _strict_nonneg(c.min_half_spread_bp, "h3_cfg.min_half_spread_bp")
    fee_mult = _strict_nonneg(c.fee_buffer_multiplier, "h3_cfg.fee_buffer_multiplier")
    lead_widen = _strict_nonneg(c.lead_widen_threshold_bp, "h3_cfg.lead_widen_threshold_bp")
    lead_pull = _strict_positive(c.lead_pull_threshold_bp, "h3_cfg.lead_pull_threshold_bp")
    if lead_widen > lead_pull:
        raise MMSpeedHolesValidationError("h3_cfg.lead_widen_threshold_bp must be <= lead_pull_threshold_bp")
    jump_widen = _strict_positive(c.jump_widen_ratio, "h3_cfg.jump_widen_ratio")
    if jump_widen < _ONE:
        raise MMSpeedHolesValidationError("h3_cfg.jump_widen_ratio must be >= 1")
    jump_pull = _strict_positive(c.jump_pull_ratio, "h3_cfg.jump_pull_ratio")
    if jump_pull <= jump_widen:
        raise MMSpeedHolesValidationError("h3_cfg.jump_pull_ratio must be > jump_widen_ratio")
    vpin_widen = _strict_unit(c.vpin_widen_threshold, "h3_cfg.vpin_widen_threshold")
    vpin_pull = _strict_unit(c.vpin_pull_threshold, "h3_cfg.vpin_pull_threshold")
    if vpin_pull <= vpin_widen:
        raise MMSpeedHolesValidationError("h3_cfg.vpin_pull_threshold must be > vpin_widen_threshold")
    tox_slope = _strict_nonneg(c.toxicity_widen_slope, "h3_cfg.toxicity_widen_slope")
    max_age = _strict_int(c.max_quote_age_ms, "h3_cfg.max_quote_age_ms", 1)
    post_only = _strict_bool(c.enforce_post_only, "h3_cfg.enforce_post_only")
    if not post_only:
        raise MMSpeedHolesValidationError(
            "H3 Hard Line 1 invariant requires enforce_post_only=True (genuine passive liquidity only)"
        )
    return H3QuoterConfig(
        risk_aversion_gamma=gamma,
        horizon_seconds=horizon,
        max_inventory_usd=max_inv,
        soft_inventory_frac=soft_frac,
        base_quote_notional_usd=base_ntl,
        min_half_spread_bp=min_hs,
        fee_buffer_multiplier=fee_mult,
        lead_widen_threshold_bp=lead_widen,
        lead_pull_threshold_bp=lead_pull,
        jump_widen_ratio=jump_widen,
        jump_pull_ratio=jump_pull,
        vpin_widen_threshold=vpin_widen,
        vpin_pull_threshold=vpin_pull,
        toxicity_widen_slope=tox_slope,
        max_quote_age_ms=max_age,
        enforce_post_only=post_only,
    )


def _compute_h3_pnl_attribution(
    fills: Sequence[H3FillRecord],
    decision_ts_ms: int,
) -> dict[str, Any]:
    total_notional = _ZERO
    spread_capture = _ZERO
    markout_pnl = _ZERO
    fee_pnl = _ZERO
    seen_ids: set[str] = set()

    with localcontext(_CTX):
        for idx, fill in enumerate(fills):
            if not isinstance(fill, H3FillRecord):
                raise MMSpeedHolesValidationError(f"recent_fills[{idx}] must be H3FillRecord")
            fid = _strict_str(fill.fill_id, f"recent_fills[{idx}].fill_id")
            if fid in seen_ids:
                raise MMSpeedHolesValidationError(f"duplicate fill_id in recent_fills: {fid}")
            seen_ids.add(fid)
            is_self = _strict_bool(fill.counterparty_is_self, f"recent_fills[{idx}].counterparty_is_self")
            if is_self:
                raise MMSpeedHolesValidationError(
                    f"Hard Line 1 violation: self-matched / wash fill rejected (fill_id={fid})"
                )
            side = _strict_str(fill.side, f"recent_fills[{idx}].side").upper()
            if side not in ("BUY", "SELL"):
                raise MMSpeedHolesValidationError(f"recent_fills[{idx}].side must be BUY or SELL")
            qty = _strict_positive(fill.qty, f"recent_fills[{idx}].qty")
            fpx = _strict_positive(fill.fill_price, f"recent_fills[{idx}].fill_price")
            rmid = _strict_positive(fill.ref_mid, f"recent_fills[{idx}].ref_mid")
            mmid = _strict_positive(fill.markout_mid, f"recent_fills[{idx}].markout_mid")
            fee_bp = _strict_decimal(fill.maker_fee_bp, f"recent_fills[{idx}].maker_fee_bp")
            if abs(fee_bp) > _D("500"):
                raise MMSpeedHolesValidationError(f"recent_fills[{idx}].maker_fee_bp out of sane bounds")
            fts = _strict_int(fill.fill_ts_ms, f"recent_fills[{idx}].fill_ts_ms")
            mts = _strict_int(fill.markout_ts_ms, f"recent_fills[{idx}].markout_ts_ms")
            if fts > mts or mts > decision_ts_ms:
                raise MMSpeedHolesValidationError(
                    f"recent_fills[{idx}] violates causal order fill_ts_ms <= markout_ts_ms <= decision_ts_ms"
                )
            sign = _ONE if side == "BUY" else -_ONE
            notional = qty * fpx
            total_notional += notional
            spread_capture += sign * qty * (rmid - fpx)
            markout_pnl += sign * qty * (mmid - rmid)
            fee_pnl += -(notional * fee_bp / _BPS)

        net_pnl = spread_capture + markout_pnl + fee_pnl
        adverse_selection_cost = -markout_pnl
        if total_notional > _ZERO:
            spread_capture_bp = (spread_capture / total_notional) * _BPS
            markout_pnl_bp = (markout_pnl / total_notional) * _BPS
            fee_pnl_bp = (fee_pnl / total_notional) * _BPS
            net_pnl_bp = (net_pnl / total_notional) * _BPS
        else:
            spread_capture_bp = _ZERO
            markout_pnl_bp = _ZERO
            fee_pnl_bp = _ZERO
            net_pnl_bp = _ZERO

    return {
        "fill_count": len(fills),
        "total_notional_usd": _q_usd(total_notional),
        "spread_capture_usd": _q_usd(spread_capture),
        "markout_pnl_usd": _q_usd(markout_pnl),
        "adverse_selection_cost_usd": _q_usd(adverse_selection_cost),
        "maker_fee_rebate_pnl_usd": _q_usd(fee_pnl),
        "net_pnl_usd": _q_usd(net_pnl),
        "spread_capture_bp": _q_bp(spread_capture_bp),
        "markout_pnl_bp": _q_bp(markout_pnl_bp),
        "maker_fee_rebate_bp": _q_bp(fee_pnl_bp),
        "net_pnl_bp": _q_bp(net_pnl_bp),
        "no_wash_self_match_verified": True,
    }


def compute_h3_two_sided_quotes(
    state: H3MarketState,
    decision_ts_ms: int,
    *,
    cfg: H3QuoterConfig | None = None,
) -> dict[str, Any]:
    """Compute H3 Avellaneda-Stoikov inventory-skewed post-only two-sided quotes.

    Covers ``xyz_mm`` (#274), ``leadlag_mm`` (#273), ``maker_46_243`` (#293), and
    new PumpSwap/Raydium pools. Strictly enforces ``bid < ask``, post-only
    non-crossing, hard inventory caps, toxic-flow pull/widen guards, and
    ``no_wash_self_match = True``.
    """
    if not isinstance(state, H3MarketState):
        raise MMSpeedHolesValidationError("state must be an H3MarketState instance")
    now_ms = _strict_int(decision_ts_ms, "decision_ts_ms")
    c = _validate_h3_cfg(cfg)

    symbol = _strict_str(state.symbol, "state.symbol")
    venue = _strict_str(state.venue, "state.venue")
    profile = _strict_str(state.profile, "state.profile")
    if profile not in H3_PROFILES:
        raise MMSpeedHolesValidationError(
            f"state.profile must be one of {sorted(H3_PROFILES)} (got {profile!r})"
        )

    best_bid = _strict_positive(state.best_bid, "state.best_bid")
    best_ask = _strict_positive(state.best_ask, "state.best_ask")
    if best_bid >= best_ask:
        raise MMSpeedHolesValidationError(
            f"crossed or locked input book: best_bid ({best_bid}) >= best_ask ({best_ask})"
        )
    tick_size = _strict_positive(state.tick_size, "state.tick_size")
    lot_size = _strict_positive(state.lot_size, "state.lot_size")
    min_notional = _strict_nonneg(state.min_notional_usd, "state.min_notional_usd")
    sigma = _strict_nonneg(state.sigma_per_sqrt_s, "state.sigma_per_sqrt_s")
    kappa = _strict_positive(state.kappa, "state.kappa")
    inv_units = _strict_decimal(state.inventory_units, "state.inventory_units")
    maker_fee_bp = _strict_decimal(state.maker_fee_bp, "state.maker_fee_bp")
    taker_fee_bp = _strict_nonneg(state.taker_fee_bp, "state.taker_fee_bp")
    if abs(maker_fee_bp) > _D("500"):
        raise MMSpeedHolesValidationError("state.maker_fee_bp out of sane bounds [-500, 500]")
    quote_ts = _strict_int(state.quote_ts_ms, "state.quote_ts_ms")
    quote_age_ms = _check_freshness(quote_ts, now_ms, c.max_quote_age_ms, "state.quote_ts_ms")
    lead_move_bp = _strict_decimal(state.lead_venue_move_bp, "state.lead_venue_move_bp")
    jump_ratio = _strict_nonneg(state.jump_vol_ratio, "state.jump_vol_ratio")
    vpin = _strict_unit(state.vpin_toxicity, "state.vpin_toxicity")

    own_bid = None if state.resting_own_bid is None else _strict_positive(state.resting_own_bid, "state.resting_own_bid")
    own_ask = None if state.resting_own_ask is None else _strict_positive(state.resting_own_ask, "state.resting_own_ask")
    if own_bid is not None and own_ask is not None and own_bid >= own_ask:
        raise MMSpeedHolesValidationError(
            f"Hard Line 1 self-cross guard: resting_own_bid ({own_bid}) >= resting_own_ask ({own_ask})"
        )

    pnl_attr = _compute_h3_pnl_attribution(state.recent_fills, now_ms)

    with localcontext(_CTX):
        mid = (best_bid + best_ask) / _TWO
        market_half_spread_rel = (best_ask - best_bid) / (_TWO * mid)
        market_spread_bp = ((best_ask - best_bid) / mid) * _BPS

        inv_notional = inv_units * mid
        raw_inv_ratio = inv_notional / c.max_inventory_usd
        # Clamp q to [-1, 1] inside reservation price shift so over-cap inventory cannot invert price
        q_clamped = max(-_ONE, min(_ONE, raw_inv_ratio))

        var_tau = sigma * sigma * c.horizon_seconds
        skew_rel = q_clamped * c.risk_aversion_gamma * var_tau
        # Cap reservation price shift to < 25% of mid to guarantee strictly positive quotes
        if abs(skew_rel) >= _D("0.25"):
            skew_rel = _D("0.25") if skew_rel > _ZERO else -_D("0.25")
        reservation_price = mid * (_ONE - skew_rel)

        # Avellaneda-Stoikov optimal relative half-spread:
        # delta_AS = 0.5 * gamma * sigma^2 * tau + (1 / gamma) * ln(1 + gamma / kappa)
        as_half_spread_rel = (
            (_D("0.5") * c.risk_aversion_gamma * var_tau)
            + (_dec_ln(_ONE + (c.risk_aversion_gamma / kappa)) / c.risk_aversion_gamma)
        )

        # Positive maker fee adds a protective spread floor; negative rebate lowers floor only to min_half_spread_bp
        positive_fee_bp = max(_ZERO, maker_fee_bp)
        fee_floor_rel = (positive_fee_bp * c.fee_buffer_multiplier) / _BPS
        min_floor_rel = c.min_half_spread_bp / _BPS
        base_half_spread_rel = max(as_half_spread_rel, min_floor_rel + fee_floor_rel, market_half_spread_rel)

        # Toxic-flow / jump-volatility / lead-lag adverse-selection guard
        guard_reasons: list[str] = []
        widen_mult = _ONE
        pull_bid = False
        pull_ask = False

        if jump_ratio >= c.jump_pull_ratio:
            pull_bid = True
            pull_ask = True
            guard_reasons.append("JUMP_VOL_PULL_BOTH")
        elif jump_ratio > c.jump_widen_ratio:
            jump_excess = (jump_ratio - c.jump_widen_ratio) / (c.jump_pull_ratio - c.jump_widen_ratio)
            widen_mult += jump_excess * c.toxicity_widen_slope
            guard_reasons.append("JUMP_VOL_WIDEN")

        if vpin >= c.vpin_pull_threshold:
            pull_bid = True
            pull_ask = True
            guard_reasons.append("VPIN_TOXICITY_PULL_BOTH")
        elif vpin > c.vpin_widen_threshold:
            vpin_excess = (vpin - c.vpin_widen_threshold) / (c.vpin_pull_threshold - c.vpin_widen_threshold)
            widen_mult += vpin_excess * c.toxicity_widen_slope
            guard_reasons.append("VPIN_TOXICITY_WIDEN")

        abs_lead = abs(lead_move_bp)
        if lead_move_bp >= c.lead_pull_threshold_bp:
            pull_ask = True
            guard_reasons.append("LEAD_LAG_UP_PULL_ASK")
        elif lead_move_bp <= -c.lead_pull_threshold_bp:
            pull_bid = True
            guard_reasons.append("LEAD_LAG_DOWN_PULL_BID")
        elif abs_lead >= c.lead_widen_threshold_bp and c.lead_pull_threshold_bp > c.lead_widen_threshold_bp:
            lead_excess = (abs_lead - c.lead_widen_threshold_bp) / (
                c.lead_pull_threshold_bp - c.lead_widen_threshold_bp
            )
            widen_mult += lead_excess * c.toxicity_widen_slope
            guard_reasons.append("LEAD_LAG_WIDEN")

        effective_half_spread_rel = base_half_spread_rel * widen_mult
        raw_bid = reservation_price * (_ONE - effective_half_spread_rel)
        raw_ask = reservation_price * (_ONE + effective_half_spread_rel)

        # Post-only & own-resting self-cross price caps
        max_passive_bid = best_ask - tick_size
        if own_ask is not None:
            max_passive_bid = min(max_passive_bid, own_ask - tick_size)
        min_passive_ask = best_bid + tick_size
        if own_bid is not None:
            min_passive_ask = max(min_passive_ask, own_bid + tick_size)

        ref_bid = _floor_to_step(min(raw_bid, max_passive_bid), tick_size)
        ref_ask = _ceil_to_step(max(raw_ask, min_passive_ask), tick_size)

        # Strict bid < ask invariant (widen outward if tick rounding touched)
        if ref_bid >= ref_ask:
            ref_bid = _floor_to_step(min(ref_bid, max_passive_bid), tick_size)
            ref_ask = _ceil_to_step(max(ref_ask, min_passive_ask, ref_bid + tick_size), tick_size)
            if ref_bid >= ref_ask:
                ref_bid = ref_ask - tick_size

        if ref_bid <= _ZERO or ref_ask <= _ZERO or ref_bid >= ref_ask:
            raise MMSpeedHolesValidationError(
                f"unable to construct valid non-crossing positive quotes (bid={ref_bid}, ask={ref_ask})"
            )

        # Hard inventory cap & linear soft taper on risk-increasing side
        bid_notional_target = c.base_quote_notional_usd
        ask_notional_target = c.base_quote_notional_usd

        if inv_notional >= c.max_inventory_usd:
            pull_bid = True
            bid_notional_target = _ZERO
            guard_reasons.append("HARD_LONG_INVENTORY_CAP")
        elif raw_inv_ratio > c.soft_inventory_frac:
            taper = (_ONE - raw_inv_ratio) / (_ONE - c.soft_inventory_frac)
            bid_notional_target = c.base_quote_notional_usd * max(_ZERO, taper)
            guard_reasons.append("SOFT_LONG_INVENTORY_TAPER")

        if inv_notional <= -c.max_inventory_usd:
            pull_ask = True
            ask_notional_target = _ZERO
            guard_reasons.append("HARD_SHORT_INVENTORY_CAP")
        elif raw_inv_ratio < -c.soft_inventory_frac:
            taper = (_ONE + raw_inv_ratio) / (_ONE - c.soft_inventory_frac)
            ask_notional_target = c.base_quote_notional_usd * max(_ZERO, taper)
            guard_reasons.append("SOFT_SHORT_INVENTORY_TAPER")

        # Quantize sizes down to lot_size and enforce min_notional_usd
        bid_size = _ZERO if pull_bid else _floor_to_step(bid_notional_target / ref_bid, lot_size)
        ask_size = _ZERO if pull_ask else _floor_to_step(ask_notional_target / ref_ask, lot_size)

        if bid_size * ref_bid < min_notional:
            bid_size = _ZERO
            pull_bid = True
        if ask_size * ref_ask < min_notional:
            ask_size = _ZERO
            pull_ask = True

        bid_active = (not pull_bid) and (bid_size > _ZERO)
        ask_active = (not pull_ask) and (ask_size > _ZERO)
        bid_price = ref_bid if bid_active else None
        ask_price = ref_ask if ask_active else None

        # Final mechanical self-cross assertions (Hard Line 1)
        if bid_price is not None and ask_price is not None:
            if not (bid_price < ask_price):
                raise MMSpeedHolesValidationError("invariant violated: active bid_price >= ask_price")
        if bid_price is not None and bid_price >= best_ask:
            raise MMSpeedHolesValidationError("post-only invariant violated: bid_price >= best_ask")
        if ask_price is not None and ask_price <= best_bid:
            raise MMSpeedHolesValidationError("post-only invariant violated: ask_price <= best_bid")
        if bid_price is not None and own_ask is not None and bid_price >= own_ask:
            raise MMSpeedHolesValidationError("self-cross invariant violated: bid_price >= resting_own_ask")
        if ask_price is not None and own_bid is not None and ask_price <= own_bid:
            raise MMSpeedHolesValidationError("self-cross invariant violated: ask_price <= resting_own_bid")

        if not bid_active and not ask_active:
            guard_action = "PULL_BOTH"
        elif not bid_active:
            guard_action = "PULL_BID"
        elif not ask_active:
            guard_action = "PULL_ASK"
        elif widen_mult > _ONE:
            guard_action = "WIDEN_QUOTES"
        else:
            guard_action = "QUOTE_TWO_SIDED"

        quoted_spread_bp = ((ref_ask - ref_bid) / mid) * _BPS

    return {
        "strategy": "H3_REAL_MM",
        "symbol": symbol,
        "venue": venue,
        "profile": profile,
        "decision_ts_ms": now_ms,
        "quote_age_ms": quote_age_ms,
        "mid_price": _q_rate(mid),
        "reservation_price": _q_rate(reservation_price),
        "reservation_skew_bp": _q_bp(-skew_rel * _BPS),
        "market_spread_bp": _q_bp(market_spread_bp),
        "as_half_spread_bp": _q_bp(as_half_spread_rel * _BPS),
        "effective_half_spread_bp": _q_bp(effective_half_spread_rel * _BPS),
        "quoted_spread_bp": _q_bp(quoted_spread_bp),
        "widen_multiplier": _q_rate(widen_mult),
        "inventory_units": inv_units,
        "inventory_notional_usd": _q_usd(inv_notional),
        "inventory_ratio": _q_rate(raw_inv_ratio),
        "bid_active": bid_active,
        "ask_active": ask_active,
        "bid_price": bid_price,
        "ask_price": ask_price,
        "reference_bid_price": ref_bid,
        "reference_ask_price": ref_ask,
        "bid_size_units": bid_size,
        "ask_size_units": ask_size,
        "bid_notional_usd": _q_usd(bid_size * ref_bid) if bid_active else _ZERO,
        "ask_notional_usd": _q_usd(ask_size * ref_ask) if ask_active else _ZERO,
        "maker_fee_bp": maker_fee_bp,
        "taker_fee_bp": taker_fee_bp,
        "post_only": True,
        "no_wash_self_match": True,
        "strict_bid_lt_ask": ref_bid < ref_ask,
        "guard_action": guard_action,
        "guard_reasons": tuple(guard_reasons),
        "pnl_attribution": pnl_attr,
    }


# ===========================================================================
# H14: POST-SWAP BACKRUN ARBITRAGE (CPMM + CLMM, Jito/PGA Tip Cap, Zero-Cap EV)
# ===========================================================================


@dataclass(frozen=True)
class H14BackrunOpportunity:
    """Post-swap pool state vs CEX reference mid for clean backrun arbitrage."""

    opportunity_id: str
    chain: str
    pool_address: str
    pool_type: str
    pair: str
    cex_ref_mid: Decimal
    pool_fee_bp: Decimal
    cex_hedge_fee_bp: Decimal
    base_gas_usd: Decimal
    trigger_swap_tx_hash: str
    pool_ts_ms: int
    cex_ts_ms: int
    # CPMM post-swap reserves (required for pool_type == "CPMM")
    post_swap_base_reserve: Decimal | None = None
    post_swap_quote_reserve: Decimal | None = None
    # CLMM active-tick parameters (required for pool_type == "CLMM")
    clmm_liquidity: Decimal | None = None
    post_swap_pool_price: Decimal | None = None
    clmm_price_lower: Decimal | None = None
    clmm_price_upper: Decimal | None = None
    # Optional flash-loan fee & clean-MEV invariant
    flash_loan_fee_bp: Decimal = _ZERO
    is_backrun_only: bool = True


@dataclass(frozen=True)
class H14BackrunConfig:
    """Sizing, Jito/PGA tip cap, and freshness thresholds for H14 backruns."""

    tip_share_bps: Decimal = _D("5000")
    min_tip_usd: Decimal = _D("0.01")
    max_tip_usd: Decimal = _D("500")
    min_net_profit_usd: Decimal = _D("1.00")
    min_dislocation_bp: Decimal = _D("10")
    max_notional_usd: Decimal = _D("100000")
    max_quote_age_ms: int = 2_000


def _validate_h14_cfg(cfg: H14BackrunConfig | None) -> H14BackrunConfig:
    c = H14BackrunConfig() if cfg is None else cfg
    if not isinstance(c, H14BackrunConfig):
        raise MMSpeedHolesValidationError("h14_cfg must be an H14BackrunConfig instance")
    tip_share = _strict_nonneg(c.tip_share_bps, "h14_cfg.tip_share_bps")
    if tip_share >= _BPS:
        raise MMSpeedHolesValidationError("h14_cfg.tip_share_bps must be < 10000")
    min_tip = _strict_nonneg(c.min_tip_usd, "h14_cfg.min_tip_usd")
    max_tip = _strict_nonneg(c.max_tip_usd, "h14_cfg.max_tip_usd")
    if min_tip > max_tip:
        raise MMSpeedHolesValidationError("h14_cfg.min_tip_usd must be <= max_tip_usd")
    min_profit = _strict_positive(c.min_net_profit_usd, "h14_cfg.min_net_profit_usd")
    min_disloc = _strict_nonneg(c.min_dislocation_bp, "h14_cfg.min_dislocation_bp")
    max_ntl = _strict_positive(c.max_notional_usd, "h14_cfg.max_notional_usd")
    max_age = _strict_int(c.max_quote_age_ms, "h14_cfg.max_quote_age_ms", 1)
    return H14BackrunConfig(
        tip_share_bps=tip_share,
        min_tip_usd=min_tip,
        max_tip_usd=max_tip,
        min_net_profit_usd=min_profit,
        min_dislocation_bp=min_disloc,
        max_notional_usd=max_ntl,
        max_quote_age_ms=max_age,
    )


def evaluate_h14_backrun_arb(
    opp: H14BackrunOpportunity,
    decision_ts_ms: int,
    *,
    cfg: H14BackrunConfig | None = None,
) -> dict[str, Any]:
    """Compute exact CPMM/CLMM post-swap backrun size, Jito/PGA tip cap, and zero-capital net EV."""
    if not isinstance(opp, H14BackrunOpportunity):
        raise MMSpeedHolesValidationError("opp must be an H14BackrunOpportunity instance")
    now_ms = _strict_int(decision_ts_ms, "decision_ts_ms")
    c = _validate_h14_cfg(cfg)

    opp_id = _strict_str(opp.opportunity_id, "opp.opportunity_id")
    chain = _strict_str(opp.chain, "opp.chain")
    pool_addr = _strict_str(opp.pool_address, "opp.pool_address")
    pair = _strict_str(opp.pair, "opp.pair")
    trigger_tx = _strict_str(opp.trigger_swap_tx_hash, "opp.trigger_swap_tx_hash")
    is_backrun = _strict_bool(opp.is_backrun_only, "opp.is_backrun_only")
    if not is_backrun:
        raise MMSpeedHolesValidationError(
            "Hard Line 1 / clean MEV violation: H14 requires is_backrun_only=True (no frontrunning/sandwiching)"
        )

    pool_type = _strict_str(opp.pool_type, "opp.pool_type").upper()
    if pool_type not in H14_POOL_TYPES:
        raise MMSpeedHolesValidationError(f"opp.pool_type must be in {sorted(H14_POOL_TYPES)}")

    cex_mid = _strict_positive(opp.cex_ref_mid, "opp.cex_ref_mid")
    pool_fee_bp = _strict_nonneg(opp.pool_fee_bp, "opp.pool_fee_bp")
    if pool_fee_bp >= _D("1000"):
        raise MMSpeedHolesValidationError("opp.pool_fee_bp must be < 1000 bp (10%)")
    cex_fee_bp = _strict_nonneg(opp.cex_hedge_fee_bp, "opp.cex_hedge_fee_bp")
    flash_fee_bp = _strict_nonneg(opp.flash_loan_fee_bp, "opp.flash_loan_fee_bp")
    if cex_fee_bp + flash_fee_bp >= _D("2000"):
        raise MMSpeedHolesValidationError("opp external fees exceed 2000 bp")
    base_gas = _strict_nonneg(opp.base_gas_usd, "opp.base_gas_usd")

    pool_ts = _strict_int(opp.pool_ts_ms, "opp.pool_ts_ms")
    cex_ts = _strict_int(opp.cex_ts_ms, "opp.cex_ts_ms")
    pool_age_ms = _check_freshness(pool_ts, now_ms, c.max_quote_age_ms, "opp.pool_ts_ms")
    cex_age_ms = _check_freshness(cex_ts, now_ms, c.max_quote_age_ms, "opp.cex_ts_ms")

    with localcontext(_CTX):
        fee_frac = pool_fee_bp / _BPS
        phi = _ONE - fee_frac
        ext_cost_frac = (cex_fee_bp + flash_fee_bp) / _BPS

        if pool_type == "CPMM":
            if opp.post_swap_base_reserve is None or opp.post_swap_quote_reserve is None:
                raise MMSpeedHolesValidationError("CPMM requires post_swap_base_reserve and post_swap_quote_reserve")
            x_res = _strict_positive(opp.post_swap_base_reserve, "opp.post_swap_base_reserve")
            y_res = _strict_positive(opp.post_swap_quote_reserve, "opp.post_swap_quote_reserve")
            pool_price = y_res / x_res
            clmm_L = None
            s_cur = s_low = s_high = None
        else:
            if (
                opp.clmm_liquidity is None
                or opp.post_swap_pool_price is None
                or opp.clmm_price_lower is None
                or opp.clmm_price_upper is None
            ):
                raise MMSpeedHolesValidationError(
                    "CLMM requires clmm_liquidity, post_swap_pool_price, clmm_price_lower, clmm_price_upper"
                )
            clmm_L = _strict_positive(opp.clmm_liquidity, "opp.clmm_liquidity")
            pool_price = _strict_positive(opp.post_swap_pool_price, "opp.post_swap_pool_price")
            p_low = _strict_positive(opp.clmm_price_lower, "opp.clmm_price_lower")
            p_high = _strict_positive(opp.clmm_price_upper, "opp.clmm_price_upper")
            if p_low >= p_high:
                raise MMSpeedHolesValidationError("CLMM clmm_price_lower must be < clmm_price_upper")
            if pool_price < p_low or pool_price > p_high:
                raise MMSpeedHolesValidationError("CLMM post_swap_pool_price must lie within [lower, upper]")
            s_cur = _dec_sqrt(pool_price)
            s_low = _dec_sqrt(p_low)
            s_high = _dec_sqrt(p_high)
            x_res = y_res = None

        signed_dislocation_bp = ((pool_price - cex_mid) / cex_mid) * _BPS
        dislocation_bp = abs(signed_dislocation_bp)

        direction = "NONE"
        optimal_base = _ZERO
        optimal_quote_notional = _ZERO
        post_backrun_price = pool_price
        pool_swap_fee_usd = _ZERO
        cex_hedge_fee_usd = _ZERO
        flash_loan_fee_usd = _ZERO
        gross_arb_profit_usd = _ZERO
        tick_boundary_capped = False
        notional_capped = False

        if pool_price < cex_mid:
            # Pool is CHEAP vs CEX: buy base on DEX using quote delta_y, sell base on CEX
            p_eff_sell = cex_mid * (_ONE - ext_cost_frac)
            if pool_price < phi * p_eff_sell:
                direction = "BUY_DEX_SELL_CEX"
                if pool_type == "CPMM":
                    assert x_res is not None and y_res is not None
                    raw_dy = (_dec_sqrt(phi * x_res * y_res * p_eff_sell) - y_res) / phi
                    if raw_dy > c.max_notional_usd:
                        dy = c.max_notional_usd
                        notional_capped = True
                    else:
                        dy = max(_ZERO, raw_dy)
                    eff_dy = phi * dy
                    dx = (x_res * eff_dy) / (y_res + eff_dy)
                    post_backrun_price = (y_res + eff_dy) / (x_res - dx)
                else:
                    assert clmm_L is not None and s_cur is not None and s_high is not None
                    s_target = _dec_sqrt(phi * p_eff_sell)
                    if s_target > s_high:
                        s_cap = s_high
                        tick_boundary_capped = True
                    else:
                        s_cap = s_target
                    raw_dy = (clmm_L * (s_cap - s_cur)) / phi if s_cap > s_cur else _ZERO
                    if raw_dy > c.max_notional_usd:
                        dy = c.max_notional_usd
                        notional_capped = True
                        s_final = s_cur + (phi * dy) / clmm_L
                    else:
                        dy = max(_ZERO, raw_dy)
                        s_final = s_cap if dy > _ZERO else s_cur
                    dx = clmm_L * ((_ONE / s_cur) - (_ONE / s_final)) if s_final > s_cur else _ZERO
                    post_backrun_price = s_final * s_final

                optimal_base = dx
                optimal_quote_notional = dy
                cex_proceeds = dx * cex_mid
                pool_swap_fee_usd = dy * fee_frac
                cex_hedge_fee_usd = cex_proceeds * (cex_fee_bp / _BPS)
                flash_loan_fee_usd = cex_proceeds * (flash_fee_bp / _BPS)
                gross_arb_profit_usd = (dx * p_eff_sell) - dy

        elif pool_price > cex_mid:
            # Pool is RICH vs CEX: sell base delta_x into DEX for quote delta_y, buy base on CEX
            p_eff_buy = cex_mid * (_ONE + ext_cost_frac)
            if phi * pool_price > p_eff_buy:
                direction = "SELL_DEX_BUY_CEX"
                max_base = c.max_notional_usd / p_eff_buy
                if pool_type == "CPMM":
                    assert x_res is not None and y_res is not None
                    raw_dx = (_dec_sqrt((phi * x_res * y_res) / p_eff_buy) - x_res) / phi
                    if raw_dx > max_base:
                        dx = max_base
                        notional_capped = True
                    else:
                        dx = max(_ZERO, raw_dx)
                    eff_dx = phi * dx
                    dy = (y_res * eff_dx) / (x_res + eff_dx)
                    post_backrun_price = (y_res - dy) / (x_res + eff_dx)
                else:
                    assert clmm_L is not None and s_cur is not None and s_low is not None
                    s_target = _dec_sqrt(p_eff_buy / phi)
                    if s_target < s_low:
                        s_cap = s_low
                        tick_boundary_capped = True
                    else:
                        s_cap = s_target
                    raw_dx = (clmm_L / phi) * ((_ONE / s_cap) - (_ONE / s_cur)) if s_cap < s_cur else _ZERO
                    if raw_dx > max_base:
                        dx = max_base
                        notional_capped = True
                        inv_s_final = (_ONE / s_cur) + (phi * dx) / clmm_L
                        s_final = _ONE / inv_s_final
                    else:
                        dx = max(_ZERO, raw_dx)
                        s_final = s_cap if dx > _ZERO else s_cur
                    dy = clmm_L * (s_cur - s_final) if s_final < s_cur else _ZERO
                    post_backrun_price = s_final * s_final

                optimal_base = dx
                optimal_quote_notional = dx * p_eff_buy
                cex_cost = dx * cex_mid
                pool_swap_fee_usd = (dx * fee_frac) * pool_price
                cex_hedge_fee_usd = cex_cost * (cex_fee_bp / _BPS)
                flash_loan_fee_usd = cex_cost * (flash_fee_bp / _BPS)
                gross_arb_profit_usd = dy - (dx * p_eff_buy)

        pre_tip_profit_usd = gross_arb_profit_usd - base_gas
        tip_capped = False
        if direction == "NONE" or pre_tip_profit_usd <= _ZERO:
            tip_usd = _ZERO
            net_profit_usd = pre_tip_profit_usd
            action = "REJECT_NEGATIVE_EV"
            reject_reason = (
                "DISLOCATION_INSIDE_FEE_BAND" if direction == "NONE" else "GAS_EXCEEDS_GROSS_ARB"
            )
        else:
            raw_tip = pre_tip_profit_usd * (c.tip_share_bps / _BPS)
            if raw_tip > c.max_tip_usd:
                tip_usd = c.max_tip_usd
                tip_capped = True
            else:
                tip_usd = max(raw_tip, c.min_tip_usd)
            net_profit_usd = pre_tip_profit_usd - tip_usd
            if net_profit_usd <= _ZERO:
                action = "REJECT_NEGATIVE_EV"
                reject_reason = "TIP_EXCEEDS_PRE_TIP_PROFIT"
            elif dislocation_bp < c.min_dislocation_bp:
                action = "REJECT_BELOW_THRESHOLD"
                reject_reason = "DISLOCATION_BELOW_MIN_BP"
            elif net_profit_usd < c.min_net_profit_usd:
                action = "REJECT_BELOW_THRESHOLD"
                reject_reason = "NET_PROFIT_BELOW_MIN_USD"
            else:
                action = "EXECUTE_BACKRUN"
                reject_reason = None

    return {
        "strategy": "H14_BACKRUN_ARB",
        "opportunity_id": opp_id,
        "chain": chain,
        "pool_address": pool_addr,
        "pool_type": pool_type,
        "pair": pair,
        "trigger_swap_tx_hash": trigger_tx,
        "is_backrun_only": True,
        "decision_ts_ms": now_ms,
        "pool_age_ms": pool_age_ms,
        "cex_age_ms": cex_age_ms,
        "post_swap_pool_price": _q_rate(pool_price),
        "cex_ref_mid": _q_rate(cex_mid),
        "post_backrun_pool_price": _q_rate(post_backrun_price),
        "signed_dislocation_bp": _q_bp(signed_dislocation_bp),
        "dislocation_bp": _q_bp(dislocation_bp),
        "direction": direction,
        "optimal_base_size": _q_rate(optimal_base),
        "optimal_notional_usd": _q_usd(optimal_quote_notional),
        "tick_boundary_capped": tick_boundary_capped,
        "notional_capped": notional_capped,
        "pool_swap_fee_usd": _q_usd(pool_swap_fee_usd),
        "cex_hedge_fee_usd": _q_usd(cex_hedge_fee_usd),
        "flash_loan_fee_usd": _q_usd(flash_loan_fee_usd),
        "base_gas_usd": _q_usd(base_gas),
        "gross_arb_profit_usd": _q_usd(gross_arb_profit_usd),
        "pre_tip_profit_usd": _q_usd(pre_tip_profit_usd),
        "tip_usd": _q_usd(tip_usd),
        "tip_capped": tip_capped,
        "net_profit_usd": _q_usd(net_profit_usd),
        "capital_required_usd": _ZERO,
        "action": action,
        "reject_reason": reject_reason,
    }


# ===========================================================================
# H15: CROSS-CHAIN BRIDGE-CONGESTION GAP (dex_twins #276 + Canonical/Stablecoins)
# ===========================================================================


@dataclass(frozen=True)
class H15CrossChainGapEvent:
    """Two-venue executable quote state & bridge congestion parameters for H15."""

    event_id: str
    asset: str
    event_kind: str
    venue_a: str
    venue_b: str
    venue_a_bid: Decimal
    venue_a_ask: Decimal
    venue_b_bid: Decimal
    venue_b_ask: Decimal
    venue_a_fee_bp: Decimal
    venue_b_fee_bp: Decimal
    venue_a_depth_usd: Decimal
    venue_b_depth_usd: Decimal
    bridge_delay_min: Decimal
    bridge_fee_bp: Decimal
    venue_a_ts_ms: int
    venue_b_ts_ms: int
    bridge_fixed_fee_usd: Decimal = _ZERO
    annual_funding_cost_pct: Decimal = _D("8")
    trailing_basis_bp: Decimal = _ZERO
    bridge_paused: bool = False


@dataclass(frozen=True)
class H15GapConfig:
    """Sizing, dual-leg capital cost, and congestion limits for H15."""

    target_notional_usd: Decimal = _D("10000")
    max_depth_take_frac: Decimal = _D("0.50")
    min_net_spread_bp: Decimal = _D("10")
    min_annualized_roi_pct: Decimal = _D("15")
    max_bridge_delay_min: Decimal = _D("720")
    dual_leg_capital_multiplier: Decimal = _TWO
    rebalance_safety_buffer_bp: Decimal = _D("2")
    min_annualize_cycle_min: Decimal = _D("5")
    max_quote_age_ms: int = 30_000


def _validate_h15_cfg(cfg: H15GapConfig | None) -> H15GapConfig:
    c = H15GapConfig() if cfg is None else cfg
    if not isinstance(c, H15GapConfig):
        raise MMSpeedHolesValidationError("h15_cfg must be an H15GapConfig instance")
    target_ntl = _strict_positive(c.target_notional_usd, "h15_cfg.target_notional_usd")
    depth_frac = _strict_unit(c.max_depth_take_frac, "h15_cfg.max_depth_take_frac")
    if depth_frac == _ZERO:
        raise MMSpeedHolesValidationError("h15_cfg.max_depth_take_frac must be > 0")
    min_spread = _strict_positive(c.min_net_spread_bp, "h15_cfg.min_net_spread_bp")
    min_ann = _strict_nonneg(c.min_annualized_roi_pct, "h15_cfg.min_annualized_roi_pct")
    max_delay = _strict_positive(c.max_bridge_delay_min, "h15_cfg.max_bridge_delay_min")
    cap_mult = _strict_positive(c.dual_leg_capital_multiplier, "h15_cfg.dual_leg_capital_multiplier")
    if cap_mult < _ONE:
        raise MMSpeedHolesValidationError("h15_cfg.dual_leg_capital_multiplier must be >= 1")
    safety_bp = _strict_nonneg(c.rebalance_safety_buffer_bp, "h15_cfg.rebalance_safety_buffer_bp")
    min_cycle = _strict_positive(c.min_annualize_cycle_min, "h15_cfg.min_annualize_cycle_min")
    max_age = _strict_int(c.max_quote_age_ms, "h15_cfg.max_quote_age_ms", 1)
    return H15GapConfig(
        target_notional_usd=target_ntl,
        max_depth_take_frac=depth_frac,
        min_net_spread_bp=min_spread,
        min_annualized_roi_pct=min_ann,
        max_bridge_delay_min=max_delay,
        dual_leg_capital_multiplier=cap_mult,
        rebalance_safety_buffer_bp=safety_bp,
        min_annualize_cycle_min=min_cycle,
        max_quote_age_ms=max_age,
    )


def evaluate_h15_cross_chain_gap(
    event: H15CrossChainGapEvent,
    decision_ts_ms: int,
    *,
    cfg: H15GapConfig | None = None,
) -> dict[str, Any]:
    """Evaluate cross-chain / dex_twins (#276) divergence net of bridge & dual-leg capital cost."""
    if not isinstance(event, H15CrossChainGapEvent):
        raise MMSpeedHolesValidationError("event must be an H15CrossChainGapEvent instance")
    now_ms = _strict_int(decision_ts_ms, "decision_ts_ms")
    c = _validate_h15_cfg(cfg)

    event_id = _strict_str(event.event_id, "event.event_id")
    asset = _strict_str(event.asset, "event.asset")
    kind = _strict_str(event.event_kind, "event.event_kind")
    if kind not in H15_EVENT_KINDS:
        raise MMSpeedHolesValidationError(f"event.event_kind must be in {sorted(H15_EVENT_KINDS)}")
    venue_a = _strict_str(event.venue_a, "event.venue_a")
    venue_b = _strict_str(event.venue_b, "event.venue_b")
    if venue_a == venue_b:
        raise MMSpeedHolesValidationError("event.venue_a and event.venue_b must be distinct")

    a_bid = _strict_positive(event.venue_a_bid, "event.venue_a_bid")
    a_ask = _strict_positive(event.venue_a_ask, "event.venue_a_ask")
    if a_bid >= a_ask:
        raise MMSpeedHolesValidationError("crossed or locked venue_a book: bid >= ask")
    b_bid = _strict_positive(event.venue_b_bid, "event.venue_b_bid")
    b_ask = _strict_positive(event.venue_b_ask, "event.venue_b_ask")
    if b_bid >= b_ask:
        raise MMSpeedHolesValidationError("crossed or locked venue_b book: bid >= ask")

    a_fee = _strict_nonneg(event.venue_a_fee_bp, "event.venue_a_fee_bp")
    b_fee = _strict_nonneg(event.venue_b_fee_bp, "event.venue_b_fee_bp")
    a_depth = _strict_positive(event.venue_a_depth_usd, "event.venue_a_depth_usd")
    b_depth = _strict_positive(event.venue_b_depth_usd, "event.venue_b_depth_usd")
    delay_min = _strict_nonneg(event.bridge_delay_min, "event.bridge_delay_min")
    bridge_fee_bp = _strict_nonneg(event.bridge_fee_bp, "event.bridge_fee_bp")
    bridge_fixed = _strict_nonneg(event.bridge_fixed_fee_usd, "event.bridge_fixed_fee_usd")
    funding_pct = _strict_nonneg(event.annual_funding_cost_pct, "event.annual_funding_cost_pct")
    trailing_basis = _strict_decimal(event.trailing_basis_bp, "event.trailing_basis_bp")
    bridge_paused = _strict_bool(event.bridge_paused, "event.bridge_paused")

    a_ts = _strict_int(event.venue_a_ts_ms, "event.venue_a_ts_ms")
    b_ts = _strict_int(event.venue_b_ts_ms, "event.venue_b_ts_ms")
    a_age_ms = _check_freshness(a_ts, now_ms, c.max_quote_age_ms, "event.venue_a_ts_ms")
    b_age_ms = _check_freshness(b_ts, now_ms, c.max_quote_age_ms, "event.venue_b_ts_ms")

    with localcontext(_CTX):
        # Executable bid/ask spreads (no fills at mid) adjusted for standing trailing basis
        gross_ab_bp = ((b_bid - a_ask) / a_ask) * _BPS - trailing_basis
        gross_ba_bp = ((a_bid - b_ask) / b_ask) * _BPS + trailing_basis

        if gross_ab_bp >= gross_ba_bp:
            direction = f"BUY_{venue_a}_SELL_{venue_b}"
            buy_venue, sell_venue = venue_a, venue_b
            gross_spread_bp = gross_ab_bp
        else:
            direction = f"BUY_{venue_b}_SELL_{venue_a}"
            buy_venue, sell_venue = venue_b, venue_a
            gross_spread_bp = gross_ba_bp

        notional_usd = min(
            c.target_notional_usd,
            a_depth * c.max_depth_take_frac,
            b_depth * c.max_depth_take_frac,
        )
        notional_usd = _q_usd(notional_usd, rounding=ROUND_DOWN)
        if notional_usd <= _ZERO:
            raise MMSpeedHolesValidationError("depth-capped notional_usd rounded to 0")

        trade_fees_bp = a_fee + b_fee
        fixed_fee_bp = (bridge_fixed / notional_usd) * _BPS
        rebalance_fee_bp = bridge_fee_bp + fixed_fee_bp + c.rebalance_safety_buffer_bp

        hold_fraction_yr = delay_min / _MINUTES_PER_YEAR
        capital_locked_usd = notional_usd * c.dual_leg_capital_multiplier
        # funding_pct is in percent/yr; * 100 converts to bp/yr
        dual_leg_capital_cost_bp = c.dual_leg_capital_multiplier * (funding_pct * _HUNDRED) * hold_fraction_yr
        dual_leg_capital_cost_usd = (notional_usd * dual_leg_capital_cost_bp) / _BPS

        total_cost_bp = trade_fees_bp + rebalance_fee_bp + dual_leg_capital_cost_bp
        net_spread_bp = gross_spread_bp - total_cost_bp
        net_profit_usd = (notional_usd * net_spread_bp) / _BPS

        effective_cycle_min = max(delay_min, c.min_annualize_cycle_min)
        net_roi_on_capital_bp = net_spread_bp / c.dual_leg_capital_multiplier
        annualized_net_spread_pct = (net_roi_on_capital_bp / _HUNDRED) * (_MINUTES_PER_YEAR / effective_cycle_min)

        if bridge_paused:
            action = "REJECT_BRIDGE_PAUSED"
            reject_reason = "BRIDGE_CONGESTION_PAUSED"
        elif delay_min > c.max_bridge_delay_min:
            action = "REJECT_EXCESSIVE_CONGESTION"
            reject_reason = "BRIDGE_DELAY_EXCEEDS_MAX"
        elif net_spread_bp <= _ZERO:
            action = "REJECT_NEGATIVE_EV"
            reject_reason = "COSTS_EXCEED_GROSS_GAP"
        elif net_spread_bp < c.min_net_spread_bp:
            action = "REJECT_BELOW_THRESHOLD"
            reject_reason = "NET_SPREAD_BELOW_MIN_BP"
        elif annualized_net_spread_pct < c.min_annualized_roi_pct:
            action = "REJECT_BELOW_THRESHOLD"
            reject_reason = "ANNUALIZED_ROI_BELOW_MIN"
        else:
            action = "TRADE_CONGESTION_GAP"
            reject_reason = None

    return {
        "strategy": "H15_CROSS_CHAIN_GAP",
        "event_id": event_id,
        "asset": asset,
        "event_kind": kind,
        "venue_a": venue_a,
        "venue_b": venue_b,
        "buy_venue": buy_venue,
        "sell_venue": sell_venue,
        "direction": direction,
        "decision_ts_ms": now_ms,
        "venue_a_age_ms": a_age_ms,
        "venue_b_age_ms": b_age_ms,
        "bridge_paused": bridge_paused,
        "bridge_delay_min": delay_min,
        "trailing_basis_bp": _q_bp(trailing_basis),
        "notional_usd": notional_usd,
        "dual_leg_capital_locked_usd": _q_usd(capital_locked_usd),
        "gross_spread_bp": _q_bp(gross_spread_bp),
        "trade_fees_bp": _q_bp(trade_fees_bp),
        "rebalance_fee_bp": _q_bp(rebalance_fee_bp),
        "dual_leg_capital_cost_bp": _q_bp(dual_leg_capital_cost_bp),
        "dual_leg_capital_cost_usd": _q_usd(dual_leg_capital_cost_usd),
        "total_cost_bp": _q_bp(total_cost_bp),
        "net_spread_bp": _q_bp(net_spread_bp),
        "net_profit_usd": _q_usd(net_profit_usd),
        "annualized_net_spread_pct": _q_bp(annualized_net_spread_pct),
        "action": action,
        "reject_reason": reject_reason,
    }


# ===========================================================================
# H16: SLOW PREDICTION MARKETS (Strictly PUBLIC_OFFICIAL Sources Only)
# ===========================================================================


@dataclass(frozen=True)
class H16OfficialFeedObservation:
    """Public official feed event for H16 slow prediction markets.

    Hard Line 1: ``source_visibility`` MUST equal ``"PUBLIC_OFFICIAL"`` and
    ``is_publicly_verifiable`` MUST be ``True``. Any non-public, leaked,
    insider, or unverified source fails closed immediately.
    """

    observation_id: str
    market_id: str
    feed_category: str
    source_name: str
    source_visibility: str
    fair_yes_prob: Decimal
    source_published_ts_ms: int
    source_observed_ts_ms: int
    is_publicly_verifiable: bool = True


@dataclass(frozen=True)
class H16MarketBookQuote:
    """Lagging Polymarket or Kalshi binary orderbook quote for H16."""

    market_id: str
    venue: str
    yes_bid: Decimal
    yes_ask: Decimal
    no_bid: Decimal
    no_ask: Decimal
    yes_ask_liquidity_usd: Decimal
    no_ask_liquidity_usd: Decimal
    venue_fee_per_share: Decimal
    book_ts_ms: int
    slippage_per_share: Decimal = _ZERO


@dataclass(frozen=True)
class H16SpeedConfig:
    """Latency-window, fee, and fractional Kelly parameters for H16."""

    min_net_edge: Decimal = _D("0.03")
    max_latency_window_ms: int = 30_000
    max_book_age_ms: int = 10_000
    bankroll_usd: Decimal = _D("10000")
    kelly_fraction: Decimal = _D("0.25")
    max_liquidity_take_frac: Decimal = _D("0.50")
    per_event_cap_usd: Decimal = _D("500")
    min_liquidity_usd: Decimal = _D("50")
    execution_latency_ms: int = 250
    latency_decay_per_sec: Decimal = _D("0.002")


def _validate_h16_cfg(cfg: H16SpeedConfig | None) -> H16SpeedConfig:
    c = H16SpeedConfig() if cfg is None else cfg
    if not isinstance(c, H16SpeedConfig):
        raise MMSpeedHolesValidationError("h16_cfg must be an H16SpeedConfig instance")
    min_edge = _strict_open_unit(c.min_net_edge, "h16_cfg.min_net_edge")
    max_win = _strict_int(c.max_latency_window_ms, "h16_cfg.max_latency_window_ms", 1)
    max_book_age = _strict_int(c.max_book_age_ms, "h16_cfg.max_book_age_ms", 1)
    bankroll = _strict_positive(c.bankroll_usd, "h16_cfg.bankroll_usd")
    kelly = _strict_unit(c.kelly_fraction, "h16_cfg.kelly_fraction")
    if kelly == _ZERO:
        raise MMSpeedHolesValidationError("h16_cfg.kelly_fraction must be > 0")
    liq_frac = _strict_unit(c.max_liquidity_take_frac, "h16_cfg.max_liquidity_take_frac")
    if liq_frac == _ZERO:
        raise MMSpeedHolesValidationError("h16_cfg.max_liquidity_take_frac must be > 0")
    cap = _strict_positive(c.per_event_cap_usd, "h16_cfg.per_event_cap_usd")
    min_liq = _strict_positive(c.min_liquidity_usd, "h16_cfg.min_liquidity_usd")
    exec_lat = _strict_int(c.execution_latency_ms, "h16_cfg.execution_latency_ms", 0, 60_000)
    decay = _strict_nonneg(c.latency_decay_per_sec, "h16_cfg.latency_decay_per_sec")
    return H16SpeedConfig(
        min_net_edge=min_edge,
        max_latency_window_ms=max_win,
        max_book_age_ms=max_book_age,
        bankroll_usd=bankroll,
        kelly_fraction=kelly,
        max_liquidity_take_frac=liq_frac,
        per_event_cap_usd=cap,
        min_liquidity_usd=min_liq,
        execution_latency_ms=exec_lat,
        latency_decay_per_sec=decay,
    )


def evaluate_h16_slow_prediction_market(
    observation: H16OfficialFeedObservation,
    quote: H16MarketBookQuote,
    decision_ts_ms: int,
    *,
    cfg: H16SpeedConfig | None = None,
) -> dict[str, Any]:
    """Price H16 slow Polymarket/Kalshi book against strictly PUBLIC_OFFICIAL feeds."""
    if not isinstance(observation, H16OfficialFeedObservation):
        raise MMSpeedHolesValidationError("observation must be H16OfficialFeedObservation")
    if not isinstance(quote, H16MarketBookQuote):
        raise MMSpeedHolesValidationError("quote must be H16MarketBookQuote")
    now_ms = _strict_int(decision_ts_ms, "decision_ts_ms")
    c = _validate_h16_cfg(cfg)

    obs_id = _strict_str(observation.observation_id, "observation.observation_id")
    obs_market = _strict_str(observation.market_id, "observation.market_id")
    q_market = _strict_str(quote.market_id, "quote.market_id")
    if obs_market != q_market:
        raise MMSpeedHolesValidationError(
            f"market_id mismatch between observation ({obs_market!r}) and quote ({q_market!r})"
        )

    # Hard Line 1: strictly PUBLIC_OFFICIAL & publicly verifiable only (fail closed)
    if type(observation.source_visibility) is not str or observation.source_visibility != H16_ALLOWED_VISIBILITY:
        raise MMSpeedHolesValidationError(
            f"H16 Hard Line 1 fail-closed: source_visibility must be exact {H16_ALLOWED_VISIBILITY!r} "
            f"(got {observation.source_visibility!r})"
        )
    verifiable = _strict_bool(observation.is_publicly_verifiable, "observation.is_publicly_verifiable")
    if not verifiable:
        raise MMSpeedHolesValidationError(
            "H16 Hard Line 1 fail-closed: unverified / non-public source rejected"
        )

    feed_cat = _strict_str(observation.feed_category, "observation.feed_category")
    if feed_cat not in H16_FEED_CATEGORIES:
        raise MMSpeedHolesValidationError(
            f"observation.feed_category must be in {sorted(H16_FEED_CATEGORIES)} (got {feed_cat!r})"
        )
    source_name = _strict_str(observation.source_name, "observation.source_name")
    fair_yes = _strict_unit(observation.fair_yes_prob, "observation.fair_yes_prob")

    pub_ts = _strict_int(observation.source_published_ts_ms, "observation.source_published_ts_ms")
    obs_ts = _strict_int(observation.source_observed_ts_ms, "observation.source_observed_ts_ms")
    if pub_ts > obs_ts:
        raise MMSpeedHolesValidationError(
            "causal violation: source_observed_ts_ms < source_published_ts_ms"
        )
    _check_freshness(obs_ts, now_ms, c.max_latency_window_ms, "observation.source_observed_ts_ms")
    decision_latency_ms = _check_freshness(
        pub_ts, now_ms, c.max_latency_window_ms, "observation.source_published_ts_ms"
    )
    ingestion_latency_ms = obs_ts - pub_ts

    venue = _strict_str(quote.venue, "quote.venue").lower()
    if venue not in H16_VENUES:
        raise MMSpeedHolesValidationError(f"quote.venue must be in {sorted(H16_VENUES)} (got {venue!r})")
    yes_bid = _strict_open_unit(quote.yes_bid, "quote.yes_bid")
    yes_ask = _strict_open_unit(quote.yes_ask, "quote.yes_ask")
    if yes_bid >= yes_ask:
        raise MMSpeedHolesValidationError("crossed or locked YES book: yes_bid >= yes_ask")
    no_bid = _strict_open_unit(quote.no_bid, "quote.no_bid")
    no_ask = _strict_open_unit(quote.no_ask, "quote.no_ask")
    if no_bid >= no_ask:
        raise MMSpeedHolesValidationError("crossed or locked NO book: no_bid >= no_ask")

    yes_liq = _strict_nonneg(quote.yes_ask_liquidity_usd, "quote.yes_ask_liquidity_usd")
    no_liq = _strict_nonneg(quote.no_ask_liquidity_usd, "quote.no_ask_liquidity_usd")
    venue_fee = _strict_nonneg(quote.venue_fee_per_share, "quote.venue_fee_per_share")
    slippage = _strict_nonneg(quote.slippage_per_share, "quote.slippage_per_share")
    if venue_fee + slippage >= _ONE:
        raise MMSpeedHolesValidationError("venue_fee_per_share + slippage_per_share must be < 1")

    book_ts = _strict_int(quote.book_ts_ms, "quote.book_ts_ms")
    book_age_ms = _check_freshness(book_ts, now_ms, c.max_book_age_ms, "quote.book_ts_ms")

    with localcontext(_CTX):
        fair_no = _ONE - fair_yes
        yes_spread = yes_ask - yes_bid
        no_spread = no_ask - no_bid
        book_lag_ms = max(0, pub_ts - book_ts)
        total_race_latency_ms = decision_latency_ms + c.execution_latency_ms
        latency_decay_cost = (_D(total_race_latency_ms) / _D("1000")) * c.latency_decay_per_sec

        yes_total_cost = yes_ask + venue_fee + slippage
        no_total_cost = no_ask + venue_fee + slippage

        yes_gross_edge = fair_yes - yes_ask
        no_gross_edge = fair_no - no_ask

        yes_net_edge = fair_yes - yes_total_cost - latency_decay_cost
        no_net_edge = fair_no - no_total_cost - latency_decay_cost

        if yes_net_edge >= no_net_edge:
            best_side = "BUY_YES"
            best_gross_edge = yes_gross_edge
            best_net_edge = yes_net_edge
            best_total_cost = yes_total_cost
            best_spread = yes_spread
            best_liq = yes_liq
        else:
            best_side = "BUY_NO"
            best_gross_edge = no_gross_edge
            best_net_edge = no_net_edge
            best_total_cost = no_total_cost
            best_spread = no_spread
            best_liq = no_liq

        if best_total_cost >= _ONE:
            action = "NO_TRADE"
            reject_reason = "TOTAL_COST_GE_ONE"
            full_kelly = _ZERO
            size_usd = _ZERO
            expected_net_profit_usd = _ZERO
        elif best_net_edge < c.min_net_edge:
            action = "NO_TRADE"
            reject_reason = "NET_EDGE_BELOW_MIN"
            full_kelly = _ZERO
            size_usd = _ZERO
            expected_net_profit_usd = _ZERO
        elif best_liq < c.min_liquidity_usd:
            action = "NO_TRADE"
            reject_reason = "INSUFFICIENT_LIQUIDITY"
            full_kelly = _ZERO
            size_usd = _ZERO
            expected_net_profit_usd = _ZERO
        else:
            full_kelly = best_net_edge / (_ONE - best_total_cost)
            raw_size = min(
                c.bankroll_usd * c.kelly_fraction * full_kelly,
                best_liq * c.max_liquidity_take_frac,
                c.per_event_cap_usd,
            )
            size_usd = _q_usd(max(_ZERO, raw_size), rounding=ROUND_DOWN)
            if size_usd <= _ZERO:
                action = "NO_TRADE"
                reject_reason = "SIZE_ROUNDED_TO_ZERO"
                expected_net_profit_usd = _ZERO
            else:
                action = best_side
                reject_reason = None
                expected_net_profit_usd = (size_usd / best_total_cost) * best_net_edge

    return {
        "strategy": "H16_SLOW_PREDICTION_MARKET",
        "observation_id": obs_id,
        "market_id": obs_market,
        "venue": venue,
        "feed_category": feed_cat,
        "source_name": source_name,
        "source_visibility": H16_ALLOWED_VISIBILITY,
        "hard_line_1_public_only_verified": True,
        "decision_ts_ms": now_ms,
        "ingestion_latency_ms": ingestion_latency_ms,
        "decision_latency_ms": decision_latency_ms,
        "book_age_ms": book_age_ms,
        "book_lag_ms": book_lag_ms,
        "total_race_latency_ms": total_race_latency_ms,
        "fair_yes_prob": _q_prob(fair_yes),
        "fair_no_prob": _q_prob(fair_no),
        "yes_ask": yes_ask,
        "no_ask": no_ask,
        "selected_book_spread": _q_prob(best_spread),
        "venue_fee_per_share": venue_fee,
        "slippage_per_share": slippage,
        "latency_decay_cost": _q_prob(latency_decay_cost),
        "yes_net_edge": _q_prob(yes_net_edge),
        "no_net_edge": _q_prob(no_net_edge),
        "selected_gross_edge": _q_prob(best_gross_edge),
        "selected_net_edge": _q_prob(best_net_edge),
        "full_kelly_fraction": _q_prob(full_kelly),
        "size_usd": size_usd,
        "expected_net_profit_usd": _q_usd(expected_net_profit_usd),
        "action": action,
        "reject_reason": reject_reason,
    }


# ===========================================================================
# UNIFIED SNAPSHOT BUILDER & CAUSAL PREFIX_SHA256 PROOF
# ===========================================================================


def build_mm_and_speed_holes_snapshot(
    decision_ts_ms: int,
    *,
    h3_markets: Sequence[H3MarketState] = (),
    h14_opportunities: Sequence[H14BackrunOpportunity] = (),
    h15_events: Sequence[H15CrossChainGapEvent] = (),
    h16_pairs: Sequence[tuple[H16OfficialFeedObservation, H16MarketBookQuote]] = (),
    h3_cfg: H3QuoterConfig | None = None,
    h14_cfg: H14BackrunConfig | None = None,
    h15_cfg: H15GapConfig | None = None,
    h16_cfg: H16SpeedConfig | None = None,
) -> dict[str, Any]:
    """Build deterministic unified snapshot across H3, H14, H15, and H16 with snapshot_sha256."""
    now_ms = _strict_int(decision_ts_ms, "decision_ts_ms")

    h3_results = sorted(
        (compute_h3_two_sided_quotes(m, now_ms, cfg=h3_cfg) for m in h3_markets),
        key=lambda r: (r["venue"], r["symbol"], r["profile"]),
    )
    h14_results = sorted(
        (evaluate_h14_backrun_arb(o, now_ms, cfg=h14_cfg) for o in h14_opportunities),
        key=lambda r: (r["chain"], r["opportunity_id"]),
    )
    h15_results = sorted(
        (evaluate_h15_cross_chain_gap(e, now_ms, cfg=h15_cfg) for e in h15_events),
        key=lambda r: (r["asset"], r["event_id"]),
    )
    h16_results = sorted(
        (evaluate_h16_slow_prediction_market(obs, q, now_ms, cfg=h16_cfg) for obs, q in h16_pairs),
        key=lambda r: (r["venue"], r["market_id"], r["observation_id"]),
    )

    h3_active_two_sided = sum(1 for r in h3_results if r["bid_active"] and r["ask_active"])
    h14_actionable = [r for r in h14_results if r["action"] == "EXECUTE_BACKRUN"]
    h15_actionable = [r for r in h15_results if r["action"] == "TRADE_CONGESTION_GAP"]
    h16_actionable = [r for r in h16_results if r["action"] in ("BUY_YES", "BUY_NO")]

    with localcontext(_CTX):
        h14_net_ev = sum((r["net_profit_usd"] for r in h14_actionable), _ZERO)
        h15_net_ev = sum((r["net_profit_usd"] for r in h15_actionable), _ZERO)
        h16_net_ev = sum((r["expected_net_profit_usd"] for r in h16_actionable), _ZERO)
        h3_realized_net = sum((r["pnl_attribution"]["net_pnl_usd"] for r in h3_results), _ZERO)

    payload: dict[str, Any] = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "decision_ts_ms": now_ms,
        "hard_line_1_invariants": {
            "no_wash_self_match": all(r["no_wash_self_match"] for r in h3_results),
            "all_strict_bid_lt_ask": all(r["strict_bid_lt_ask"] for r in h3_results),
            "backrun_only_no_frontrun": all(r["is_backrun_only"] for r in h14_results),
            "public_official_sources_only": all(r["hard_line_1_public_only_verified"] for r in h16_results),
        },
        "summary": {
            "h3_markets_count": len(h3_results),
            "h3_active_two_sided_count": h3_active_two_sided,
            "h3_realized_net_pnl_usd": _q_usd(h3_realized_net),
            "h14_opportunities_count": len(h14_results),
            "h14_actionable_count": len(h14_actionable),
            "h14_actionable_net_ev_usd": _q_usd(h14_net_ev),
            "h15_events_count": len(h15_results),
            "h15_actionable_count": len(h15_actionable),
            "h15_actionable_net_ev_usd": _q_usd(h15_net_ev),
            "h16_markets_count": len(h16_results),
            "h16_actionable_count": len(h16_actionable),
            "h16_actionable_net_ev_usd": _q_usd(h16_net_ev),
        },
        "h3_quotes": h3_results,
        "h14_backruns": h14_results,
        "h15_cross_chain_gaps": h15_results,
        "h16_slow_prediction_markets": h16_results,
    }
    payload["snapshot_sha256"] = _sha256_canonical(payload)
    return payload


def verify_snapshot_sha256(snapshot: Mapping[str, Any]) -> bool:
    """Constant-time verification of a snapshot's deterministic SHA-256 digest."""
    expected = snapshot.get("snapshot_sha256")
    if not isinstance(expected, str) or len(expected) != 64:
        return False
    try:
        actual = _sha256_canonical(snapshot)
    except MMSpeedHolesValidationError:
        return False
    return hmac.compare_digest(expected, actual)


def causal_snapshot_series(
    frames: Sequence[Mapping[str, Any]],
    *,
    h3_cfg: H3QuoterConfig | None = None,
    h14_cfg: H14BackrunConfig | None = None,
    h15_cfg: H15GapConfig | None = None,
    h16_cfg: H16SpeedConfig | None = None,
) -> list[str]:
    """Run causal frame-by-frame evaluation returning snapshot_sha256 per frame."""
    if not frames:
        raise MMSpeedHolesValidationError("frames must be non-empty")
    hashes: list[str] = []
    prev_ts: int | None = None
    for idx, frame in enumerate(frames):
        ts = _strict_int(frame["decision_ts_ms"], f"frames[{idx}].decision_ts_ms")
        if prev_ts is not None and ts < prev_ts:
            raise MMSpeedHolesValidationError(
                f"frames must be non-decreasing in decision_ts_ms at index {idx}"
            )
        prev_ts = ts
        snap = build_mm_and_speed_holes_snapshot(
            ts,
            h3_markets=frame.get("h3_markets", ()),
            h14_opportunities=frame.get("h14_opportunities", ()),
            h15_events=frame.get("h15_events", ()),
            h16_pairs=frame.get("h16_pairs", ()),
            h3_cfg=h3_cfg,
            h14_cfg=h14_cfg,
            h15_cfg=h15_cfg,
            h16_cfg=h16_cfg,
        )
        hashes.append(snap["snapshot_sha256"])
    return hashes


def build_offline_sample_timeline(base_ts_ms: int = SAMPLE_DECISION_TS_MS) -> list[dict[str, Any]]:
    """Deterministic 6-frame offline timeline covering H3, H14, H15, and H16."""
    start_ts = _strict_int(base_ts_ms, "base_ts_ms")
    frames: list[dict[str, Any]] = []
    inv_steps = (_D("0"), _D("0.05"), _D("-0.04"), _D("0.10"), _D("-0.08"), _D("0.02"))
    lead_moves = (_D("0.2"), _D("0.5"), _D("-1.2"), _D("2.5"), _D("-0.4"), _D("0.1"))

    for i in range(6):
        now = start_ts + i * 60_000
        btc_mid = _D("95000") + _D(str(i * 40))
        sol_mid = _D("200") + _D(str(i))
        nvda_mid = _D("140") + _D("0.25") * _D(i)

        h3_list = (
            H3MarketState(
                symbol="BTC",
                venue="hyperliquid_perp",
                profile="leadlag_mm",
                best_bid=btc_mid - _D("1"),
                best_ask=btc_mid + _D("1"),
                tick_size=_D("1"),
                lot_size=_D("0.001"),
                sigma_per_sqrt_s=_D("0.00015"),
                kappa=_D("4000"),
                inventory_units=inv_steps[i],
                maker_fee_bp=_D("1.5"),
                taker_fee_bp=_D("4.5"),
                quote_ts_ms=now - 250,
                lead_venue_move_bp=lead_moves[i],
                jump_vol_ratio=_D("1.1"),
                vpin_toxicity=_D("0.30"),
            ),
            H3MarketState(
                symbol="xyz:NVDA",
                venue="hyperliquid_xyz",
                profile="xyz_mm",
                best_bid=nvda_mid - _D("0.05"),
                best_ask=nvda_mid + _D("0.05"),
                tick_size=_D("0.01"),
                lot_size=_D("0.1"),
                sigma_per_sqrt_s=_D("0.00010"),
                kappa=_D("3000"),
                inventory_units=_D("10") * _D(i - 2),
                maker_fee_bp=_D("0.3"),
                taker_fee_bp=_D("0.9"),
                quote_ts_ms=now - 300,
            ),
        )

        # CPMM pool knocked 1.5% cheap vs CEX mid
        cpmm_base = _D("5000")
        cpmm_quote = cpmm_base * sol_mid * _D("0.985")
        h14_list = (
            H14BackrunOpportunity(
                opportunity_id=f"sol_backrun_{i}",
                chain="solana",
                pool_address="RaydiumSOLUSDC_SIM",
                pool_type="CPMM",
                pair="SOL/USDC",
                post_swap_base_reserve=cpmm_base,
                post_swap_quote_reserve=cpmm_quote,
                cex_ref_mid=sol_mid,
                pool_fee_bp=_D("25"),
                cex_hedge_fee_bp=_D("5"),
                base_gas_usd=_D("0.05"),
                trigger_swap_tx_hash=f"5simTxBackrunSig{i:04d}",
                pool_ts_ms=now - 150,
                cex_ts_ms=now - 100,
                is_backrun_only=True,
            ),
        )

        h15_list = (
            H15CrossChainGapEvent(
                event_id=f"usdc_bridge_gap_{i}",
                asset="USDC",
                event_kind="stablecoin_bridge",
                venue_a="ethereum",
                venue_b="arbitrum",
                venue_a_bid=_D("0.9998"),
                venue_a_ask=_D("1.0000"),
                venue_b_bid=_D("1.0040") + _D("0.0002") * _D(i % 3),
                venue_b_ask=_D("1.0045") + _D("0.0002") * _D(i % 3),
                venue_a_fee_bp=_D("1.0"),
                venue_b_fee_bp=_D("1.0"),
                venue_a_depth_usd=_D("100000"),
                venue_b_depth_usd=_D("80000"),
                bridge_delay_min=_D("45"),
                bridge_fee_bp=_D("4.0"),
                bridge_fixed_fee_usd=_D("2.00"),
                venue_a_ts_ms=now - 2_000,
                venue_b_ts_ms=now - 1_500,
            ),
        )

        h16_list = (
            (
                H16OfficialFeedObservation(
                    observation_id=f"noaa_knyc_obs_{i}",
                    market_id=f"KNYC_HIGH_75F_{i}",
                    feed_category="OFFICIAL_WEATHER_STATION",
                    source_name="NOAA_ASOS_KNYC",
                    source_visibility=H16_ALLOWED_VISIBILITY,
                    fair_yes_prob=_D("0.92") - _D("0.01") * _D(i % 3),
                    source_published_ts_ms=now - 1_200,
                    source_observed_ts_ms=now - 900,
                    is_publicly_verifiable=True,
                ),
                H16MarketBookQuote(
                    market_id=f"KNYC_HIGH_75F_{i}",
                    venue="polymarket",
                    yes_bid=_D("0.74"),
                    yes_ask=_D("0.76"),
                    no_bid=_D("0.22"),
                    no_ask=_D("0.26"),
                    yes_ask_liquidity_usd=_D("2500"),
                    no_ask_liquidity_usd=_D("2000"),
                    venue_fee_per_share=_D("0.01"),
                    slippage_per_share=_D("0.005"),
                    book_ts_ms=now - 1_500,
                ),
            ),
        )

        frames.append({
            "decision_ts_ms": now,
            "h3_markets": h3_list,
            "h14_opportunities": h14_list,
            "h15_events": h15_list,
            "h16_pairs": h16_list,
        })
    return frames


def _retime_and_mutate_frame(
    frame: Mapping[str, Any],
    new_ts: int,
    rng: random.Random,
    *,
    mutate: bool,
    negate: bool,
) -> dict[str, Any]:
    shift = _D(str(rng.randint(1, 5))) if mutate else _ZERO
    h3_out = []
    for m in frame.get("h3_markets", ()):
        inv = -m.inventory_units if negate else (m.inventory_units + _D("0.01") * shift if mutate else m.inventory_units)
        lead = -m.lead_venue_move_bp if negate else (m.lead_venue_move_bp + _D("0.3") * shift if mutate else m.lead_venue_move_bp)
        h3_out.append(
            H3MarketState(
                symbol=m.symbol,
                venue=m.venue,
                profile=m.profile,
                best_bid=m.best_bid,
                best_ask=m.best_ask,
                tick_size=m.tick_size,
                lot_size=m.lot_size,
                sigma_per_sqrt_s=m.sigma_per_sqrt_s,
                kappa=m.kappa,
                inventory_units=inv,
                maker_fee_bp=m.maker_fee_bp,
                taker_fee_bp=m.taker_fee_bp,
                quote_ts_ms=new_ts - 200,
                min_notional_usd=m.min_notional_usd,
                lead_venue_move_bp=lead,
                jump_vol_ratio=m.jump_vol_ratio,
                vpin_toxicity=m.vpin_toxicity,
                resting_own_bid=m.resting_own_bid,
                resting_own_ask=m.resting_own_ask,
                recent_fills=(),
            )
        )

    h14_out = []
    for o in frame.get("h14_opportunities", ()):
        mult = _D("1.02") if negate else (_ONE + _D("0.002") * shift if mutate else _ONE)
        h14_out.append(
            H14BackrunOpportunity(
                opportunity_id=o.opportunity_id,
                chain=o.chain,
                pool_address=o.pool_address,
                pool_type=o.pool_type,
                pair=o.pair,
                cex_ref_mid=o.cex_ref_mid * mult,
                pool_fee_bp=o.pool_fee_bp,
                cex_hedge_fee_bp=o.cex_hedge_fee_bp,
                base_gas_usd=o.base_gas_usd,
                trigger_swap_tx_hash=o.trigger_swap_tx_hash,
                pool_ts_ms=new_ts - 150,
                cex_ts_ms=new_ts - 100,
                post_swap_base_reserve=o.post_swap_base_reserve,
                post_swap_quote_reserve=o.post_swap_quote_reserve,
                clmm_liquidity=o.clmm_liquidity,
                post_swap_pool_price=o.post_swap_pool_price,
                clmm_price_lower=o.clmm_price_lower,
                clmm_price_upper=o.clmm_price_upper,
                flash_loan_fee_bp=o.flash_loan_fee_bp,
                is_backrun_only=o.is_backrun_only,
            )
        )

    h15_out = []
    for e in frame.get("h15_events", ()):
        delta_px = _D("-0.003") if negate else (_D("0.0005") * shift if mutate else _ZERO)
        new_b_bid = max(_D("0.50"), e.venue_b_bid + delta_px)
        new_b_ask = max(new_b_bid + _D("0.0005"), e.venue_b_ask + delta_px)
        h15_out.append(
            H15CrossChainGapEvent(
                event_id=e.event_id,
                asset=e.asset,
                event_kind=e.event_kind,
                venue_a=e.venue_a,
                venue_b=e.venue_b,
                venue_a_bid=e.venue_a_bid,
                venue_a_ask=e.venue_a_ask,
                venue_b_bid=new_b_bid,
                venue_b_ask=new_b_ask,
                venue_a_fee_bp=e.venue_a_fee_bp,
                venue_b_fee_bp=e.venue_b_fee_bp,
                venue_a_depth_usd=e.venue_a_depth_usd,
                venue_b_depth_usd=e.venue_b_depth_usd,
                bridge_delay_min=e.bridge_delay_min,
                bridge_fee_bp=e.bridge_fee_bp,
                venue_a_ts_ms=new_ts - 2_000,
                venue_b_ts_ms=new_ts - 1_500,
                bridge_fixed_fee_usd=e.bridge_fixed_fee_usd,
                annual_funding_cost_pct=e.annual_funding_cost_pct,
                trailing_basis_bp=e.trailing_basis_bp,
                bridge_paused=e.bridge_paused,
            )
        )

    h16_out = []
    for obs, q in frame.get("h16_pairs", ()):
        new_prob = (_ONE - obs.fair_yes_prob) if negate else (
            min(_D("0.99"), max(_D("0.01"), obs.fair_yes_prob - _D("0.01") * shift)) if mutate else obs.fair_yes_prob
        )
        h16_out.append(
            (
                H16OfficialFeedObservation(
                    observation_id=obs.observation_id,
                    market_id=obs.market_id,
                    feed_category=obs.feed_category,
                    source_name=obs.source_name,
                    source_visibility=obs.source_visibility,
                    fair_yes_prob=new_prob,
                    source_published_ts_ms=new_ts - 1_200,
                    source_observed_ts_ms=new_ts - 900,
                    is_publicly_verifiable=obs.is_publicly_verifiable,
                ),
                H16MarketBookQuote(
                    market_id=q.market_id,
                    venue=q.venue,
                    yes_bid=q.yes_bid,
                    yes_ask=q.yes_ask,
                    no_bid=q.no_bid,
                    no_ask=q.no_ask,
                    yes_ask_liquidity_usd=q.yes_ask_liquidity_usd,
                    no_ask_liquidity_usd=q.no_ask_liquidity_usd,
                    venue_fee_per_share=q.venue_fee_per_share,
                    book_ts_ms=new_ts - 1_500,
                    slippage_per_share=q.slippage_per_share,
                ),
            )
        )

    return {
        "decision_ts_ms": new_ts,
        "h3_markets": tuple(h3_out),
        "h14_opportunities": tuple(h14_out),
        "h15_events": tuple(h15_out),
        "h16_pairs": tuple(h16_out),
    }


def prove_causality(
    timeline_frames: Sequence[Mapping[str, Any]] | None = None,
    *,
    cuts: Sequence[int] | None = None,
    seed: int = 0,
    h3_cfg: H3QuoterConfig | None = None,
    h14_cfg: H14BackrunConfig | None = None,
    h15_cfg: H15GapConfig | None = None,
    h16_cfg: H16SpeedConfig | None = None,
    fn: Callable[[Sequence[Mapping[str, Any]]], Sequence[str]] | None = None,
) -> dict[str, Any]:
    """Prove bit-for-bit prefix_sha256 lookahead invariance across 5 suffix perturbations."""
    rows = list(build_offline_sample_timeline() if timeline_frames is None else timeline_frames)
    if len(rows) < 2:
        raise MMSpeedHolesValidationError("prove_causality requires at least 2 timeline frames")
    seed_i = _strict_int(seed, "seed", 0)
    boundaries = (
        list(range(1, len(rows)))
        if cuts is None
        else sorted({_strict_int(c, "cut", 1, len(rows) - 1) for c in cuts})
    )
    if not boundaries:
        raise MMSpeedHolesValidationError("at least one valid cut in [1, n-1] is required")

    signal_fn: Callable[[Sequence[Mapping[str, Any]]], Sequence[str]] = (
        fn
        if fn is not None
        else (
            lambda seq: causal_snapshot_series(
                seq,
                h3_cfg=h3_cfg,
                h14_cfg=h14_cfg,
                h15_cfg=h15_cfg,
                h16_cfg=h16_cfg,
            )
        )
    )
    baseline = list(signal_fn(rows))
    if len(baseline) != len(rows):
        raise MMSpeedHolesValidationError("signal_fn output length must match input frame count")

    rng = random.Random(seed_i)
    prefix_hashes: dict[int, str] = {}
    perturbation_names = ("truncate", "shuffle", "reverse", "negate", "perturb")

    for cut in boundaries:
        prefix = rows[:cut]
        suffix = rows[cut:]
        cut_ts = prefix[-1]["decision_ts_ms"]
        shuffled = suffix.copy()
        rng.shuffle(shuffled)

        def _build_suffix(seq: Sequence[Mapping[str, Any]], *, mutate: bool, negate: bool) -> list[dict[str, Any]]:
            return [
                _retime_and_mutate_frame(fr, cut_ts + k * 60_000, rng, mutate=mutate, negate=negate)
                for k, fr in enumerate(seq, start=1)
            ]

        variants = {
            "truncate": [],
            "shuffle": _build_suffix(shuffled, mutate=False, negate=False),
            "reverse": _build_suffix(suffix[::-1], mutate=False, negate=False),
            "negate": _build_suffix(suffix, mutate=True, negate=True),
            "perturb": _build_suffix(shuffled, mutate=True, negate=False),
        }
        expected = baseline[:cut]
        prefix_hashes[cut] = _prefix_sha256(expected)
        for pname in perturbation_names:
            observed = list(signal_fn(prefix + variants[pname]))[:cut]
            if observed != expected:
                offending = next(i for i, (a, b) in enumerate(zip(expected, observed)) if a != b)
                return {
                    "passed": False,
                    "prefix_sha256": prefix_hashes,
                    "cut": cut,
                    "perturbation": pname,
                    "offending_index": offending,
                    "actual_sha256": _prefix_sha256(observed),
                    "cuts_checked": len(prefix_hashes),
                    "perturbations_checked": perturbation_names,
                }

    return {
        "passed": True,
        "prefix_sha256": prefix_hashes,
        "offending_index": None,
        "cuts_checked": len(prefix_hashes),
        "perturbations_checked": perturbation_names,
    }

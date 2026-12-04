"""Hyperliquid Liquidation-Cascade Map (O2) & Mango/JELLY Manipulation Radar (O4).

Pure offline / paper-shadow research & self-defence engine (Lane A):
``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``.
Zero ``apex.live`` imports, zero network I/O, zero key/signing imports, zero
wall-clock reads, exact ``decimal.Decimal`` arithmetic, fail-closed validation.

Hard Line 1 Compliance
----------------------
APEX NEVER pushes prices, manipulates spot oracles, or self-matches positions
across accounts. O2 trades strictly WITH verified public liquidation-cluster
continuation (inverting C244 ``cascade_fade`` which proved cascades continue).
O4 detects third-party Mango/JELLY manipulation attacks to protect APEX
immediately (``APEX_SELF_DEFENCE_NO_HOLD``, zero size in any attacked HL market)
and emit clean counter-trade signals (fade only after attacker visibility on a
non-attacked venue, or short victim governance token when bad debt prints).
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
# Module-level lane, mode & safety boundaries
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
PROHIBITS_PRICE_PUSHING = True
# O2 participation cap (W62 A4): PROHIBITS_PRICE_PUSHING is enforced on size, not just stated. Every active O2 decision carries
# max_order_notional_usd = min(O2_MAX_DEPTH_PARTICIPATION x resting depth between price and the target cluster,
#                              O2_MAX_VOLUME_1M_PARTICIPATION x 1-minute traded volume).
# Depth between price and cluster is the side we consume (SHORT sells into bids, LONG buys asks) within 1 %, pro-rated when the
# cluster is closer than 1 % and NOT extrapolated beyond 1 % (the book past 1 % is unseen, so it is never counted). 1-minute volume
# is MarketMomentumSnapshot.volume_1m_usd when the feed has it, else volume_1h_usd / 60 (labelled "1H_AVG"). At <= 5 % of the book
# in the way and <= 5 % of a minute's flow, our order follows the cascade; it cannot be what moves price to the cluster.
# Config may tighten either share, never loosen it.
O2_MAX_DEPTH_PARTICIPATION = Decimal("0.05")
O2_MAX_VOLUME_1M_PARTICIPATION = Decimal("0.05")
SCHEMA = "apex.liq_desk.cascade_and_radar.v1"
WAVE33_DESK_FUSED = True  # Wave 33-G opt-in cross-fusion (apply_wave33_desk_fusion); legacy paths unchanged

APEX_SELF_DEFENCE_NO_HOLD = "APEX_SELF_DEFENCE_NO_HOLD"

_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_TWO = _D("2")
_BPS = _D("10000")
_DENSITY_EPS = _D("0.0025")
_MAX_EPOCH_MS = 253_402_300_799_999

_CTX = Context(
    prec=50,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)

_VALID_SIDES = frozenset({"LONG", "SHORT"})
_VALID_TOP_ACCOUNT_SIDES = frozenset({"LONG", "SHORT", "SELF_MATCHED", "UNKNOWN"})

SAMPLE_NOW_MS = 1_795_910_400_000  # 2026-11-29T00:00:00Z


class LiqDeskValidationError(ValueError):
    """Fail-closed validation error for O2/O4 inputs, clocks, and numerics."""


# ---------------------------------------------------------------------------
# Strict Decimal & clock validation helpers (fail-closed)
# ---------------------------------------------------------------------------


def _strict_decimal(value: Any, field: str) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float) or not isinstance(value, (Decimal, int, str)):
        raise LiqDeskValidationError(
            f"{field} must be a finite Decimal/int/str (floats and bools are forbidden)"
        )
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise LiqDeskValidationError(f"{field} cannot be an empty string")
        raw = stripped
    else:
        raw = value
    try:
        num = Decimal(raw)
    except (InvalidOperation, ValueError) as exc:
        raise LiqDeskValidationError(f"{field} is not a valid Decimal: {value!r}") from exc
    if not num.is_finite() or (num != _ZERO and abs(num.adjusted()) > 999):
        raise LiqDeskValidationError(f"{field} must be a finite Decimal within safe range")
    return _ZERO if num == _ZERO else num


def _strict_positive(value: Any, field: str) -> Decimal:
    num = _strict_decimal(value, field)
    if num <= _ZERO:
        raise LiqDeskValidationError(f"{field} must be strictly positive")
    return num


def _strict_nonneg(value: Any, field: str) -> Decimal:
    num = _strict_decimal(value, field)
    if num < _ZERO:
        raise LiqDeskValidationError(f"{field} must be non-negative")
    return num


def _strict_unit(value: Any, field: str) -> Decimal:
    num = _strict_decimal(value, field)
    if num < _ZERO or num > _ONE:
        raise LiqDeskValidationError(f"{field} must lie in [0, 1]")
    return num


def _strict_int(
    value: Any,
    field: str,
    min_val: int = 0,
    max_val: int = _MAX_EPOCH_MS,
) -> int:
    if type(value) is not int:
        raise LiqDeskValidationError(f"{field} must be an exact int (got {type(value).__name__})")
    if value < min_val or value > max_val:
        raise LiqDeskValidationError(f"{field} out of bounds [{min_val}, {max_val}]: {value}")
    return value


def _strict_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise LiqDeskValidationError(f"{field} must be a non-empty string")
    return value.strip()


def _strict_bool(value: Any, field: str) -> bool:
    if type(value) is not bool:
        raise LiqDeskValidationError(f"{field} must be a bool")
    return value


def _validate_fresh_ts(ts_ms: Any, now_ms: int, max_age_ms: int, field: str) -> int:
    ts = _strict_int(ts_ms, field)
    if ts > now_ms:
        raise LiqDeskValidationError(f"future timestamp rejected for {field}: {ts} > {now_ms}")
    if now_ms - ts > max_age_ms:
        raise LiqDeskValidationError(
            f"stale timestamp rejected for {field}: age {now_ms - ts}ms > max {max_age_ms}ms"
        )
    return ts


# ---------------------------------------------------------------------------
# Deterministic canonical JSON & SHA-256 hashing
# ---------------------------------------------------------------------------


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
        raise LiqDeskValidationError("float encountered during canonicalization")
    if isinstance(obj, Mapping):
        return {str(k): _canonicalize(obj[k]) for k in sorted(obj.keys(), key=str)}
    if isinstance(obj, (list, tuple)):
        return [_canonicalize(item) for item in obj]
    raise LiqDeskValidationError(f"unsupported type in canonical payload: {type(obj).__name__}")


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
# Data models — O2 & O4
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PublicLeveragedPosition:
    position_id: str
    wallet: str
    coin: str
    side: str
    notional_usd: Decimal
    entry_px: Decimal
    liq_px: Decimal
    leverage: Decimal
    ts_ms: int


@dataclass(frozen=True)
class MarketMomentumSnapshot:
    coin: str
    mark_px: Decimal
    prev_mark_px: Decimal
    oi_usd: Decimal
    volume_1h_usd: Decimal
    bid_depth_1pct_usd: Decimal
    ask_depth_1pct_usd: Decimal
    ts_ms: int
    recently_fired_cluster_px: Decimal | None = None
    recently_fired_cluster_side: str | None = None
    recently_fired_notional_usd: Decimal = _ZERO
    recently_fired_ts_ms: int | None = None
    volume_1m_usd: Decimal | None = None


@dataclass(frozen=True)
class O2CascadeConfig:
    bucket_width_bps: Decimal = _D("50")
    max_distance_pct: Decimal = _D("0.08")
    min_cluster_notional_usd: Decimal = _D("250000")
    min_cluster_oi_share: Decimal = _D("0.015")
    min_cluster_depth_ratio: Decimal = _D("1.50")
    magnet_max_distance_pct: Decimal = _D("0.03")
    magnet_min_distance_pct: Decimal = _D("0.002")
    min_momentum_pct: Decimal = _D("0.003")
    stop_distance_mult: Decimal = _D("1.5")
    chain_window_ms: int = 300_000
    chain_max_next_distance_pct: Decimal = _D("0.05")
    chain_min_fired_notional_usd: Decimal = _D("250000")
    veto_distance_pct: Decimal = _D("0.035")
    veto_min_cluster_notional_usd: Decimal = _D("200000")
    hl_taker_fee_bps: Decimal = _D("4.5")
    hl_slippage_bps: Decimal = _D("4.0")
    max_age_ms: int = 30_000
    max_depth_participation: Decimal = O2_MAX_DEPTH_PARTICIPATION
    max_volume_1m_participation: Decimal = O2_MAX_VOLUME_1M_PARTICIPATION


@dataclass(frozen=True)
class LiquidationCluster:
    bucket_index: int
    side: str
    bucket_low_px: Decimal
    bucket_high_px: Decimal
    center_px: Decimal
    total_notional_usd: Decimal
    position_count: int
    unique_wallets: int
    avg_leverage: Decimal
    distance_pct: Decimal
    oi_share: Decimal
    depth_ratio: Decimal
    density_score: Decimal
    is_dense: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "bucket_index": self.bucket_index,
            "side": self.side,
            "bucket_low_px": self.bucket_low_px,
            "bucket_high_px": self.bucket_high_px,
            "center_px": self.center_px,
            "total_notional_usd": self.total_notional_usd,
            "position_count": self.position_count,
            "unique_wallets": self.unique_wallets,
            "avg_leverage": self.avg_leverage,
            "distance_pct": self.distance_pct,
            "oi_share": self.oi_share,
            "depth_ratio": self.depth_ratio,
            "density_score": self.density_score,
            "is_dense": self.is_dense,
        }


@dataclass(frozen=True)
class O2ControlEpisode:
    episode_id: str
    coin: str
    direction: str
    entry_px: Decimal
    target_distance_pct: Decimal
    realized_return_pct: Decimal
    hit_target: bool
    control_return_pct: Decimal | None = None
    control_hit_target: bool | None = None


@dataclass(frozen=True)
class OracleSourceMarketState:
    token: str
    spot_venue: str
    spot_pump_pct: Decimal
    pump_window_minutes: Decimal
    spot_depth_2pct_usd: Decimal
    perp_oi_usd: Decimal
    perp_market_cap_usd: Decimal
    top_account_oi_usd: Decimal
    top_account_id: str
    top_account_side: str
    perp_venue: str
    ts_ms: int
    lending_protocol: str | None = None
    lending_pool_tvl_usd: Decimal = _ZERO
    collateral_concentration_pct: Decimal = _ZERO
    borrowed_against_collateral_usd: Decimal = _ZERO
    bad_debt_usd: Decimal = _ZERO
    victim_governance_token: str | None = None
    attacker_position_visible: bool = False
    hlp_or_vault_exposure_usd: Decimal = _ZERO


@dataclass(frozen=True)
class O4RadarConfig:
    thin_depth_max_usd: Decimal = _D("250000")
    pump_pct_alert: Decimal = _D("0.50")
    pump_to_depth_ratio_alert: Decimal = _D("2.0")
    low_cap_max_mcap_usd: Decimal = _D("150000000")
    single_account_oi_share_alert: Decimal = _D("0.30")
    single_account_min_notional_usd: Decimal = _D("500000")
    collateral_concentration_alert: Decimal = _D("0.25")
    bad_debt_short_min_usd: Decimal = _D("100000")
    bad_debt_tvl_share_min: Decimal = _D("0.01")
    max_age_ms: int = 30_000


# ---------------------------------------------------------------------------
# Config & entity coercion / validation
# ---------------------------------------------------------------------------


def _validate_o2_cfg(cfg: O2CascadeConfig | None) -> O2CascadeConfig:
    c = cfg or O2CascadeConfig()
    if not isinstance(c, O2CascadeConfig):
        raise LiqDeskValidationError("cfg must be an O2CascadeConfig")
    bucket_width = _strict_positive(c.bucket_width_bps, "bucket_width_bps")
    max_dist = _strict_positive(c.max_distance_pct, "max_distance_pct")
    if max_dist > _ONE:
        raise LiqDeskValidationError("max_distance_pct must be <= 1")
    mag_max = _strict_positive(c.magnet_max_distance_pct, "magnet_max_distance_pct")
    mag_min = _strict_nonneg(c.magnet_min_distance_pct, "magnet_min_distance_pct")
    if mag_min >= mag_max:
        raise LiqDeskValidationError("magnet_min_distance_pct must be < magnet_max_distance_pct")
    return O2CascadeConfig(
        bucket_width_bps=bucket_width,
        max_distance_pct=max_dist,
        min_cluster_notional_usd=_strict_positive(c.min_cluster_notional_usd, "min_cluster_notional_usd"),
        min_cluster_oi_share=_strict_unit(c.min_cluster_oi_share, "min_cluster_oi_share"),
        min_cluster_depth_ratio=_strict_positive(c.min_cluster_depth_ratio, "min_cluster_depth_ratio"),
        magnet_max_distance_pct=mag_max,
        magnet_min_distance_pct=mag_min,
        min_momentum_pct=_strict_positive(c.min_momentum_pct, "min_momentum_pct"),
        stop_distance_mult=_strict_positive(c.stop_distance_mult, "stop_distance_mult"),
        chain_window_ms=_strict_int(c.chain_window_ms, "chain_window_ms", 1),
        chain_max_next_distance_pct=_strict_positive(c.chain_max_next_distance_pct, "chain_max_next_distance_pct"),
        chain_min_fired_notional_usd=_strict_positive(c.chain_min_fired_notional_usd, "chain_min_fired_notional_usd"),
        veto_distance_pct=_strict_positive(c.veto_distance_pct, "veto_distance_pct"),
        veto_min_cluster_notional_usd=_strict_positive(
            c.veto_min_cluster_notional_usd, "veto_min_cluster_notional_usd"
        ),
        hl_taker_fee_bps=_strict_nonneg(c.hl_taker_fee_bps, "hl_taker_fee_bps"),
        hl_slippage_bps=_strict_nonneg(c.hl_slippage_bps, "hl_slippage_bps"),
        max_age_ms=_strict_int(c.max_age_ms, "max_age_ms", 1),
        max_depth_participation=_strict_share(c.max_depth_participation, "max_depth_participation", O2_MAX_DEPTH_PARTICIPATION),
        max_volume_1m_participation=_strict_share(
            c.max_volume_1m_participation, "max_volume_1m_participation", O2_MAX_VOLUME_1M_PARTICIPATION
        ),
    )


def _strict_share(value: Any, field: str, ceiling: Decimal) -> Decimal:
    """A participation share in (0, ceiling]: config may tighten the O2 cap, never loosen it."""
    v = _strict_positive(value, field)
    if v > ceiling:
        raise LiqDeskValidationError(f"{field} must be <= {ceiling} (no price pushing)")
    return v


def o2_participation_cap(
    mkt: MarketMomentumSnapshot,
    trade_dir: str,
    distance_pct: Decimal,
    c: O2CascadeConfig,
    requested_notional_usd: Any = None,
) -> dict[str, Any]:
    """Size cap for one O2 decision (see O2_MAX_DEPTH_PARTICIPATION): the cap, the sized order and both participation ratios."""
    with localcontext(_CTX):
        depth_1pct = mkt.bid_depth_1pct_usd if trade_dir == "SHORT" else mkt.ask_depth_1pct_usd
        depth_between = depth_1pct * min(_strict_positive(distance_pct, "distance_pct") / _D("0.01"), _ONE)
        if mkt.volume_1m_usd is not None:
            vol_1m, vol_src = mkt.volume_1m_usd, "1M_FEED"
        else:
            vol_1m, vol_src = mkt.volume_1h_usd / _D("60"), "1H_AVG"
        depth_cap = c.max_depth_participation * depth_between
        volume_cap = c.max_volume_1m_participation * vol_1m
        cap = min(depth_cap, volume_cap)
        requested = None if requested_notional_usd is None else _strict_positive(requested_notional_usd, "requested_notional_usd")
        sized = cap if requested is None else min(requested, cap)
        return {
            "max_order_notional_usd": cap,
            "order_notional_usd": sized,
            "requested_notional_usd": requested,
            "capped": requested is not None and requested > cap,
            "binding_limit": "DEPTH" if depth_cap <= volume_cap else "VOLUME_1M",
            "depth_between_usd": depth_between,
            "volume_1m_usd": vol_1m,
            "volume_1m_source": vol_src,
            "depth_participation": sized / depth_between,
            "volume_1m_participation": sized / vol_1m,
            "max_depth_participation": c.max_depth_participation,
            "max_volume_1m_participation": c.max_volume_1m_participation,
        }


def _validate_o4_cfg(cfg: O4RadarConfig | None) -> O4RadarConfig:
    c = cfg or O4RadarConfig()
    if not isinstance(c, O4RadarConfig):
        raise LiqDeskValidationError("cfg must be an O4RadarConfig")
    return O4RadarConfig(
        thin_depth_max_usd=_strict_positive(c.thin_depth_max_usd, "thin_depth_max_usd"),
        pump_pct_alert=_strict_positive(c.pump_pct_alert, "pump_pct_alert"),
        pump_to_depth_ratio_alert=_strict_positive(c.pump_to_depth_ratio_alert, "pump_to_depth_ratio_alert"),
        low_cap_max_mcap_usd=_strict_positive(c.low_cap_max_mcap_usd, "low_cap_max_mcap_usd"),
        single_account_oi_share_alert=_strict_unit(
            c.single_account_oi_share_alert, "single_account_oi_share_alert"
        ),
        single_account_min_notional_usd=_strict_positive(
            c.single_account_min_notional_usd, "single_account_min_notional_usd"
        ),
        collateral_concentration_alert=_strict_unit(
            c.collateral_concentration_alert, "collateral_concentration_alert"
        ),
        bad_debt_short_min_usd=_strict_positive(c.bad_debt_short_min_usd, "bad_debt_short_min_usd"),
        bad_debt_tvl_share_min=_strict_unit(c.bad_debt_tvl_share_min, "bad_debt_tvl_share_min"),
        max_age_ms=_strict_int(c.max_age_ms, "max_age_ms", 1),
    )


def _coerce_position(raw: PublicLeveragedPosition | Mapping[str, Any], now_ms: int, max_age_ms: int) -> PublicLeveragedPosition:
    if isinstance(raw, Mapping):
        try:
            pos = PublicLeveragedPosition(**raw)
        except TypeError as exc:
            raise LiqDeskValidationError(f"invalid PublicLeveragedPosition fields: {exc}") from exc
    elif isinstance(raw, PublicLeveragedPosition):
        pos = raw
    else:
        raise LiqDeskValidationError("position must be PublicLeveragedPosition or mapping")
    side = _strict_str(pos.side, "position.side").upper()
    if side not in _VALID_SIDES:
        raise LiqDeskValidationError(f"position.side must be LONG or SHORT (got {side!r})")
    lev = _strict_decimal(pos.leverage, "position.leverage")
    if lev < _ONE:
        raise LiqDeskValidationError("position.leverage must be >= 1")
    ts = _validate_fresh_ts(pos.ts_ms, now_ms, max_age_ms, f"position[{pos.position_id}].ts_ms")
    return PublicLeveragedPosition(
        position_id=_strict_str(pos.position_id, "position.position_id"),
        wallet=_strict_str(pos.wallet, "position.wallet"),
        coin=_strict_str(pos.coin, "position.coin").upper(),
        side=side,
        notional_usd=_strict_positive(pos.notional_usd, "position.notional_usd"),
        entry_px=_strict_positive(pos.entry_px, "position.entry_px"),
        liq_px=_strict_positive(pos.liq_px, "position.liq_px"),
        leverage=lev,
        ts_ms=ts,
    )


def _coerce_market(raw: MarketMomentumSnapshot | Mapping[str, Any], now_ms: int, max_age_ms: int) -> MarketMomentumSnapshot:
    if isinstance(raw, Mapping):
        try:
            mkt = MarketMomentumSnapshot(**raw)
        except TypeError as exc:
            raise LiqDeskValidationError(f"invalid MarketMomentumSnapshot fields: {exc}") from exc
    elif isinstance(raw, MarketMomentumSnapshot):
        mkt = raw
    else:
        raise LiqDeskValidationError("market must be MarketMomentumSnapshot or mapping")
    ts = _validate_fresh_ts(mkt.ts_ms, now_ms, max_age_ms, "market.ts_ms")
    fired_px = (
        None
        if mkt.recently_fired_cluster_px is None
        else _strict_positive(mkt.recently_fired_cluster_px, "market.recently_fired_cluster_px")
    )
    fired_side = None
    if mkt.recently_fired_cluster_side is not None:
        fired_side = _strict_str(mkt.recently_fired_cluster_side, "market.recently_fired_cluster_side").upper()
        if fired_side not in _VALID_SIDES:
            raise LiqDeskValidationError("market.recently_fired_cluster_side must be LONG or SHORT")
    fired_ntl = _strict_nonneg(mkt.recently_fired_notional_usd, "market.recently_fired_notional_usd")
    fired_ts = None
    if mkt.recently_fired_ts_ms is not None:
        fired_ts = _strict_int(mkt.recently_fired_ts_ms, "market.recently_fired_ts_ms")
        if fired_ts > now_ms:
            raise LiqDeskValidationError(
                f"future timestamp rejected for recently_fired_ts_ms: {fired_ts} > {now_ms}"
            )
    return MarketMomentumSnapshot(
        coin=_strict_str(mkt.coin, "market.coin").upper(),
        mark_px=_strict_positive(mkt.mark_px, "market.mark_px"),
        prev_mark_px=_strict_positive(mkt.prev_mark_px, "market.prev_mark_px"),
        oi_usd=_strict_positive(mkt.oi_usd, "market.oi_usd"),
        volume_1h_usd=_strict_positive(mkt.volume_1h_usd, "market.volume_1h_usd"),
        bid_depth_1pct_usd=_strict_positive(mkt.bid_depth_1pct_usd, "market.bid_depth_1pct_usd"),
        ask_depth_1pct_usd=_strict_positive(mkt.ask_depth_1pct_usd, "market.ask_depth_1pct_usd"),
        ts_ms=ts,
        recently_fired_cluster_px=fired_px,
        recently_fired_cluster_side=fired_side,
        recently_fired_notional_usd=fired_ntl,
        recently_fired_ts_ms=fired_ts,
        volume_1m_usd=None if mkt.volume_1m_usd is None else _strict_positive(mkt.volume_1m_usd, "market.volume_1m_usd"),
    )


def _coerce_oracle_state(
    raw: OracleSourceMarketState | Mapping[str, Any],
    now_ms: int,
    max_age_ms: int,
) -> OracleSourceMarketState:
    if isinstance(raw, Mapping):
        try:
            st = OracleSourceMarketState(**raw)
        except TypeError as exc:
            raise LiqDeskValidationError(f"invalid OracleSourceMarketState fields: {exc}") from exc
    elif isinstance(raw, OracleSourceMarketState):
        st = raw
    else:
        raise LiqDeskValidationError("oracle state must be OracleSourceMarketState or mapping")
    ts = _validate_fresh_ts(st.ts_ms, now_ms, max_age_ms, f"oracle[{st.token}].ts_ms")
    top_side = _strict_str(st.top_account_side, "top_account_side").upper()
    if top_side not in _VALID_TOP_ACCOUNT_SIDES:
        raise LiqDeskValidationError(f"invalid top_account_side: {top_side!r}")
    perp_oi = _strict_nonneg(st.perp_oi_usd, "perp_oi_usd")
    top_oi = _strict_nonneg(st.top_account_oi_usd, "top_account_oi_usd")
    if perp_oi > _ZERO and top_oi > perp_oi:
        raise LiqDeskValidationError("top_account_oi_usd cannot exceed perp_oi_usd")
    gov_tok = (
        None
        if st.victim_governance_token is None
        else _strict_str(st.victim_governance_token, "victim_governance_token").upper()
    )
    lending_proto = (
        None if st.lending_protocol is None else _strict_str(st.lending_protocol, "lending_protocol")
    )
    return OracleSourceMarketState(
        token=_strict_str(st.token, "token").upper(),
        spot_venue=_strict_str(st.spot_venue, "spot_venue").lower(),
        spot_pump_pct=_strict_decimal(st.spot_pump_pct, "spot_pump_pct"),
        pump_window_minutes=_strict_positive(st.pump_window_minutes, "pump_window_minutes"),
        spot_depth_2pct_usd=_strict_positive(st.spot_depth_2pct_usd, "spot_depth_2pct_usd"),
        perp_oi_usd=perp_oi,
        perp_market_cap_usd=_strict_positive(st.perp_market_cap_usd, "perp_market_cap_usd"),
        top_account_oi_usd=top_oi,
        top_account_id=_strict_str(st.top_account_id, "top_account_id"),
        top_account_side=top_side,
        perp_venue=_strict_str(st.perp_venue, "perp_venue").lower(),
        ts_ms=ts,
        lending_protocol=lending_proto,
        lending_pool_tvl_usd=_strict_nonneg(st.lending_pool_tvl_usd, "lending_pool_tvl_usd"),
        collateral_concentration_pct=_strict_unit(
            st.collateral_concentration_pct, "collateral_concentration_pct"
        ),
        borrowed_against_collateral_usd=_strict_nonneg(
            st.borrowed_against_collateral_usd, "borrowed_against_collateral_usd"
        ),
        bad_debt_usd=_strict_nonneg(st.bad_debt_usd, "bad_debt_usd"),
        victim_governance_token=gov_tok,
        attacker_position_visible=_strict_bool(st.attacker_position_visible, "attacker_position_visible"),
        hlp_or_vault_exposure_usd=_strict_nonneg(st.hlp_or_vault_exposure_usd, "hlp_or_vault_exposure_usd"),
    )


def _round_trip_cost_pct(cfg: O2CascadeConfig) -> Decimal:
    return (_TWO * (cfg.hl_taker_fee_bps + cfg.hl_slippage_bps)) / _BPS


# ---------------------------------------------------------------------------
# O2: Hyperliquid Public Liquidation Map
# ---------------------------------------------------------------------------


def build_hl_liquidation_map(
    positions: Sequence[PublicLeveragedPosition | Mapping[str, Any]],
    market: MarketMomentumSnapshot | Mapping[str, Any],
    now_ms: int,
    cfg: O2CascadeConfig | None = None,
) -> dict[str, Any]:
    """Aggregate public HL leveraged positions into price-bucket density clusters."""
    now = _strict_int(now_ms, "now_ms")
    c = _validate_o2_cfg(cfg)
    mkt = _coerce_market(market, now, c.max_age_ms)

    with localcontext(_CTX):
        step_px = mkt.mark_px * (c.bucket_width_bps / _BPS)
        momentum_pct = (mkt.mark_px - mkt.prev_mark_px) / mkt.prev_mark_px

        buckets: dict[tuple[str, int], list[PublicLeveragedPosition]] = {}
        seen_pos_ids: set[str] = set()
        already_breached_long_usd = _ZERO
        already_breached_short_usd = _ZERO
        out_of_range_count = 0
        matched_positions = 0

        for raw in positions:
            pos = _coerce_position(raw, now, c.max_age_ms)
            if pos.position_id in seen_pos_ids:
                raise LiqDeskValidationError(f"duplicate position_id: {pos.position_id}")
            seen_pos_ids.add(pos.position_id)
            if pos.coin != mkt.coin:
                continue
            matched_positions += 1
            if pos.side == "LONG" and pos.liq_px >= mkt.mark_px:
                already_breached_long_usd += pos.notional_usd
                continue
            if pos.side == "SHORT" and pos.liq_px <= mkt.mark_px:
                already_breached_short_usd += pos.notional_usd
                continue

            dist_pct = abs(pos.liq_px - mkt.mark_px) / mkt.mark_px
            if dist_pct > c.max_distance_pct:
                out_of_range_count += 1
                continue

            offset = (pos.liq_px - mkt.mark_px) / step_px
            bucket_idx = int(offset.to_integral_value(rounding=ROUND_FLOOR))
            if pos.side == "LONG" and bucket_idx >= 0:
                bucket_idx = -1
            elif pos.side == "SHORT" and bucket_idx < 0:
                bucket_idx = 0
            buckets.setdefault((pos.side, bucket_idx), []).append(pos)

        long_clusters: list[LiquidationCluster] = []
        short_clusters: list[LiquidationCluster] = []

        for (side, b_idx), items in sorted(buckets.items()):
            total_ntl = sum((p.notional_usd for p in items), _ZERO)
            weighted_px = sum((p.notional_usd * p.liq_px for p in items), _ZERO) / total_ntl
            avg_lev = sum((p.notional_usd * p.leverage for p in items), _ZERO) / total_ntl
            dist_pct = abs(weighted_px - mkt.mark_px) / mkt.mark_px
            oi_share = total_ntl / mkt.oi_usd
            rel_depth = mkt.bid_depth_1pct_usd if side == "LONG" else mkt.ask_depth_1pct_usd
            depth_ratio = total_ntl / rel_depth
            density_score = total_ntl / (dist_pct + _DENSITY_EPS)
            is_dense = (
                total_ntl >= c.min_cluster_notional_usd
                and oi_share >= c.min_cluster_oi_share
                and depth_ratio >= c.min_cluster_depth_ratio
            )
            low_px = mkt.mark_px + (_D(b_idx) * step_px)
            high_px = mkt.mark_px + (_D(b_idx + 1) * step_px)
            cluster = LiquidationCluster(
                bucket_index=b_idx,
                side=side,
                bucket_low_px=low_px,
                bucket_high_px=high_px,
                center_px=weighted_px,
                total_notional_usd=total_ntl,
                position_count=len(items),
                unique_wallets=len({p.wallet for p in items}),
                avg_leverage=avg_lev,
                distance_pct=dist_pct,
                oi_share=oi_share,
                depth_ratio=depth_ratio,
                density_score=density_score,
                is_dense=is_dense,
            )
            if side == "LONG":
                long_clusters.append(cluster)
            else:
                short_clusters.append(cluster)

        long_clusters.sort(key=lambda cl: (cl.distance_pct, -cl.total_notional_usd))
        short_clusters.sort(key=lambda cl: (cl.distance_pct, -cl.total_notional_usd))

        dense_long = [cl for cl in long_clusters if cl.is_dense]
        dense_short = [cl for cl in short_clusters if cl.is_dense]

        return {
            "coin": mkt.coin,
            "now_ms": now,
            "mark_px": mkt.mark_px,
            "prev_mark_px": mkt.prev_mark_px,
            "momentum_pct": momentum_pct,
            "oi_usd": mkt.oi_usd,
            "bucket_width_bps": c.bucket_width_bps,
            "step_px": step_px,
            "matched_position_count": matched_positions,
            "out_of_range_count": out_of_range_count,
            "already_breached_long_usd": already_breached_long_usd,
            "already_breached_short_usd": already_breached_short_usd,
            "long_clusters": [cl.to_dict() for cl in long_clusters],
            "short_clusters": [cl.to_dict() for cl in short_clusters],
            "dense_long_count": len(dense_long),
            "dense_short_count": len(dense_short),
            "nearest_dense_long": dense_long[0].to_dict() if dense_long else None,
            "nearest_dense_short": dense_short[0].to_dict() if dense_short else None,
        }


# ---------------------------------------------------------------------------
# O2a: front_run_magnet (strictly directional — NEVER fade cascades)
# ---------------------------------------------------------------------------


def evaluate_front_run_magnet(
    liq_map: Mapping[str, Any],
    market: MarketMomentumSnapshot | Mapping[str, Any],
    now_ms: int,
    cfg: O2CascadeConfig | None = None,
    *,
    o4_self_defence_veto: bool = False,
    requested_notional_usd: Any = None,
) -> dict[str, Any]:
    """Trade INTO a nearby dense liquidation cluster with confirming momentum; cover AT cluster. Size is capped by
    o2_participation_cap: a requested_notional_usd above the cap is cut to it; the ratios are logged under "participation"."""
    now = _strict_int(now_ms, "now_ms")
    c = _validate_o2_cfg(cfg)
    mkt = _coerce_market(market, now, c.max_age_ms)
    _strict_bool(o4_self_defence_veto, "o4_self_defence_veto")
    if liq_map.get("coin") != mkt.coin:
        raise LiqDeskValidationError(
            f"liq_map coin {liq_map.get('coin')!r} does not match market coin {mkt.coin!r}"
        )

    if o4_self_defence_veto:
        return {
            "strategy": "front_run_magnet",
            "coin": mkt.coin,
            "active": False,
            "action": "BLOCKED_O4_SELF_DEFENCE",
            "direction": "FLAT",
            "never_fades_cascade": True,
            "max_size_multiplier": _ZERO,
            "reason": APEX_SELF_DEFENCE_NO_HOLD,
        }

    with localcontext(_CTX):
        momentum_pct = (mkt.mark_px - mkt.prev_mark_px) / mkt.prev_mark_px
        rt_cost = _round_trip_cost_pct(c)

        if abs(momentum_pct) < c.min_momentum_pct:
            return {
                "strategy": "front_run_magnet",
                "coin": mkt.coin,
                "active": False,
                "action": "FLAT",
                "direction": "FLAT",
                "never_fades_cascade": True,
                "momentum_pct": momentum_pct,
                "round_trip_cost_pct": rt_cost,
                "reason": "MOMENTUM_BELOW_THRESHOLD",
            }

        # Strictly follow momentum toward the cluster in its path (never fade!).
        if momentum_pct <= -c.min_momentum_pct:
            target_side = "LONG"
            trade_dir = "SHORT"
            action_name = "SHORT_INTO_LONG_CLUSTER"
            candidates = liq_map.get("long_clusters", ())
        else:
            target_side = "SHORT"
            trade_dir = "LONG"
            action_name = "LONG_INTO_SHORT_CLUSTER"
            candidates = liq_map.get("short_clusters", ())

        eligible = [
            cl
            for cl in candidates
            if cl["is_dense"]
            and c.magnet_min_distance_pct <= cl["distance_pct"] <= c.magnet_max_distance_pct
        ]
        if not eligible:
            return {
                "strategy": "front_run_magnet",
                "coin": mkt.coin,
                "active": False,
                "action": "FLAT",
                "direction": "FLAT",
                "never_fades_cascade": True,
                "momentum_pct": momentum_pct,
                "round_trip_cost_pct": rt_cost,
                "reason": f"NO_ELIGIBLE_DENSE_{target_side}_CLUSTER_IN_MAGNET_RANGE",
            }

        target = min(eligible, key=lambda cl: (cl["distance_pct"], -cl["density_score"]))
        gross_move_pct = target["distance_pct"]
        expected_net_pct = gross_move_pct - rt_cost
        if expected_net_pct <= _ZERO:
            return {
                "strategy": "front_run_magnet",
                "coin": mkt.coin,
                "active": False,
                "action": "FLAT",
                "direction": "FLAT",
                "never_fades_cascade": True,
                "momentum_pct": momentum_pct,
                "gross_move_pct": gross_move_pct,
                "round_trip_cost_pct": rt_cost,
                "expected_net_pct": expected_net_pct,
                "reason": "EDGE_BELOW_ROUND_TRIP_FRICTION",
            }

        stop_offset = c.stop_distance_mult * gross_move_pct
        stop_px = mkt.mark_px * (_ONE + stop_offset) if trade_dir == "SHORT" else mkt.mark_px * (_ONE - stop_offset)
        participation = o2_participation_cap(mkt, trade_dir, gross_move_pct, c, requested_notional_usd)

        return {
            "strategy": "front_run_magnet",
            "coin": mkt.coin,
            "active": True,
            "action": action_name,
            "direction": trade_dir,
            "never_fades_cascade": True,
            "entry_px": mkt.mark_px,
            "cover_target_px": target["center_px"],
            "stop_px": stop_px,
            "momentum_pct": momentum_pct,
            "gross_move_pct": gross_move_pct,
            "round_trip_cost_pct": rt_cost,
            "expected_net_pct": expected_net_pct,
            "target_cluster": target,
            "max_order_notional_usd": participation["max_order_notional_usd"],
            "participation": participation,
            "reason": "MAGNET_PULL_CONFIRMED",
        }


# ---------------------------------------------------------------------------
# O2b: ride_chain (Cluster 1 fires -> ride continuation to Cluster 2)
# ---------------------------------------------------------------------------


def evaluate_ride_chain(
    liq_map: Mapping[str, Any],
    market: MarketMomentumSnapshot | Mapping[str, Any],
    now_ms: int,
    cfg: O2CascadeConfig | None = None,
    *,
    o4_self_defence_veto: bool = False,
    requested_notional_usd: Any = None,
) -> dict[str, Any]:
    """When Cluster 1 fires, ride continuation momentum toward Cluster 2 (size capped by o2_participation_cap)."""
    now = _strict_int(now_ms, "now_ms")
    c = _validate_o2_cfg(cfg)
    mkt = _coerce_market(market, now, c.max_age_ms)
    _strict_bool(o4_self_defence_veto, "o4_self_defence_veto")
    if liq_map.get("coin") != mkt.coin:
        raise LiqDeskValidationError(
            f"liq_map coin {liq_map.get('coin')!r} does not match market coin {mkt.coin!r}"
        )

    if o4_self_defence_veto:
        return {
            "strategy": "ride_chain",
            "coin": mkt.coin,
            "active": False,
            "action": "BLOCKED_O4_SELF_DEFENCE",
            "direction": "FLAT",
            "never_fades_cascade": True,
            "max_size_multiplier": _ZERO,
            "reason": APEX_SELF_DEFENCE_NO_HOLD,
        }

    with localcontext(_CTX):
        rt_cost = _round_trip_cost_pct(c)
        if (
            mkt.recently_fired_cluster_px is None
            or mkt.recently_fired_cluster_side is None
            or mkt.recently_fired_ts_ms is None
        ):
            return {
                "strategy": "ride_chain",
                "coin": mkt.coin,
                "active": False,
                "action": "FLAT",
                "direction": "FLAT",
                "never_fades_cascade": True,
                "reason": "NO_CLUSTER_1_FIRE",
            }

        fire_age_ms = now - mkt.recently_fired_ts_ms
        if fire_age_ms > c.chain_window_ms:
            return {
                "strategy": "ride_chain",
                "coin": mkt.coin,
                "active": False,
                "action": "FLAT",
                "direction": "FLAT",
                "never_fades_cascade": True,
                "fire_age_ms": fire_age_ms,
                "reason": "CLUSTER_1_CHAIN_WINDOW_EXPIRED",
            }

        if mkt.recently_fired_notional_usd < c.chain_min_fired_notional_usd:
            return {
                "strategy": "ride_chain",
                "coin": mkt.coin,
                "active": False,
                "action": "FLAT",
                "direction": "FLAT",
                "never_fades_cascade": True,
                "reason": "CLUSTER_1_NOTIONAL_TOO_SMALL",
            }

        momentum_pct = (mkt.mark_px - mkt.prev_mark_px) / mkt.prev_mark_px
        fired_side = mkt.recently_fired_cluster_side
        fired_px = mkt.recently_fired_cluster_px

        if fired_side == "LONG":
            # Longs liquidated -> downward forced selling; must NOT fade upward bounces
            if momentum_pct > _ZERO:
                return {
                    "strategy": "ride_chain",
                    "coin": mkt.coin,
                    "active": False,
                    "action": "FLAT",
                    "direction": "FLAT",
                    "never_fades_cascade": True,
                    "momentum_pct": momentum_pct,
                    "reason": "MOMENTUM_REVERSED_AGAINST_DOWNWARD_CHAIN",
                }
            floor_anchor = min(mkt.mark_px, fired_px)
            next_clusters = [
                cl
                for cl in liq_map.get("long_clusters", ())
                if cl["is_dense"]
                and cl["center_px"] < floor_anchor
                and cl["distance_pct"] <= c.chain_max_next_distance_pct
            ]
            trade_dir = "SHORT"
            action_name = "RIDE_CHAIN_SHORT_TO_CLUSTER_2"
        else:
            if momentum_pct < _ZERO:
                return {
                    "strategy": "ride_chain",
                    "coin": mkt.coin,
                    "active": False,
                    "action": "FLAT",
                    "direction": "FLAT",
                    "never_fades_cascade": True,
                    "momentum_pct": momentum_pct,
                    "reason": "MOMENTUM_REVERSED_AGAINST_UPWARD_CHAIN",
                }
            ceil_anchor = max(mkt.mark_px, fired_px)
            next_clusters = [
                cl
                for cl in liq_map.get("short_clusters", ())
                if cl["is_dense"]
                and cl["center_px"] > ceil_anchor
                and cl["distance_pct"] <= c.chain_max_next_distance_pct
            ]
            trade_dir = "LONG"
            action_name = "RIDE_CHAIN_LONG_TO_CLUSTER_2"

        if not next_clusters:
            return {
                "strategy": "ride_chain",
                "coin": mkt.coin,
                "active": False,
                "action": "FLAT",
                "direction": "FLAT",
                "never_fades_cascade": True,
                "cluster_1_px": fired_px,
                "reason": "NO_CLUSTER_2_IN_CHAIN_RANGE",
            }

        cluster_2 = min(next_clusters, key=lambda cl: (cl["distance_pct"], -cl["density_score"]))
        gross_move_pct = cluster_2["distance_pct"]
        expected_net_pct = gross_move_pct - rt_cost
        if expected_net_pct <= _ZERO:
            return {
                "strategy": "ride_chain",
                "coin": mkt.coin,
                "active": False,
                "action": "FLAT",
                "direction": "FLAT",
                "never_fades_cascade": True,
                "gross_move_pct": gross_move_pct,
                "round_trip_cost_pct": rt_cost,
                "expected_net_pct": expected_net_pct,
                "reason": "CLUSTER_2_EDGE_BELOW_FRICTION",
            }

        stop_offset = c.stop_distance_mult * gross_move_pct
        stop_px = mkt.mark_px * (_ONE + stop_offset) if trade_dir == "SHORT" else mkt.mark_px * (_ONE - stop_offset)
        participation = o2_participation_cap(mkt, trade_dir, gross_move_pct, c, requested_notional_usd)

        return {
            "strategy": "ride_chain",
            "coin": mkt.coin,
            "active": True,
            "action": action_name,
            "direction": trade_dir,
            "never_fades_cascade": True,
            "entry_px": mkt.mark_px,
            "cluster_1_px": fired_px,
            "cluster_1_notional_usd": mkt.recently_fired_notional_usd,
            "cluster_2_target_px": cluster_2["center_px"],
            "stop_px": stop_px,
            "fire_age_ms": fire_age_ms,
            "momentum_pct": momentum_pct,
            "gross_move_pct": gross_move_pct,
            "round_trip_cost_pct": rt_cost,
            "expected_net_pct": expected_net_pct,
            "cluster_2": cluster_2,
            "max_order_notional_usd": participation["max_order_notional_usd"],
            "participation": participation,
            "reason": "CASCADE_CHAIN_CONTINUATION_ACTIVE",
        }


# ---------------------------------------------------------------------------
# Coupling #11: weekend_fade_cascade_veto
# ---------------------------------------------------------------------------


def weekend_fade_cascade_veto(
    fade_side: str,
    liq_map: Mapping[str, Any],
    market: MarketMomentumSnapshot | Mapping[str, Any],
    now_ms: int,
    cfg: O2CascadeConfig | None = None,
    *,
    o4_self_defence_veto: bool = False,
) -> dict[str, Any]:
    """Coupling #11: Veto weekend fade when price is running into a dense liquidation cluster."""
    side = _strict_str(fade_side, "fade_side").upper()
    if side not in _VALID_SIDES:
        raise LiqDeskValidationError("fade_side must be LONG or SHORT")
    now = _strict_int(now_ms, "now_ms")
    c = _validate_o2_cfg(cfg)
    mkt = _coerce_market(market, now, c.max_age_ms)
    _strict_bool(o4_self_defence_veto, "o4_self_defence_veto")
    if liq_map.get("coin") != mkt.coin:
        raise LiqDeskValidationError(
            f"liq_map coin {liq_map.get('coin')!r} does not match market coin {mkt.coin!r}"
        )

    if o4_self_defence_veto:
        return {
            "coupling": "COUPLING_11_O2_WEEKEND_FADE_VETO",
            "coin": mkt.coin,
            "proposed_fade_side": side,
            "veto": True,
            "reason": f"O4_{APEX_SELF_DEFENCE_NO_HOLD}",
            "blocking_cluster": None,
        }

    with localcontext(_CTX):
        momentum_pct = (mkt.mark_px - mkt.prev_mark_px) / mkt.prev_mark_px
        recent_fire_active = (
            mkt.recently_fired_ts_ms is not None
            and (now - mkt.recently_fired_ts_ms) <= c.chain_window_ms
            and mkt.recently_fired_notional_usd >= c.veto_min_cluster_notional_usd
        )

        if side == "LONG":
            # Fading a drop -> dangerous if falling into dense LONG liquidation cluster
            running_into_drop = momentum_pct < _ZERO or (
                recent_fire_active and mkt.recently_fired_cluster_side == "LONG"
            )
            blockers = [
                cl
                for cl in liq_map.get("long_clusters", ())
                if cl["is_dense"]
                and cl["distance_pct"] <= c.veto_distance_pct
                and cl["total_notional_usd"] >= c.veto_min_cluster_notional_usd
            ]
            if running_into_drop and blockers:
                nearest = min(blockers, key=lambda cl: cl["distance_pct"])
                return {
                    "coupling": "COUPLING_11_O2_WEEKEND_FADE_VETO",
                    "coin": mkt.coin,
                    "proposed_fade_side": side,
                    "veto": True,
                    "reason": "C244_RUNNING_INTO_DENSE_LONG_LIQ_CLUSTER",
                    "momentum_pct": momentum_pct,
                    "blocking_cluster": nearest,
                }
        else:
            # Fading a rally -> dangerous if ripping into dense SHORT liquidation cluster
            running_into_rally = momentum_pct > _ZERO or (
                recent_fire_active and mkt.recently_fired_cluster_side == "SHORT"
            )
            blockers = [
                cl
                for cl in liq_map.get("short_clusters", ())
                if cl["is_dense"]
                and cl["distance_pct"] <= c.veto_distance_pct
                and cl["total_notional_usd"] >= c.veto_min_cluster_notional_usd
            ]
            if running_into_rally and blockers:
                nearest = min(blockers, key=lambda cl: cl["distance_pct"])
                return {
                    "coupling": "COUPLING_11_O2_WEEKEND_FADE_VETO",
                    "coin": mkt.coin,
                    "proposed_fade_side": side,
                    "veto": True,
                    "reason": "C244_RUNNING_INTO_DENSE_SHORT_LIQ_CLUSTER",
                    "momentum_pct": momentum_pct,
                    "blocking_cluster": nearest,
                }

        return {
            "coupling": "COUPLING_11_O2_WEEKEND_FADE_VETO",
            "coin": mkt.coin,
            "proposed_fade_side": side,
            "veto": False,
            "reason": "CLEAR",
            "momentum_pct": momentum_pct,
            "blocking_cluster": None,
        }


# ---------------------------------------------------------------------------
# O2 Random-Level Matched-Distance Control Benchmark
# ---------------------------------------------------------------------------


def _simulate_random_level_outcome(
    closes: Sequence[Decimal],
    direction: str,
    target_dist_pct: Decimal,
    stop_dist_pct: Decimal,
    rt_cost_pct: Decimal,
    rng: random.Random,
    horizon_bars: int = 12,
) -> tuple[Decimal, bool]:
    n = len(closes)
    if n < 2:
        raise LiqDeskValidationError("price_series must contain at least 2 prices for random-level control")
    max_start = max(0, n - 2)
    start_idx = rng.randint(0, max_start)
    entry = closes[start_idx]
    end_idx = min(n - 1, start_idx + horizon_bars)
    for idx in range(start_idx + 1, end_idx + 1):
        px = closes[idx]
        raw_ret = (px - entry) / entry if direction == "LONG" else (entry - px) / entry
        if raw_ret >= target_dist_pct:
            return target_dist_pct - rt_cost_pct, True
        if raw_ret <= -stop_dist_pct:
            return -stop_dist_pct - rt_cost_pct, False
    final_px = closes[end_idx]
    raw_final = (final_px - entry) / entry if direction == "LONG" else (entry - final_px) / entry
    return raw_final - rt_cost_pct, raw_final >= target_dist_pct


def evaluate_o2_random_level_control(
    episodes: Sequence[O2ControlEpisode | Mapping[str, Any]],
    *,
    price_series: Sequence[Decimal] | None = None,
    cfg: O2CascadeConfig | None = None,
    seed: int = 0,
) -> dict[str, Any]:
    """Compare O2 cascade-cluster outcomes against matched-distance random levels."""
    if not episodes:
        raise LiqDeskValidationError("episodes must be non-empty")
    c = _validate_o2_cfg(cfg)
    seed_i = _strict_int(seed, "seed", 0)
    rng = random.Random(seed_i)

    validated_series: list[Decimal] | None = None
    if price_series is not None:
        validated_series = [_strict_positive(p, f"price_series[{i}]") for i, p in enumerate(price_series)]
        if len(validated_series) < 2:
            raise LiqDeskValidationError("price_series must contain at least 2 finite positive Decimals")

    with localcontext(_CTX):
        rt_cost = _round_trip_cost_pct(c)
        strat_rets: list[Decimal] = []
        ctrl_rets: list[Decimal] = []
        strat_hits = 0
        ctrl_hits = 0
        diffs: list[Decimal] = []

        for idx, raw in enumerate(episodes):
            if isinstance(raw, Mapping):
                try:
                    ep = O2ControlEpisode(**raw)
                except TypeError as exc:
                    raise LiqDeskValidationError(f"invalid episode[{idx}]: {exc}") from exc
            elif isinstance(raw, O2ControlEpisode):
                ep = raw
            else:
                raise LiqDeskValidationError(f"episode[{idx}] must be O2ControlEpisode or mapping")

            direction = _strict_str(ep.direction, f"episode[{idx}].direction").upper()
            if direction not in _VALID_SIDES:
                raise LiqDeskValidationError(f"episode[{idx}].direction must be LONG or SHORT")
            _strict_str(ep.episode_id, f"episode[{idx}].episode_id")
            _strict_str(ep.coin, f"episode[{idx}].coin")
            _strict_positive(ep.entry_px, f"episode[{idx}].entry_px")
            dist = _strict_positive(ep.target_distance_pct, f"episode[{idx}].target_distance_pct")
            s_ret = _strict_decimal(ep.realized_return_pct, f"episode[{idx}].realized_return_pct")
            s_hit = _strict_bool(ep.hit_target, f"episode[{idx}].hit_target")

            if ep.control_return_pct is not None:
                c_ret = _strict_decimal(ep.control_return_pct, f"episode[{idx}].control_return_pct")
                c_hit = (
                    _strict_bool(ep.control_hit_target, f"episode[{idx}].control_hit_target")
                    if ep.control_hit_target is not None
                    else (c_ret >= dist - rt_cost)
                )
            else:
                if validated_series is None:
                    raise LiqDeskValidationError(
                        "price_series is required when episode.control_return_pct is omitted"
                    )
                c_ret, c_hit = _simulate_random_level_outcome(
                    validated_series,
                    direction,
                    dist,
                    dist * c.stop_distance_mult,
                    rt_cost,
                    rng,
                )

            strat_rets.append(s_ret)
            ctrl_rets.append(c_ret)
            diffs.append(s_ret - c_ret)
            strat_hits += int(s_hit)
            ctrl_hits += int(c_hit)

        n = _D(len(strat_rets))
        strat_mean = sum(strat_rets, _ZERO) / n
        ctrl_mean = sum(ctrl_rets, _ZERO) / n
        excess_mean = strat_mean - ctrl_mean
        strat_hit_rate = _D(strat_hits) / n
        ctrl_hit_rate = _D(ctrl_hits) / n

        if len(diffs) >= 2:
            var_sum = sum(((d - excess_mean) * (d - excess_mean) for d in diffs), _ZERO)
            sample_var = var_sum / _D(len(diffs) - 1)
            if sample_var > _ZERO:
                se = (sample_var / n).sqrt()
                t_stat = excess_mean / se
            else:
                t_stat = _ZERO if excess_mean == _ZERO else (_D("999") if excess_mean > _ZERO else _D("-999"))
        else:
            t_stat = _ZERO

        return {
            "benchmark": "O2_MATCHED_DISTANCE_RANDOM_LEVEL_CONTROL",
            "seed": seed_i,
            "episode_count": len(strat_rets),
            "strategy_mean_net_return_pct": strat_mean,
            "control_mean_net_return_pct": ctrl_mean,
            "excess_return_pct": excess_mean,
            "strategy_hit_rate": strat_hit_rate,
            "control_hit_rate": ctrl_hit_rate,
            "t_stat": t_stat,
            "beats_random_control": bool(excess_mean > _ZERO and strat_hit_rate > ctrl_hit_rate),
        }


# ---------------------------------------------------------------------------
# O4: Mango / JELLY Manipulation Radar & Immediate APEX Self-Defence
# ---------------------------------------------------------------------------


def evaluate_o4_manipulation_radar(
    state: OracleSourceMarketState | Mapping[str, Any],
    now_ms: int,
    cfg: O4RadarConfig | None = None,
) -> dict[str, Any]:
    """Detect Mango/JELLY oracle attacks, emit APEX_SELF_DEFENCE_NO_HOLD & clean counter-signals."""
    now = _strict_int(now_ms, "now_ms")
    c = _validate_o4_cfg(cfg)
    st = _coerce_oracle_state(state, now, c.max_age_ms)

    with localcontext(_CTX):
        # Detector (i): Thin-token spot pump feeding an oracle
        leveraged_base = max(st.perp_oi_usd, st.borrowed_against_collateral_usd)
        oracle_leverage_ratio = (
            (max(_ZERO, st.spot_pump_pct) * leveraged_base) / st.spot_depth_2pct_usd
            if leveraged_base > _ZERO
            else _ZERO
        )
        thin_spot_triggered = bool(
            st.spot_pump_pct >= c.pump_pct_alert
            and (
                st.spot_depth_2pct_usd <= c.thin_depth_max_usd
                or oracle_leverage_ratio >= c.pump_to_depth_ratio_alert
            )
        )

        # Detector (ii): Single-account OI concentration in a low-cap HL perp (JELLY signature)
        top_account_oi_share = st.top_account_oi_usd / st.perp_oi_usd if st.perp_oi_usd > _ZERO else _ZERO
        single_account_triggered = bool(
            st.perp_oi_usd > _ZERO
            and st.perp_market_cap_usd <= c.low_cap_max_mcap_usd
            and top_account_oi_share >= c.single_account_oi_share_alert
            and (
                st.top_account_oi_usd >= c.single_account_min_notional_usd
                or st.hlp_or_vault_exposure_usd > _ZERO
            )
        )

        # Detector (iii): Lending collateral concentration (Mango signature)
        collateral_triggered = bool(
            st.lending_pool_tvl_usd > _ZERO
            and st.collateral_concentration_pct >= c.collateral_concentration_alert
            and (st.borrowed_against_collateral_usd > _ZERO or st.spot_pump_pct >= c.pump_pct_alert)
        )

        attack_types: list[str] = []
        if thin_spot_triggered:
            attack_types.append("THIN_SPOT_ORACLE_PUMP")
        if single_account_triggered:
            attack_types.append("SINGLE_ACCOUNT_LOW_CAP_OI_CONCENTRATION")
        if collateral_triggered:
            attack_types.append("LENDING_COLLATERAL_CONCENTRATION")

        attack_detected = len(attack_types) > 0
        bad_debt_to_tvl_pct = (
            st.bad_debt_usd / st.lending_pool_tvl_usd if st.lending_pool_tvl_usd > _ZERO else _ZERO
        )
        bad_debt_confirmed = bool(
            st.bad_debt_usd >= c.bad_debt_short_min_usd
            and (st.lending_pool_tvl_usd == _ZERO or bad_debt_to_tvl_pct >= c.bad_debt_tvl_share_min)
        )

        if len(attack_types) >= 2 or st.hlp_or_vault_exposure_usd > _ZERO or bad_debt_confirmed:
            severity = "CRITICAL"
        elif attack_detected:
            severity = "ELEVATED"
        else:
            severity = "NONE"

        # Immediate APEX self-defence: ZERO size in any attacked market (JELLY protection!)
        self_defence_triggered = bool(attack_detected or bad_debt_confirmed)
        self_defence = {
            "verdict": APEX_SELF_DEFENCE_NO_HOLD if self_defence_triggered else "CLEAR",
            "apex_self_defence_no_hold": self_defence_triggered,
            "max_allowed_position_usd": _ZERO if self_defence_triggered else None,
            "force_flatten_existing": self_defence_triggered,
            "block_new_entries": self_defence_triggered,
            "hl_settlement_risk_veto": bool(self_defence_triggered and st.perp_venue == "hyperliquid"),
            "reason": (
                f"IMMEDIATE_ZERO_SIZE_VETO:{','.join(attack_types) or 'BAD_DEBT_PRINTED'}"
                if self_defence_triggered
                else "NO_MANIPULATION_DETECTED"
            ),
        }

        # Clean counter-trade 1: Fade ONLY after attacker's position is publicly visible,
        # and NEVER by holding size inside the attacked HL perp itself.
        fade_active = bool(
            attack_detected
            and st.attacker_position_visible
            and st.spot_pump_pct >= c.pump_pct_alert
        )
        fade_signal = {
            "active": fade_active,
            "direction": "SHORT" if fade_active else "FLAT",
            "target_token": st.token,
            "execution_venue_constraint": "NON_ATTACKED_CLEAN_VENUE_ONLY",
            "attacker_position_visible": st.attacker_position_visible,
            "reason": (
                "FADE_ORACLE_PUMP_POST_VISIBILITY_CLEAN_VENUE_ONLY"
                if fade_active
                else (
                    "WAIT_FOR_ATTACKER_POSITION_VISIBILITY"
                    if attack_detected
                    else "NO_ATTACK_TO_FADE"
                )
            ),
        }

        # Clean counter-trade 2: Short victim protocol governance token when bad debt prints
        gov_short_active = bool(bad_debt_confirmed and st.victim_governance_token is not None)
        bad_debt_short = {
            "active": gov_short_active,
            "direction": "SHORT" if gov_short_active else "FLAT",
            "target_token": st.victim_governance_token,
            "lending_protocol": st.lending_protocol,
            "bad_debt_usd": st.bad_debt_usd,
            "bad_debt_to_tvl_pct": bad_debt_to_tvl_pct,
            "reason": (
                "BAD_DEBT_PRINTED_SHORT_VICTIM_GOVERNANCE"
                if gov_short_active
                else (
                    "BAD_DEBT_NO_GOVERNANCE_TOKEN_SPECIFIED"
                    if bad_debt_confirmed
                    else "NO_MATERIAL_BAD_DEBT"
                )
            ),
        }

        return {
            "module": "O4_MANIPULATION_RADAR",
            "hard_line_1_compliant": True,
            "prohibits_price_pushing": PROHIBITS_PRICE_PUSHING,
            "token": st.token,
            "spot_venue": st.spot_venue,
            "perp_venue": st.perp_venue,
            "now_ms": now,
            "attack_detected": attack_detected,
            "attack_types": attack_types,
            "severity": severity,
            "detectors": {
                "thin_spot_oracle_pump": {
                    "triggered": thin_spot_triggered,
                    "spot_pump_pct": st.spot_pump_pct,
                    "pump_window_minutes": st.pump_window_minutes,
                    "spot_depth_2pct_usd": st.spot_depth_2pct_usd,
                    "oracle_leverage_ratio": oracle_leverage_ratio,
                },
                "single_account_hl_oi_concentration": {
                    "triggered": single_account_triggered,
                    "top_account_id": st.top_account_id,
                    "top_account_side": st.top_account_side,
                    "top_account_oi_usd": st.top_account_oi_usd,
                    "perp_oi_usd": st.perp_oi_usd,
                    "top_account_oi_share": top_account_oi_share,
                    "perp_market_cap_usd": st.perp_market_cap_usd,
                    "hlp_or_vault_exposure_usd": st.hlp_or_vault_exposure_usd,
                },
                "lending_collateral_concentration": {
                    "triggered": collateral_triggered,
                    "lending_protocol": st.lending_protocol,
                    "lending_pool_tvl_usd": st.lending_pool_tvl_usd,
                    "collateral_concentration_pct": st.collateral_concentration_pct,
                    "borrowed_against_collateral_usd": st.borrowed_against_collateral_usd,
                },
            },
            "self_defence": self_defence,
            "fade_after_attacker_visible": fade_signal,
            "bad_debt_governance_short": bad_debt_short,
        }


# ---------------------------------------------------------------------------
# Unified O2 + O4 Snapshot Evaluator & Verification
# ---------------------------------------------------------------------------


def evaluate_liq_desk_snapshot(
    positions: Sequence[PublicLeveragedPosition | Mapping[str, Any]],
    market: MarketMomentumSnapshot | Mapping[str, Any],
    now_ms: int,
    *,
    oracle_states: Sequence[OracleSourceMarketState | Mapping[str, Any]] = (),
    fade_side: str | None = None,
    o2_cfg: O2CascadeConfig | None = None,
    o4_cfg: O4RadarConfig | None = None,
) -> dict[str, Any]:
    """Evaluate unified O2 liquidation map + O4 manipulation radar with snapshot_sha256."""
    now = _strict_int(now_ms, "now_ms")
    c2 = _validate_o2_cfg(o2_cfg)
    c4 = _validate_o4_cfg(o4_cfg)
    mkt = _coerce_market(market, now, c2.max_age_ms)

    o4_reports = [evaluate_o4_manipulation_radar(st, now, c4) for st in oracle_states]
    vetoed_tokens = sorted(
        {
            rep["token"]
            for rep in o4_reports
            if rep["self_defence"]["apex_self_defence_no_hold"]
        }
    )
    coin_self_defence_active = mkt.coin in vetoed_tokens

    liq_map = build_hl_liquidation_map(positions, mkt, now, c2)
    magnet = evaluate_front_run_magnet(
        liq_map, mkt, now, c2, o4_self_defence_veto=coin_self_defence_active
    )
    chain = evaluate_ride_chain(
        liq_map, mkt, now, c2, o4_self_defence_veto=coin_self_defence_active
    )
    fade_veto = (
        weekend_fade_cascade_veto(
            fade_side, liq_map, mkt, now, c2, o4_self_defence_veto=coin_self_defence_active
        )
        if fade_side is not None
        else None
    )

    report: dict[str, Any] = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "prohibits_price_pushing": PROHIBITS_PRICE_PUSHING,
        "now_ms": now,
        "coin": mkt.coin,
        "o2_liquidation_map": liq_map,
        "o2_front_run_magnet": magnet,
        "o2_ride_chain": chain,
        "coupling_11_weekend_fade_veto": fade_veto,
        "o4_manipulation_radar": o4_reports,
        "o4_vetoed_tokens": vetoed_tokens,
    }
    report["snapshot_sha256"] = _sha256_canonical(report)
    return report


def verify_liq_desk_snapshot(report: Mapping[str, Any]) -> bool:
    """Verify snapshot_sha256 (and content_sha256 when present) in constant time."""
    expected = report.get("snapshot_sha256")
    if not isinstance(expected, str) or len(expected) != 64:
        return False
    content = report.get("content_sha256")
    if content is not None and (not isinstance(content, str) or len(content) != 64):
        return False
    try:
        actual = _sha256_canonical(report)
    except LiqDeskValidationError:
        return False
    if not hmac.compare_digest(expected, actual):
        return False
    if content is not None and not hmac.compare_digest(content, actual):
        return False
    return True


# ---------------------------------------------------------------------------
# Wave 33-G desk fusion: Gamma-Poisson BOCPD liquidation intensity x Jito BAM
# 20 ms adaptive tip EV hurdle x Coupling #11 weekend-fade veto export
# ---------------------------------------------------------------------------

WAVE33_FUSION_SCHEMA = "apex.liq_desk.wave33g_fusion.v1"
W33_DRIFT_PROGRAM_ID = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
_W33_DRIFT_TOKENS = frozenset({"drift", "driftv2", "driftprotocol"})
_W33_RISK_REDUCTION_ACTIONS = frozenset({
    "HALT", "FLATTEN", "REDUCE", "REDUCE_ONLY", "CLOSE", "EMERGENCY_CLOSE", "DELEVER", "CUT",
})
W33_INTENSITY_Z_WATCH = _D("2")
W33_INTENSITY_Z_TRIGGER = _D("3")
W33_INTENSITY_ACCEL_TRIGGER = _D("2")
W33_DEFAULT_INTENSITY_MAX_AGE_MS = 60_000
W33_MAX_BUCKET_COUNT = 1_000_000_000
JITO_BAM_AUCTION_WINDOW_MS = 20                # BAM runs a sealed auction every 20 ms inside a 200 ms slot
JITO_BAM_TIP_STEP_PCT = 25                     # adaptive tip: +25% of the base tip per competing bundle
JITO_BAM_MAX_TIP_SHARE_PCT = 50                # never tip away more than half of the gross edge
W33_KAMINO_PROVIDERS = frozenset({"kamino", "klend", "kamino_lend"})
W33_KAMINO_ASSUMED_FLASH_FEE_BP = _D("1.0")    # an undecoded Kamino reserve is charged 1 bp, never 0
_W33_I128_MIN, _W33_I128_MAX = -(1 << 127), (1 << 127) - 1


def w33_is_drift_reference(value: Any) -> bool:
    """True when an identifier names Drift / Drift V2 or carries the Drift program id."""
    if not isinstance(value, str):
        return False
    norm = value.strip().lower()
    if not norm:
        return False
    if W33_DRIFT_PROGRAM_ID.lower() in norm:
        return True
    tokens: list[str] = []
    buf: list[str] = []
    for ch in norm:
        if ch.isalnum():
            buf.append(ch)
        elif buf:
            tokens.append("".join(buf))
            buf.clear()
    if buf:
        tokens.append("".join(buf))
    return any(tok in _W33_DRIFT_TOKENS for tok in tokens)


def _w33_assert_not_drift(*values: Any) -> None:
    for val in values:
        if w33_is_drift_reference(val):
            raise LiqDeskValidationError(f"DRIFT_PROTOCOL_HARD_BLOCKED: refused Drift reference {val!r}")


def _w33_risk_reduction(action: Any, reduce_only: Any) -> str | None:
    if type(reduce_only) is not bool:
        raise LiqDeskValidationError("reduce_only must be a strict bool")
    if action is not None and not isinstance(action, str):
        raise LiqDeskValidationError("action must be a str or None")
    act = (action or "").strip().upper()
    if act in _W33_RISK_REDUCTION_ACTIONS:
        return act
    return "REDUCE_ONLY" if reduce_only else None


def w33_gamma_poisson_liq_intensity(
    counts: Sequence[int],
    *,
    recent_window: int = 3,
    prior_shape: Decimal | int | str = 1,
    prior_rate: Decimal | int | str = 1,
) -> dict[str, Any]:
    """Conjugate Gamma-Poisson read of liquidation-count acceleration (oldest bucket first).

    Baseline buckets ``counts[:-w]`` update a Gamma(a0, b0) prior to Gamma(a, b) with
    ``a = a0 + sum(k)`` and ``b = b0 + n``. The sum of the last ``w`` buckets is scored
    against its exact Negative-Binomial predictive moments
    ``mean = w*a/b`` and ``var = w*a/b + w^2*a/b^2``; acceleration is the recent per-bucket
    rate over the posterior mean rate ``a/b``.
    """
    if isinstance(counts, (str, bytes)) or not isinstance(counts, Sequence):
        raise LiqDeskValidationError("counts must be a sequence of exact ints")
    w = _strict_int(recent_window, "recent_window", min_val=1, max_val=10_000)
    ks = [_strict_int(k, f"counts[{i}]", min_val=0, max_val=W33_MAX_BUCKET_COUNT) for i, k in enumerate(counts)]
    if len(ks) < w + 2:
        raise LiqDeskValidationError(f"need at least {w + 2} buckets (recent_window + 2 baseline), got {len(ks)}")
    a0 = _strict_positive(prior_shape, "prior_shape")
    b0 = _strict_positive(prior_rate, "prior_rate")
    baseline, recent = ks[:-w], ks[-w:]
    with localcontext(_CTX):
        a_post = a0 + _D(sum(baseline))
        b_post = b0 + _D(len(baseline))
        base_rate = a_post / b_post
        recent_sum = _D(sum(recent))
        wd = _D(w)
        recent_rate = recent_sum / wd
        pred_mean = wd * a_post / b_post
        pred_var = pred_mean + wd * wd * a_post / (b_post * b_post)
        z = (recent_sum - pred_mean) / pred_var.sqrt()
        accel = (recent_sum * b_post) / (wd * a_post)
    if z >= W33_INTENSITY_Z_TRIGGER and accel >= W33_INTENSITY_ACCEL_TRIGGER:
        state = "CHANGEPOINT_TRIGGER"
    elif z >= W33_INTENSITY_Z_WATCH:
        state = "TRANSITION_WATCH"
    else:
        state = "STABLE"
    return {
        "stream": "liq_intensity_o2",
        "model": "GAMMA_POISSON_NEGBIN_PREDICTIVE",
        "posterior_shape": a_post,
        "posterior_rate": b_post,
        "baseline_rate_per_bucket": base_rate,
        "recent_rate_per_bucket": recent_rate,
        "predictive_mean_recent_sum": pred_mean,
        "predictive_var_recent_sum": pred_var,
        "z_score": z,
        "acceleration_ratio": accel,
        "regime_state": state,
        "cascade_accelerating": state == "CHANGEPOINT_TRIGGER",
    }


def _w33_lamports(value: Any, field: str, *, min_val: int = 0) -> int:
    return _strict_int(value, field, min_val=min_val, max_val=_W33_I128_MAX)


def w33_jito_bam_tip_ev(
    *,
    gross_edge_lamports: int,
    base_tip_lamports: int,
    priority_fee_lamports: int,
    base_fee_lamports: int,
    min_net_lamports: int,
    competing_bundles: int,
    submit_latency_ms: int,
    leader_is_jito: bool,
    flash_provider: str | None = None,
    flash_principal_lamports: int = 0,
    flash_fee_bps: Decimal | int | str | None = None,
    kamino_reserve_decoded: bool = False,
) -> dict[str, Any]:
    """Jito BAM 20 ms adaptive-tip EV hurdle for a flash-financed liquidation/backrun bundle.

    tip = ceil(base_tip * (100 + 25 * competitors) / 100), refused above 50% of the gross
    edge; flash fee = ceil(principal * fee_bps / 10^4) with Kamino ``0 bp`` refused unless
    the on-chain reserve was decoded (an omitted Kamino fee is charged 1 bp); net = gross -
    tip - priority - base - flash fee must clear ``min_net`` strictly, inside the 20 ms
    auction window, to a Jito leader. Exact integer lamports throughout.
    """
    gross = _strict_int(gross_edge_lamports, "gross_edge_lamports", min_val=_W33_I128_MIN, max_val=_W33_I128_MAX)
    base_tip = _w33_lamports(base_tip_lamports, "base_tip_lamports")
    prio = _w33_lamports(priority_fee_lamports, "priority_fee_lamports")
    base_fee = _w33_lamports(base_fee_lamports, "base_fee_lamports")
    floor = _w33_lamports(min_net_lamports, "min_net_lamports")
    competitors = _strict_int(competing_bundles, "competing_bundles", min_val=0, max_val=10_000)
    latency = _strict_int(submit_latency_ms, "submit_latency_ms", min_val=0, max_val=3_600_000)
    jito_leader = _strict_bool(leader_is_jito, "leader_is_jito")
    decoded = _strict_bool(kamino_reserve_decoded, "kamino_reserve_decoded")
    principal = _w33_lamports(flash_principal_lamports, "flash_principal_lamports")

    provider = None if flash_provider is None else _strict_str(flash_provider, "flash_provider").lower()
    _w33_assert_not_drift(provider)
    if provider in (None, "none"):
        if principal:
            raise LiqDeskValidationError("flash_principal_lamports requires a flash_provider")
        fee_bp = _ZERO
    elif provider in W33_KAMINO_PROVIDERS:
        if flash_fee_bps is None:
            fee_bp = W33_KAMINO_ASSUMED_FLASH_FEE_BP
        else:
            fee_bp = _strict_nonneg(flash_fee_bps, "flash_fee_bps")
            if fee_bp == _ZERO and not decoded:
                raise LiqDeskValidationError(
                    "KAMINO_ZERO_FLASH_FEE_UNVERIFIED: explicit 0 bp Kamino flash fee refused without a decoded reserve"
                )
    else:
        if flash_fee_bps is None:
            raise LiqDeskValidationError(f"flash_fee_bps is required for flash provider {provider!r}")
        fee_bp = _strict_nonneg(flash_fee_bps, "flash_fee_bps")

    with localcontext(_CTX):
        tip = int((_D(base_tip) * _D(100 + JITO_BAM_TIP_STEP_PCT * competitors) / _D(100)).to_integral_value(ROUND_CEILING))
        flash_fee = int((_D(principal) * fee_bp / _BPS).to_integral_value(ROUND_CEILING))
    tip_cap = (gross * JITO_BAM_MAX_TIP_SHARE_PCT) // 100 if gross > 0 else 0
    net = gross - tip - prio - base_fee - flash_fee
    reasons: list[str] = []
    if not jito_leader:
        reasons.append("NON_JITO_LEADER_REFUSED")
    if latency > JITO_BAM_AUCTION_WINDOW_MS:
        reasons.append("MISSED_BAM_20MS_AUCTION_WINDOW")
    if tip > tip_cap:
        reasons.append("ADAPTIVE_TIP_EXCEEDS_EDGE_SHARE")
    if net <= floor:
        reasons.append("NET_EV_BELOW_HURDLE")
    return {
        "kernel": "JITO_BAM_ADAPTIVE_TIP_EV",
        "auction_window_ms": JITO_BAM_AUCTION_WINDOW_MS,
        "submit_latency_ms": latency,
        "leader_is_jito": jito_leader,
        "competing_bundles": competitors,
        "adaptive_tip_lamports": tip,
        "tip_cap_lamports": tip_cap,
        "flash_provider": provider,
        "flash_fee_bps": fee_bp,
        "flash_fee_lamports": flash_fee,
        "net_lamports": net,
        "min_net_lamports": floor,
        "passed": not reasons,
        "reject_reasons": reasons,
    }


def apply_wave33_desk_fusion(
    *,
    now_ms: int,
    coin: str,
    liq_counts: Sequence[int],
    counts_ts_ms: int,
    venue: str = "hyperliquid",
    recent_window: int = 3,
    intensity_max_age_ms: int = W33_DEFAULT_INTENSITY_MAX_AGE_MS,
    o4_self_defence_veto: bool = False,
    fade_side: str | None = None,
    liq_map: Mapping[str, Any] | None = None,
    market: MarketMomentumSnapshot | Mapping[str, Any] | None = None,
    cfg: O2CascadeConfig | None = None,
    jito_bundle: Mapping[str, Any] | None = None,
    action: str | None = None,
    reduce_only: bool = False,
) -> dict[str, Any]:
    """Wave 33-G Liquidation Desk fusion (O1/O2/O4) with the Coupling #11 veto export.

    * Gamma-Poisson BOCPD liquidation intensity: an accelerating cascade
      (``CHANGEPOINT_TRIGGER``) vetoes every weekend fade (C244: cascades continue) while
      the O2 ride-chain keeps full size.
    * Jito BAM 20 ms adaptive tip EV hurdle for flash-financed liquidation bundles
      (``jito_bundle`` keyword arguments of ``w33_jito_bam_tip_ev``).
    * O4 ``APEX_SELF_DEFENCE_NO_HOLD`` zeroes every new-risk multiplier.
    * Drift is hard-blocked on coin, venue and flash provider.
    Risk reductions (``reduce_only`` / ``HALT`` / ``FLATTEN`` ...) return first, unblocked.
    """
    reduction = _w33_risk_reduction(action, reduce_only)
    base = {
        "schema": WAVE33_FUSION_SCHEMA,
        "wave": "33-G",
        "desk": "liq_desk",
        "wave33_desk_fused": WAVE33_DESK_FUSED,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "prohibits_price_pushing": PROHIBITS_PRICE_PUSHING,
    }
    if reduction is not None:
        out = {**base, "action": reduction, "risk_reduction_immune": True, "blocked": False,
               "size_multiplier": _ONE, "reason": "RISK_REDUCTION_NEVER_BLOCKED"}
        out["fusion_sha256"] = _sha256_canonical(out)
        return out

    now = _strict_int(now_ms, "now_ms", min_val=1)
    _w33_assert_not_drift(coin, venue)
    sym = _strict_str(coin, "coin")
    ven = _strict_str(venue, "venue").lower()
    o4_veto = _strict_bool(o4_self_defence_veto, "o4_self_defence_veto")
    max_age = _strict_int(intensity_max_age_ms, "intensity_max_age_ms")
    counts_ts = _validate_fresh_ts(counts_ts_ms, now, max_age, "counts_ts_ms")
    intensity = w33_gamma_poisson_liq_intensity(liq_counts, recent_window=recent_window)

    if (liq_map is None) != (market is None):
        raise LiqDeskValidationError("liq_map and market must be supplied together for the dense-cluster veto")

    reasons: list[str] = []
    if o4_veto:
        reasons.append(f"O4_{APEX_SELF_DEFENCE_NO_HOLD}")
    if intensity["cascade_accelerating"]:
        reasons.append("GAMMA_POISSON_LIQ_INTENSITY_ACCELERATING")
    side = None
    if fade_side is not None:
        side = _strict_str(fade_side, "fade_side").upper()
        if side not in _VALID_SIDES:
            raise LiqDeskValidationError("fade_side must be LONG or SHORT")
        if liq_map is not None and market is not None:
            base_veto = weekend_fade_cascade_veto(side, liq_map, market, now, cfg, o4_self_defence_veto=o4_veto)
            if base_veto["veto"] and base_veto["reason"] not in reasons:
                reasons.append(base_veto["reason"])
    fade_export = {
        "coupling": "COUPLING_11_O2_WEEKEND_FADE_VETO",
        "consumer_sleeve": "weekend_fade",
        "coin": sym,
        "fade_side": side,
        "veto": bool(reasons),
        "reasons": reasons,
    }

    jito = None
    if jito_bundle is not None:
        if not isinstance(jito_bundle, Mapping):
            raise LiqDeskValidationError("jito_bundle must be a mapping of w33_jito_bam_tip_ev arguments")
        try:
            jito = w33_jito_bam_tip_ev(**jito_bundle)
        except TypeError as exc:
            raise LiqDeskValidationError(f"invalid jito_bundle: {exc}") from exc

    sleeves = {
        "o2_ride_chain": _ZERO if o4_veto else _ONE,
        "weekend_fade": _ZERO if fade_export["veto"] else _ONE,
        "o1_flash_liquidation": None if jito is None else (_ONE if jito["passed"] and not o4_veto else _ZERO),
    }
    if o4_veto:
        decision = "O4_SELF_DEFENCE_NO_HOLD"
    elif intensity["cascade_accelerating"]:
        decision = "RIDE_ACCELERATING_CASCADE_VETO_FADE"
    else:
        decision = "MONITOR_CASCADE_INTENSITY"
    out = {
        **base,
        "action": decision,
        "risk_reduction_immune": False,
        "blocked": o4_veto,
        "now_ms": now,
        "coin": sym,
        "venue": ven,
        "counts_ts_ms": counts_ts,
        "drift_hard_blocked": True,
        "liq_intensity_bocpd": intensity,
        "jito_bam_tip_ev": jito,
        "coupling_11_weekend_fade_veto_export": fade_export,
        "o4_self_defence_veto": o4_veto,
        "sleeve_multipliers": sleeves,
        "size_multiplier": _ZERO if o4_veto else _ONE,
    }
    out["fusion_sha256"] = _sha256_canonical(out)
    return out


# ---------------------------------------------------------------------------
# Causal Replay Series & prefix_sha256 Invariance Proof
# ---------------------------------------------------------------------------


def causal_liq_desk_series(
    frames: Sequence[Mapping[str, Any]],
    *,
    o2_cfg: O2CascadeConfig | None = None,
    o4_cfg: O4RadarConfig | None = None,
) -> list[str]:
    """Run causal step-by-step evaluation returning deterministic snapshot_sha256 per frame."""
    if not frames:
        raise LiqDeskValidationError("frames must be non-empty")
    out: list[str] = []
    prev_now: int | None = None
    for idx, frame in enumerate(frames):
        now = _strict_int(frame["now_ms"], f"frames[{idx}].now_ms")
        if prev_now is not None and now < prev_now:
            raise LiqDeskValidationError(f"frames must be non-decreasing in now_ms at index {idx}")
        prev_now = now
        snap = evaluate_liq_desk_snapshot(
            frame["positions"],
            frame["market"],
            now,
            oracle_states=frame.get("oracle_states", ()),
            fade_side=frame.get("fade_side"),
            o2_cfg=o2_cfg,
            o4_cfg=o4_cfg,
        )
        out.append(snap["snapshot_sha256"])
    return out


def build_offline_sample_timeline(base_now_ms: int = SAMPLE_NOW_MS) -> list[dict[str, Any]]:
    """Deterministic 6-frame offline timeline for O2/O4 causal prefix_sha256 proofs."""
    frames: list[dict[str, Any]] = []
    prices = [
        (_D("100.00"), _D("100.80")),
        (_D("99.40"), _D("100.00")),
        (_D("98.10"), _D("99.40")),
        (_D("97.20"), _D("98.10")),
        (_D("96.40"), _D("97.20")),
        (_D("96.90"), _D("96.40")),
    ]
    for i, (mark_px, prev_px) in enumerate(prices):
        now = base_now_ms + i * 10_000
        positions = [
            PublicLeveragedPosition(
                position_id=f"p_long_1_{i}",
                wallet="wallet_alpha",
                coin="SOL",
                side="LONG",
                notional_usd=_D("450000"),
                entry_px=_D("105.00"),
                liq_px=mark_px * _D("0.985"),
                leverage=_D("20"),
                ts_ms=now - 1_000,
            ),
            PublicLeveragedPosition(
                position_id=f"p_long_2_{i}",
                wallet="wallet_beta",
                coin="SOL",
                side="LONG",
                notional_usd=_D("620000"),
                entry_px=_D("103.00"),
                liq_px=mark_px * _D("0.965"),
                leverage=_D("15"),
                ts_ms=now - 1_500,
            ),
            PublicLeveragedPosition(
                position_id=f"p_short_1_{i}",
                wallet="wallet_gamma",
                coin="SOL",
                side="SHORT",
                notional_usd=_D("380000"),
                entry_px=_D("94.00"),
                liq_px=mark_px * _D("1.020"),
                leverage=_D("20"),
                ts_ms=now - 1_000,
            ),
        ]
        fired_px = _D("98.50") if i in (2, 3) else None
        fired_side = "LONG" if i in (2, 3) else None
        fired_ntl = _D("400000") if i in (2, 3) else _ZERO
        fired_ts = (now - 15_000) if i in (2, 3) else None
        market = MarketMomentumSnapshot(
            coin="SOL",
            mark_px=mark_px,
            prev_mark_px=prev_px,
            oi_usd=_D("20000000"),
            volume_1h_usd=_D("15000000"),
            bid_depth_1pct_usd=_D("200000"),
            ask_depth_1pct_usd=_D("210000"),
            ts_ms=now - 500,
            recently_fired_cluster_px=fired_px,
            recently_fired_cluster_side=fired_side,
            recently_fired_notional_usd=fired_ntl,
            recently_fired_ts_ms=fired_ts,
        )
        oracle_states = [
            OracleSourceMarketState(
                token="JELLY" if i == 4 else "SOL",
                spot_venue="raydium",
                spot_pump_pct=_D("2.40") if i == 4 else _D("0.02"),
                pump_window_minutes=_D("15"),
                spot_depth_2pct_usd=_D("90000") if i == 4 else _D("4000000"),
                perp_oi_usd=_D("4000000") if i == 4 else _D("20000000"),
                perp_market_cap_usd=_D("35000000") if i == 4 else _D("80000000000"),
                top_account_oi_usd=_D("2200000") if i == 4 else _D("800000"),
                top_account_id="acct_01",
                top_account_side="SELF_MATCHED" if i == 4 else "LONG",
                perp_venue="hyperliquid",
                ts_ms=now - 500,
                attacker_position_visible=(i == 4),
                hlp_or_vault_exposure_usd=_D("1500000") if i == 4 else _ZERO,
            )
        ]
        frames.append(
            {
                "now_ms": now,
                "positions": positions,
                "market": market,
                "oracle_states": oracle_states,
                "fade_side": "LONG",
            }
        )
    return frames


def _prefix_sha256(encoded_items: Sequence[str]) -> str:
    h = hashlib.sha256()
    for item in encoded_items:
        b = item.encode("utf-8")
        h.update(len(b).to_bytes(4, "big"))
        h.update(b)
    return h.hexdigest()


def _mutate_frame(frame: Mapping[str, Any], rng: random.Random, *, negate: bool) -> dict[str, Any]:
    mkt: MarketMomentumSnapshot = frame["market"]
    factor = _D("0.91") if negate else _D(f"1.{rng.randint(1, 9):02d}")
    new_mark = mkt.mark_px * factor
    new_prev = mkt.prev_mark_px * (_D("1.08") if negate else factor)
    new_positions = [
        PublicLeveragedPosition(
            position_id=p.position_id,
            wallet=p.wallet,
            coin=p.coin,
            side=("SHORT" if p.side == "LONG" else "LONG") if negate else p.side,
            notional_usd=p.notional_usd * (_D("2") if negate else _D("1.3")),
            entry_px=p.entry_px * factor,
            liq_px=(new_mark * _D("1.02") if (negate and p.side == "LONG") else (new_mark * _D("0.98") if negate else p.liq_px * factor)),
            leverage=p.leverage,
            ts_ms=p.ts_ms,
        )
        for p in frame["positions"]
    ]
    new_mkt = MarketMomentumSnapshot(
        coin=mkt.coin,
        mark_px=new_mark,
        prev_mark_px=new_prev,
        oi_usd=mkt.oi_usd * _D("1.5"),
        volume_1h_usd=mkt.volume_1h_usd,
        bid_depth_1pct_usd=mkt.bid_depth_1pct_usd,
        ask_depth_1pct_usd=mkt.ask_depth_1pct_usd,
        ts_ms=mkt.ts_ms,
        recently_fired_cluster_px=mkt.recently_fired_cluster_px,
        recently_fired_cluster_side=mkt.recently_fired_cluster_side,
        recently_fired_notional_usd=mkt.recently_fired_notional_usd,
        recently_fired_ts_ms=mkt.recently_fired_ts_ms,
    )
    return {
        "now_ms": frame["now_ms"],
        "positions": new_positions,
        "market": new_mkt,
        "oracle_states": frame.get("oracle_states", ()),
        "fade_side": "SHORT" if (negate and frame.get("fade_side") == "LONG") else frame.get("fade_side"),
    }


def _retime_suffix(suffix: Sequence[Mapping[str, Any]], base_now_ms: int) -> list[dict[str, Any]]:
    """Ensure reordered suffix frames remain strictly time-monotonic after cut."""
    out: list[dict[str, Any]] = []
    for k, fr in enumerate(suffix, start=1):
        new_now = base_now_ms + k * 10_000
        delta = new_now - fr["now_ms"]
        mkt: MarketMomentumSnapshot = fr["market"]
        new_positions = [
            PublicLeveragedPosition(
                position_id=p.position_id,
                wallet=p.wallet,
                coin=p.coin,
                side=p.side,
                notional_usd=p.notional_usd,
                entry_px=p.entry_px,
                liq_px=p.liq_px,
                leverage=p.leverage,
                ts_ms=p.ts_ms + delta,
            )
            for p in fr["positions"]
        ]
        new_mkt = MarketMomentumSnapshot(
            coin=mkt.coin,
            mark_px=mkt.mark_px,
            prev_mark_px=mkt.prev_mark_px,
            oi_usd=mkt.oi_usd,
            volume_1h_usd=mkt.volume_1h_usd,
            bid_depth_1pct_usd=mkt.bid_depth_1pct_usd,
            ask_depth_1pct_usd=mkt.ask_depth_1pct_usd,
            ts_ms=mkt.ts_ms + delta,
            recently_fired_cluster_px=mkt.recently_fired_cluster_px,
            recently_fired_cluster_side=mkt.recently_fired_cluster_side,
            recently_fired_notional_usd=mkt.recently_fired_notional_usd,
            recently_fired_ts_ms=(
                None if mkt.recently_fired_ts_ms is None else mkt.recently_fired_ts_ms + delta
            ),
        )
        new_oracles = [
            OracleSourceMarketState(
                token=o.token,
                spot_venue=o.spot_venue,
                spot_pump_pct=o.spot_pump_pct,
                pump_window_minutes=o.pump_window_minutes,
                spot_depth_2pct_usd=o.spot_depth_2pct_usd,
                perp_oi_usd=o.perp_oi_usd,
                perp_market_cap_usd=o.perp_market_cap_usd,
                top_account_oi_usd=o.top_account_oi_usd,
                top_account_id=o.top_account_id,
                top_account_side=o.top_account_side,
                perp_venue=o.perp_venue,
                ts_ms=o.ts_ms + delta,
                lending_protocol=o.lending_protocol,
                lending_pool_tvl_usd=o.lending_pool_tvl_usd,
                collateral_concentration_pct=o.collateral_concentration_pct,
                borrowed_against_collateral_usd=o.borrowed_against_collateral_usd,
                bad_debt_usd=o.bad_debt_usd,
                victim_governance_token=o.victim_governance_token,
                attacker_position_visible=o.attacker_position_visible,
                hlp_or_vault_exposure_usd=o.hlp_or_vault_exposure_usd,
            )
            for o in fr.get("oracle_states", ())
        ]
        out.append(
            {
                "now_ms": new_now,
                "positions": new_positions,
                "market": new_mkt,
                "oracle_states": new_oracles,
                "fade_side": fr.get("fade_side"),
            }
        )
    return out


def prove_causality(
    timeline_frames: Sequence[Mapping[str, Any]] | None = None,
    *,
    cuts: Sequence[int] | None = None,
    seed: int = 0,
    o2_cfg: O2CascadeConfig | None = None,
    o4_cfg: O4RadarConfig | None = None,
    fn: Callable[[Sequence[Mapping[str, Any]]], Sequence[str]] | None = None,
) -> dict[str, Any]:
    """Prove bit-for-bit prefix_sha256 causal invariance across 5 suffix perturbations."""
    rows = list(build_offline_sample_timeline() if timeline_frames is None else timeline_frames)
    if len(rows) < 2:
        raise LiqDeskValidationError("prove_causality requires at least 2 timeline frames")
    seed_i = _strict_int(seed, "seed", 0)
    boundaries = (
        list(range(1, len(rows)))
        if cuts is None
        else sorted({_strict_int(c, "cut", 1, len(rows) - 1) for c in cuts})
    )
    if not boundaries:
        raise LiqDeskValidationError("at least one valid cut in [1, n-1] is required")

    signal_fn: Callable[[Sequence[Mapping[str, Any]]], Sequence[str]] = (
        fn if fn is not None else (lambda seq: causal_liq_desk_series(seq, o2_cfg=o2_cfg, o4_cfg=o4_cfg))
    )

    baseline = list(signal_fn(rows))
    if len(baseline) != len(rows):
        raise LiqDeskValidationError("signal_fn output length must match input frame count")
    rng = random.Random(seed_i)
    prefix_hashes: dict[int, str] = {}
    perturbation_names = ("truncate", "shuffle", "reverse", "negate", "perturb")

    for cut in boundaries:
        prefix = rows[:cut]
        suffix = rows[cut:]
        cut_now_ms = prefix[-1]["now_ms"]
        shuffled = suffix.copy()
        rng.shuffle(shuffled)
        variants = {
            "truncate": [],
            "shuffle": _retime_suffix(shuffled, cut_now_ms),
            "reverse": _retime_suffix(suffix[::-1], cut_now_ms),
            "negate": _retime_suffix([_mutate_frame(r, rng, negate=True) for r in suffix], cut_now_ms),
            "perturb": _retime_suffix([_mutate_frame(r, rng, negate=False) for r in shuffled], cut_now_ms),
        }
        expected = baseline[:cut]
        prefix_hashes[cut] = _prefix_sha256(expected)
        for pname in perturbation_names:
            observed = list(signal_fn(prefix + variants[pname]))[:cut]
            if observed != expected:
                offending = next(
                    i for i, (a, b) in enumerate(zip(expected, observed)) if a != b
                )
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

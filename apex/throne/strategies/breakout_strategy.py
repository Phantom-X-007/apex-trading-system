"""
Throne OS -- Breakout Strategy (cluster1.breakout).

PRODUCTION DEPTH -- 8 confirmation layers, TTM-style squeeze detection,
range quality scoring, volume compression analysis, breakout candle
quality, false breakout filter, momentum alignment, historical tracking,
auto-pause logic, partial TPs, trailing stop.

Trades range escapes after consolidation. The highest R:R strategy in the
system when a genuine squeeze resolves. Multi-level range detection:
Bollinger-inside-Keltner squeeze + S/R channel mapping + range quality
scoring (touches, symmetry, duration, volume compression).

Confirmation Layers:
  1. Range detection + BB/Keltner squeeze (duration, touches, width)
  2. Volume compression during consolidation (declining volume, dry-up)
  3. Breakout candle quality (bar range, close position, body ratio)
  4. Breakout volume confirmation (spike, OBV thrust, relative volume)
  5. False breakout filter (hold bars, re-entry rejection, prior fails)
  6. Momentum alignment (ADX rising, RSI confirming, MACD expanding)
  7. Higher TF bias (EMA stack, slope, ADX trend strength)
  8. Session timing + regime filter + Bollinger/VWAP context

Entry/Exit:
  - Entry at close of breakout candle (after hold confirmation)
  - SL at midrange or opposite boundary + ATR buffer
  - TP1 at 1x range height (close 50%), TP2 at 2x (close 30%), Trail (20%)
  - Breakeven after TP1

25+ tunable parameters via get_parameter_space().
Historical performance tracking with pair-specific adjustment.
Auto-pause after configurable consecutive losses.
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from typing import Any, Dict, List, Optional, Tuple, TypedDict, Unpack

from apex.throne.base_strategy import BaseStrategy
from apex.throne import indicators as ind
from apex.throne.types import (
    Direction,
    MarketData,
    MarketType,
    ParameterRange,
    Regime,
    Signal,
)

logger = logging.getLogger(__name__)

NaN = float("nan")

WAVE33_INFRA_UPGRADED = True
WAVE34_RESURRECTION_UPGRADED = True

# These helpers are shared by the archived overlays. Keep their dependencies
# limited to the standard library: Throne's backtest registry is live-reachable.
_WAVE34_CONTEXT = Context(prec=60, rounding=ROUND_HALF_EVEN)
_WAVE34_MAX_EPOCH_MS = 253_402_300_799_999
Wave34Number = Decimal | str | int | float


class Wave34MarketInputs(TypedDict, total=False):
    symbol: str
    hip3_growth_mode: bool
    execution_style: str
    hl_cancel_priority_rtt_ms: Wave34Number
    expected_edge_bps: Wave34Number
    vpin: Wave34Number
    round_trip_spread_bps: Wave34Number
    round_trip_slippage_bps: Wave34Number
    funding_drag_bps: Wave34Number


class ThroneOverlayInputs(Wave34MarketInputs, total=False):
    live: bool
    reduce_only: bool
    order_intent: str
    telemetry_ts_ms: int
    now_ms: int
    max_age_ms: int
    price: Wave34Number
    atr: Wave34Number
    side: int
    btc_price: Wave34Number
    btc_ma200: Wave34Number
    r2_box_stress_bp: Wave34Number
    bocpd_changepoint_prob: Wave34Number
    conformal_halfwidth_bps: Wave34Number
    o2_cascade_side: int
    o4_manipulation_veto: bool


def _wave34_decimal(value: Wave34Number | None, name: str, *, minimum: int | None = 0,
                    maximum: int = 10**18, positive: bool = False) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (Decimal, str, int, float)):
        raise ValueError(f"{name} must be a finite decimal")
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ValueError(f"{name} must be a finite decimal") from None
    if not number.is_finite():
        raise ValueError(f"{name} must be a finite decimal")
    if (number.copy_abs() > maximum or (minimum is not None and number < minimum)
            or (positive and number <= 0) or number.as_tuple().exponent < -24):
        raise ValueError(f"{name} is outside the supported range or decimal precision")
    return number


def _wave34_ms(value: int | None, name: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not 0 <= value <= _WAVE34_MAX_EPOCH_MS:
        raise ValueError(f"{name} must be a nonnegative integer number of milliseconds")
    return value


def _wave34_clock(telemetry_ts_ms: int | None, now_ms: int | None, max_age_ms: int) -> list[str]:
    """Freshness of the oldest availability timestamp in the supplied snapshot."""
    observed = _wave34_ms(telemetry_ts_ms, "telemetry_ts_ms")
    now = _wave34_ms(now_ms, "now_ms")
    limit = _wave34_ms(max_age_ms, "max_age_ms")
    if limit is None:
        raise ValueError("max_age_ms is required")
    if observed is None or now is None:
        return ["MISSING_TELEMETRY_TIMESTAMP"]
    if observed > now:
        return ["FUTURE_TELEMETRY"]
    if now - observed > limit:
        return ["STALE_TELEMETRY"]
    return []


def _wave34_intent(live: bool, reduce_only: bool, order_intent: str) -> str:
    if live is not False:
        raise PermissionError("PAPER_SHADOW_ONLY: archived strategy overlays refuse live execution")
    if not isinstance(reduce_only, bool):
        raise ValueError("reduce_only must be bool")
    intent = order_intent.strip().upper() if isinstance(order_intent, str) else None
    if intent in {"REDUCE_ONLY", "HALT", "FLATTEN"}:
        return intent
    if reduce_only:
        return "REDUCE_ONLY"
    if intent not in {"ENTRY", "NORMAL"}:
        raise ValueError(f"unsupported order_intent: {order_intent!r}")
    return intent


def _wave34_result(strategy: str, intent: str, vetoes: list[str] | None = None,
                   size: Decimal = Decimal(1), **details: Any) -> dict[str, Any]:
    reduction = intent in {"REDUCE_ONLY", "HALT", "FLATTEN"}
    reasons = [] if reduction or vetoes is None else vetoes
    return {
        "strategy": strategy,
        "execution_mode": "PAPER_SHADOW_ONLY",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "wave33_infra_upgraded": WAVE33_INFRA_UPGRADED,
        "wave34_resurrection_upgraded": WAVE34_RESURRECTION_UPGRADED,
        "order_intent": intent,
        "allowed": not reasons,
        "risk_reduction_bypass": reduction,
        "effective_size_mult": "1" if reduction else "0" if reasons else str(size),
        "veto_reasons": reasons,
        **details,
    }


def _wave34_direction(side: int | None, name: str, *, allow_flat: bool = False) -> int | None:
    valid = (-1, 0, 1) if allow_flat else (-1, 1)
    if side is not None and (type(side) is not int or side not in valid):
        raise ValueError(f"{name} must be one of {valid}")
    return side


def _wave34_regime(btc_price: Wave34Number | None, btc_ma200: Wave34Number | None,
                   r2_box_stress_bp: Wave34Number | None) -> Decimal | None:
    btc = _wave34_decimal(btc_price, "btc_price", positive=True)
    ma200 = _wave34_decimal(btc_ma200, "btc_ma200", positive=True)
    box = _wave34_decimal(r2_box_stress_bp, "r2_box_stress_bp", minimum=-500, maximum=10_000)
    if btc is None or ma200 is None or box is None:
        return None
    if box >= 130 or (box >= 100 and btc < ma200):
        return Decimal("0.25")
    if box >= 100 or btc < ma200:
        return Decimal("0.5")
    return Decimal(1)


def _wave34_maker_fee(symbol: str | None, hip3_growth_mode: bool) -> Decimal | None:
    if not isinstance(hip3_growth_mode, bool):
        raise ValueError("hip3_growth_mode must be bool")
    if symbol is None:
        return None
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("symbol must be a nonempty string")
    if ":" in symbol:
        return Decimal("0.3") if hip3_growth_mode else Decimal("3")
    if hip3_growth_mode:
        raise ValueError("hip3_growth_mode requires a builder-prefixed symbol")
    return Decimal("1.5")


def _wave34_alo(rtt_ms: Wave34Number | None, max_rtt_ms: int = 40) -> bool:
    rtt = _wave34_decimal(rtt_ms, "hl_cancel_priority_rtt_ms")
    return rtt is not None and rtt <= max_rtt_ms


def _wave34_cost_gate(
    vetoes: list[str], *, vpin_limit: Decimal, max_rtt_ms: int = 40,
    symbol: str | None = None, hip3_growth_mode: bool = False, execution_style: str = "ALO_MAKER",
    hl_cancel_priority_rtt_ms: Wave34Number | None = None, expected_edge_bps: Wave34Number | None = None,
    vpin: Wave34Number | None = None, round_trip_spread_bps: Wave34Number | None = None,
    round_trip_slippage_bps: Wave34Number | None = None, funding_drag_bps: Wave34Number | None = None,
) -> tuple[Decimal | None, dict[str, Any]]:
    """Gross edge must exceed twice modeled round-trip cost, all in bp.

    Model two maker fees, two VPIN-scaled adverse selection charges (4 bp at
    VPIN=1 per leg), spread, slippage and funding drag over the round trip.
    """
    maker = _wave34_maker_fee(symbol, hip3_growth_mode)
    edge = _wave34_decimal(expected_edge_bps, "expected_edge_bps", minimum=-(10**18))
    toxicity = _wave34_decimal(vpin, "vpin", maximum=1)
    spread = _wave34_decimal(round_trip_spread_bps, "round_trip_spread_bps")
    slippage = _wave34_decimal(round_trip_slippage_bps, "round_trip_slippage_bps")
    funding = _wave34_decimal(funding_drag_bps, "funding_drag_bps")
    cancel_priority = _wave34_alo(hl_cancel_priority_rtt_ms, max_rtt_ms)
    if not isinstance(execution_style, str):
        raise ValueError("execution_style must be a string")
    if execution_style.strip().upper() != "ALO_MAKER" or not cancel_priority:
        vetoes.append("CANCEL_PRIORITY_ALO_REQUIRED")
    if toxicity is not None and toxicity >= vpin_limit:
        vetoes.append("VPIN_TOXICITY_PAUSE")

    net = cost = hurdle = None
    if None in (maker, edge, toxicity, spread, slippage, funding):
        vetoes.append("MISSING_EXECUTION_COST_TELEMETRY")
    else:
        with localcontext(_WAVE34_CONTEXT):
            cost = 2 * maker + 8 * toxicity + spread + slippage + funding
            hurdle = 2 * cost
            net = edge - cost
        if edge <= hurdle:
            vetoes.append("EDGE_AT_OR_BELOW_DOUBLE_ROUND_TRIP_COST")
    return net, {
        "cancel_priority_eligible": cancel_priority and execution_style.strip().upper() == "ALO_MAKER",
        "maker_fee_bps": str(maker) if maker is not None else None,
        "round_trip_cost_bps": str(cost) if cost is not None else None,
        "minimum_edge_bps": str(hurdle) if hurdle is not None else None,
        "net_edge_bps": str(net) if net is not None else None,
        "taker_fallback_allowed": False,
    }


def _apply_throne_overlay(
    strategy: str, *, cascade_confirmation: bool, vpin_limit: Decimal, max_rtt_ms: int = 40,
    live: bool = False, reduce_only: bool = False, order_intent: str = "ENTRY",
    telemetry_ts_ms: int | None = None, now_ms: int | None = None, max_age_ms: int = 300_000,
    price: Wave34Number | None = None, atr: Wave34Number | None = None, side: int | None = None,
    btc_price: Wave34Number | None = None, btc_ma200: Wave34Number | None = None,
    r2_box_stress_bp: Wave34Number | None = None,
    bocpd_changepoint_prob: Wave34Number | None = None, conformal_halfwidth_bps: Wave34Number | None = None,
    o2_cascade_side: int | None = None, o4_manipulation_veto: bool | None = None,
    **execution: Unpack[Wave34MarketInputs],
) -> dict[str, Any]:
    """Use only telemetry available as of now_ms.

    ATR and prices are in quote currency. The stop is price minus side times
    4 ATR. Size = regime times (1 - 0.85 × BOCPD changepoint probability)
    times net edge / (net edge + adaptive conformal half-width), floored at
    0.15 before the regime multiplier. O2 sides are signed, zero means clear.
    """
    intent = _wave34_intent(live, reduce_only, order_intent)
    if intent not in {"ENTRY", "NORMAL"}:
        return _wave34_result(strategy, intent, nettable_flow_tag=None)

    vetoes = _wave34_clock(telemetry_ts_ms, now_ms, max_age_ms)
    px = _wave34_decimal(price, "price", positive=True)
    atr_value = _wave34_decimal(atr, "atr", positive=True)
    side = _wave34_direction(side, "side")
    cascade = _wave34_direction(o2_cascade_side, "o2_cascade_side", allow_flat=True)
    regime = _wave34_regime(btc_price, btc_ma200, r2_box_stress_bp)
    probability = _wave34_decimal(bocpd_changepoint_prob, "bocpd_changepoint_prob", maximum=1)
    width = _wave34_decimal(conformal_halfwidth_bps, "conformal_halfwidth_bps")
    net, cost = _wave34_cost_gate(vetoes, vpin_limit=vpin_limit, max_rtt_ms=max_rtt_ms, **execution)
    if o4_manipulation_veto is not None and not isinstance(o4_manipulation_veto, bool):
        raise ValueError("o4_manipulation_veto must be bool")
    if None in (px, atr_value, side, cascade, regime, probability, width, o4_manipulation_veto):
        vetoes.append("MISSING_STRATEGY_TELEMETRY")
    if o4_manipulation_veto:
        vetoes.append("O4_MANIPULATION_VETO")
    if cascade_confirmation and cascade != side:
        vetoes.append("O2_CONTINUATION_NOT_CONFIRMED")
    if not cascade_confirmation and cascade not in (0, None):
        vetoes.append("O2_ACTIVE_CASCADE_VETO")

    stop = distance = None
    size = Decimal(0)
    with localcontext(_WAVE34_CONTEXT):
        if None not in (px, atr_value, side):
            distance = 4 * atr_value
            stop = px - side * distance
            if stop <= 0:
                vetoes.append("NONPOSITIVE_ATR_STOP")
        if not vetoes:
            size = regime * max(Decimal("0.15"), (1 - Decimal("0.85") * probability) * (net / (net + width)))
    return _wave34_result(
        strategy, intent, vetoes, size, **cost, side=side,
        stop_price=str(stop) if stop is not None else None,
        stop_distance=str(distance) if distance is not None else None,
        regime_size_mult=str(regime) if regime is not None else None,
        nettable_flow_tag=None if vetoes else "CENTER_BOOK_NETTABLE",
    )


def apply_wave33_infra_overlay(**inputs: Unpack[ThroneOverlayInputs]) -> dict[str, Any]:
    """Require an O2 cascade in the direction of the candidate range breakout."""
    return _apply_throne_overlay("breakout", cascade_confirmation=True, vpin_limit=Decimal("0.80"), **inputs)


class BreakoutStrategy(BaseStrategy):
    """
    Production-depth breakout strategy with 8 confirmation layers.

    Detects consolidation ranges via BB/Keltner squeeze, scores range
    quality, waits for volume-confirmed breakout with momentum alignment,
    filters false breakouts with hold-bar analysis, and enters with
    range-projected targets. Historical outcome tracking adjusts confidence
    per pair. Auto-pauses after consecutive losses.
    """

    # ─────────────────────────────────────────────────────────
    # INIT
    # ─────────────────────────────────────────────────────────

    def __init__(self) -> None:
        super().__init__(
            strategy_id="cluster1.breakout",
            name="Breakout",
            cluster="cluster1",
            description="Trades range escapes with volume confirmation after compression",
        )
        self._parameters: Dict[str, Any] = {
            # ── Range detection ──
            "bb_period": 20,                   # Bollinger Band period
            "bb_std": 2.0,                     # Bollinger Band std dev
            "keltner_period": 20,              # Keltner channel EMA period
            "keltner_atr_period": 14,          # Keltner ATR period
            "keltner_atr_mult": 1.5,           # Keltner ATR multiplier
            "bb_squeeze_pctile": 0.25,         # BB width percentile for squeeze
            "min_range_bars": 15,              # Min bars in consolidation
            "max_range_bars": 80,              # Max bars (stale after this)
            "min_range_touches": 2,            # Min touches of S/R boundary
            "range_atr_max_width": 4.0,        # Range wider than this ATR = not consolidation
            # ── Volume compression ──
            "volume_sma_period": 20,           # Volume baseline period
            "volume_decline_threshold": 0.10,  # Min volume decrease in range
            "volume_dryup_mult": 0.5,          # Volume below this x SMA = dry-up
            # ── Breakout candle ──
            "breakout_min_body_pct": 0.45,     # Min body-to-range ratio of breakout candle
            "breakout_min_atr_range": 1.0,     # Min breakout bar range in ATRs
            "breakout_close_pct": 0.70,        # Close must be in top/bottom N% of bar
            # ── Breakout volume ──
            "breakout_volume_mult": 2.0,       # Breakout bar volume > this x SMA
            "breakout_volume_min": 1.3,        # Minimum elevated volume
            "obv_enabled": True,               # Check OBV thrust on breakout
            # ── False breakout filter ──
            "hold_bars": 2,                    # Bars that must close outside range
            "max_false_breakouts": 2,          # Max prior false breakouts in range
            "reentry_rejection_bars": 3,       # Check for re-entry rejection after breakout
            # ── Momentum ──
            "adx_period": 14,                  # ADX period
            "adx_rising_bars": 3,              # Bars ADX must be rising
            "rsi_period": 14,                  # RSI period
            "rsi_ob": 75,                      # RSI overbought (caution for long breakout)
            "rsi_os": 25,                      # RSI oversold (caution for short breakout)
            "macd_fast": 12,                   # MACD fast
            "macd_slow": 26,                   # MACD slow
            "macd_signal": 9,                  # MACD signal
            # ── Higher TF ──
            "higher_tf_ema_fast": 21,          # HTF fast EMA
            "higher_tf_ema_slow": 55,          # HTF slow EMA
            # ── Entry / Exit ──
            "sl_placement": "midrange",        # "midrange" or "opposite"
            "sl_atr_buffer": 0.3,              # ATR buffer added to SL
            "atr_period": 14,                  # ATR period
            "tp1_range_mult": 1.0,             # TP1 at 1x range height
            "tp2_range_mult": 2.0,             # TP2 at 2x range height
            "tp1_close_pct": 0.50,             # Close 50% at TP1
            "tp2_close_pct": 0.30,             # Close 30% at TP2
            "trailing_atr_mult": 1.5,          # Trail remaining 20% at this x ATR
            # ── Confidence ──
            "min_confidence": 0.45,            # Min confidence to fire
            "loss_adj_confidence": 0.55,       # Raised threshold after 2+ losses
            # ── Rate limits ──
            "max_daily_signals": 3,            # Max signals per pair per day
            "cooldown_bars": 10,               # Bars between signals on same pair
            # ── Auto-pause ──
            "auto_pause_losses": 4,            # Consecutive losses before auto-pause
            "hit_rate_adj_min_trades": 15,     # Min trades for pair adjustment
            "hit_rate_adj_weight": 0.08,       # Pair hit-rate adjustment weight
        }

        # ── Internal state ──
        self._last_signal_bar: Dict[str, int] = {}
        self._daily_count: Dict[str, int] = {}
        self._daily_date: str = ""
        self._consecutive_losses: int = 0
        self._bar_count: Dict[str, int] = {}
        self._auto_paused: bool = False
        self._auto_pause_until: str = ""

        # ── Historical tracking ──
        self._pair_history: Dict[str, Dict[str, Any]] = {}

        # ── Range tracking ──
        self._active_ranges: Dict[str, Dict[str, Any]] = {}
        # { pair: { top, bottom, start_bar, touches_top, touches_bottom, false_bos } }

    # ─────────────────────────────────────────────────────────
    # HELPERS
    # ─────────────────────────────────────────────────────────

    def _safe(self, val: float, fallback: float = 0.0) -> float:
        """Return fallback if NaN/inf."""
        if math.isnan(val) or math.isinf(val):
            return fallback
        return val

    def _detect_range(self, highs: List[float], lows: List[float],
                      closes: List[float], atr_val: float, i: int,
                      sups: List[float], ress: List[float]) -> Optional[Dict[str, Any]]:
        """
        Detect if price is in a consolidation range.

        Finds the tightest S/R channel around current price, counts touches
        of each boundary, measures duration, and validates range width.
        Returns range dict or None.
        """
        p = self._parameters
        price = closes[i]

        # Find nearest support below and resistance above
        sup_below = [s for s in sups if s < price]
        res_above = [r for r in ress if r > price]
        if not sup_below or not res_above:
            return None

        nearest_sup = max(sup_below)
        nearest_res = min(res_above)
        range_height = nearest_res - nearest_sup

        if range_height <= 0:
            return None

        # Range width check (shouldn't be too wide)
        range_atr = range_height / atr_val if atr_val > 0 else 999
        if range_atr > p["range_atr_max_width"]:
            return None

        # Count how long price has been in this range
        range_bars = 0
        touches_top = 0
        touches_bottom = 0
        false_breakouts = 0
        touch_threshold = range_height * 0.15  # Within 15% of boundary = touch

        for j in range(i, max(0, i - p["max_range_bars"]), -1):
            if lows[j] <= nearest_sup - atr_val * 0.5 or highs[j] >= nearest_res + atr_val * 0.5:
                # Price was outside range — range started after this
                break
            range_bars += 1

            # Touch detection
            if highs[j] >= nearest_res - touch_threshold:
                touches_top += 1
            if lows[j] <= nearest_sup + touch_threshold:
                touches_bottom += 1

            # False breakout detection (wick above/below but close inside)
            if highs[j] > nearest_res and closes[j] < nearest_res:
                false_breakouts += 1
            if lows[j] < nearest_sup and closes[j] > nearest_sup:
                false_breakouts += 1

        if range_bars < p["min_range_bars"]:
            return None

        total_touches = touches_top + touches_bottom
        if total_touches < p["min_range_touches"]:
            return None

        # Range symmetry (both boundaries touched = healthier range)
        symmetry = min(touches_top, touches_bottom) / max(touches_top, touches_bottom, 1)

        return {
            "top": nearest_res,
            "bottom": nearest_sup,
            "height": range_height,
            "height_atr": round(range_atr, 2),
            "bars": range_bars,
            "touches_top": touches_top,
            "touches_bottom": touches_bottom,
            "total_touches": total_touches,
            "false_breakouts": false_breakouts,
            "symmetry": round(symmetry, 2),
            "midpoint": (nearest_res + nearest_sup) / 2,
        }

    def _check_squeeze(self, bb_upper: List[float], bb_lower: List[float],
                       kelt_upper: List[float], kelt_lower: List[float],
                       bw_vals: List[float], i: int) -> Dict[str, Any]:
        """
        Detect Bollinger-inside-Keltner squeeze (TTM Squeeze style).

        When BB fits inside Keltner channels, volatility is compressed and
        a breakout is imminent. Also measures BB width percentile and
        squeeze duration.
        """
        p = self._parameters
        result = {
            "bb_inside_keltner": False,
            "squeeze_bars": 0,
            "bw_percentile": 1.0,
            "firing": False,  # Squeeze just released
            "score": 0.0,
        }

        bb_u = self._safe(bb_upper[i])
        bb_l = self._safe(bb_lower[i])
        k_u = self._safe(kelt_upper[i])
        k_l = self._safe(kelt_lower[i])

        if bb_u <= 0 or k_u <= 0:
            return result

        # BB inside Keltner = squeeze ON
        inside = bb_u < k_u and bb_l > k_l
        result["bb_inside_keltner"] = inside

        # Count consecutive squeeze bars
        squeeze_bars = 0
        for j in range(i, max(0, i - 60), -1):
            bbu = self._safe(bb_upper[j])
            bbl = self._safe(bb_lower[j])
            ku = self._safe(kelt_upper[j])
            kl = self._safe(kelt_lower[j])
            if bbu > 0 and ku > 0 and bbu < ku and bbl > kl:
                squeeze_bars += 1
            else:
                break
        result["squeeze_bars"] = squeeze_bars

        # BB width percentile
        recent_bw = [bw_vals[j] for j in range(max(0, i - 60), i + 1)
                     if not math.isnan(bw_vals[j])]
        if recent_bw:
            cur_bw = self._safe(bw_vals[i], 999)
            result["bw_percentile"] = sum(1 for w in recent_bw if w <= cur_bw) / len(recent_bw)

        # Squeeze firing: was in squeeze, now BB expanding outside Keltner
        if not inside and squeeze_bars == 0 and i >= 1:
            prev_bbu = self._safe(bb_upper[i - 1])
            prev_bbl = self._safe(bb_lower[i - 1])
            prev_ku = self._safe(kelt_upper[i - 1])
            prev_kl = self._safe(kelt_lower[i - 1])
            if prev_bbu > 0 and prev_ku > 0 and prev_bbu < prev_ku and prev_bbl > prev_kl:
                result["firing"] = True

        # Score the squeeze
        if result["firing"]:
            result["score"] = 0.20  # Just fired = best signal
        elif inside and squeeze_bars >= 8:
            result["score"] = 0.15  # Long squeeze building
        elif inside:
            result["score"] = 0.10  # In squeeze
        elif result["bw_percentile"] <= p["bb_squeeze_pctile"]:
            result["score"] = 0.08  # Low BB width but no Keltner squeeze

        return result

    def _score_breakout_candle(self, opens: List[float], closes: List[float],
                                highs: List[float], lows: List[float],
                                atr_val: float, direction: str, i: int) -> Dict[str, Any]:
        """
        Score the breakout candle's quality.

        Checks body-to-range ratio, bar range vs ATR, close position,
        and directional conviction.
        """
        p = self._parameters
        result = {"score": 0.0, "body_pct": 0.0, "bar_range_atr": 0.0, "close_position": 0.0, "notes": []}

        bar_range = highs[i] - lows[i]
        if bar_range <= 0:
            return result

        body = abs(closes[i] - opens[i])
        body_pct = body / bar_range
        result["body_pct"] = round(body_pct, 3)

        bar_range_atr = bar_range / atr_val if atr_val > 0 else 0
        result["bar_range_atr"] = round(bar_range_atr, 2)

        # Close position within bar (1.0 = close at high for bullish)
        if direction == "bullish":
            close_pos = (closes[i] - lows[i]) / bar_range
        else:
            close_pos = (highs[i] - closes[i]) / bar_range
        result["close_position"] = round(close_pos, 3)

        # Directional check
        correct_direction = (direction == "bullish" and closes[i] > opens[i]) or \
                            (direction == "bearish" and closes[i] < opens[i])

        score = 0.0

        # Body quality
        if body_pct >= p["breakout_min_body_pct"]:
            score += 0.06
            result["notes"].append(f"Strong body {body_pct*100:.0f}%")
        elif body_pct >= 0.30:
            score += 0.03
            result["notes"].append(f"Moderate body {body_pct*100:.0f}%")
        else:
            result["notes"].append(f"Weak body {body_pct*100:.0f}%")

        # Bar range vs ATR (bigger breakout bar = more conviction)
        if bar_range_atr >= p["breakout_min_atr_range"] * 1.5:
            score += 0.06
            result["notes"].append(f"Wide bar: {bar_range_atr:.1f}x ATR")
        elif bar_range_atr >= p["breakout_min_atr_range"]:
            score += 0.04
            result["notes"].append(f"Adequate bar: {bar_range_atr:.1f}x ATR")
        else:
            score += 0.01
            result["notes"].append(f"Narrow bar: {bar_range_atr:.1f}x ATR")

        # Close position
        if close_pos >= p["breakout_close_pct"]:
            score += 0.04
            result["notes"].append(f"Close at {close_pos*100:.0f}% of bar — strong conviction")
        elif close_pos >= 0.50:
            score += 0.02
            result["notes"].append(f"Close at {close_pos*100:.0f}% of bar")

        # Directional alignment
        if correct_direction:
            score += 0.02
        else:
            score -= 0.03
            result["notes"].append("Candle closed against breakout direction")

        result["score"] = round(max(0.0, min(0.18, score)), 4)
        return result

    def _count_prior_false_breakouts(self, highs: List[float], lows: List[float],
                                      closes: List[float], range_top: float,
                                      range_bottom: float, i: int,
                                      lookback: int = 30) -> int:
        """Count prior false breakouts: wicks beyond range but close inside."""
        count = 0
        for j in range(max(0, i - lookback), i):
            if highs[j] > range_top and closes[j] < range_top:
                count += 1
            if lows[j] < range_bottom and closes[j] > range_bottom:
                count += 1
        return count

    def _get_pair_hit_rate_adj(self, pair: str) -> float:
        """Pair-specific confidence adjustment from historical outcomes."""
        p = self._parameters
        hist = self._pair_history.get(pair)
        if not hist or hist["total"] < p["hit_rate_adj_min_trades"]:
            return 0.0
        hit_rate = hist["wins"] / hist["total"]
        adj = (hit_rate - 0.50) * p["hit_rate_adj_weight"]
        return round(max(-0.06, min(0.06, adj)), 4)

    # ─────────────────────────────────────────────────────────
    # SIGNAL GENERATION
    # ─────────────────────────────────────────────────────────

    def generate_signal(self, data: MarketData) -> Optional[Signal]:
        """
        Main signal generation with 8 confirmation layers.

        Returns a Signal with named confidence components and detailed
        reasoning, or None if any gate fails.
        """
        pair = data.pair
        n = data.bar_count
        if n < 100:
            return None

        # ── Bar tracking + rate limits ──
        self._bar_count[pair] = self._bar_count.get(pair, 0) + 1
        bar_idx = self._bar_count[pair]

        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self._daily_date != today:
            self._daily_date = today
            self._daily_count.clear()
            if self._auto_paused and self._auto_pause_until <= today:
                self._auto_paused = False
                logger.info(f"[Breakout] Auto-pause expired for {pair}")

        if self._auto_paused:
            return None
        if bar_idx - self._last_signal_bar.get(pair, -999) < self._parameters["cooldown_bars"]:
            return None
        if self._daily_count.get(pair, 0) >= self._parameters["max_daily_signals"]:
            return None

        p = self._parameters
        closes = data.closes
        highs = data.highs
        lows = data.lows
        volumes = data.volumes
        opens = list(data.opens) if data.opens else closes
        i = n - 1

        # ── Pre-compute indicators ──
        atr_vals = ind.atr(highs, lows, closes, p["atr_period"])
        bb_upper, bb_mid, bb_lower = ind.bollinger(closes, p["bb_period"], p["bb_std"])
        kelt_upper, kelt_mid, kelt_lower = ind.keltner(
            highs, lows, closes, p["keltner_period"], p["keltner_atr_period"], p["keltner_atr_mult"]
        )
        bw_vals = ind.bb_width(closes, p["bb_period"], p["bb_std"])
        sups, ress = ind.support_resistance(highs, lows, closes, lookback=max(60, p["min_range_bars"] * 3))
        adx_vals, plus_di, minus_di = ind.adx(highs, lows, closes, p["adx_period"])
        rsi_vals = ind.rsi(closes, p["rsi_period"])
        macd_line, macd_sig, macd_hist = ind.macd(closes, p["macd_fast"], p["macd_slow"], p["macd_signal"])
        obv_vals = ind.obv(closes, volumes)
        vol_spikes = ind.volume_spike(volumes, p["volume_sma_period"], p["breakout_volume_mult"])
        vol_sma = ind.sma(volumes, p["volume_sma_period"])
        vol_dryup = ind.volume_dryup(volumes, p["volume_sma_period"], p["volume_dryup_mult"])
        ema_fast_htf = ind.ema(closes, p["higher_tf_ema_fast"])
        ema_slow_htf = ind.ema(closes, p["higher_tf_ema_slow"])
        vwap_vals = ind.vwap(highs, lows, closes, volumes)
        swing_h = ind.swing_highs(highs, lookback=8)
        swing_l = ind.swing_lows(lows, lookback=8)

        cur_atr = self._safe(atr_vals[i], closes[i] * 0.005)
        cur_adx = self._safe(adx_vals[i])
        cur_rsi = self._safe(rsi_vals[i], 50)
        cur_macd_h = self._safe(macd_hist[i])
        cur_vol_sma = self._safe(vol_sma[i], 1)

        if cur_atr <= 0:
            return None

        # ═════════════════════════════════════════════════════
        # LAYER 1: RANGE DETECTION + BB/KELTNER SQUEEZE
        # ═════════════════════════════════════════════════════

        range_info = self._detect_range(highs, lows, closes, cur_atr, i, sups, ress)
        squeeze_info = self._check_squeeze(bb_upper, bb_lower, kelt_upper, kelt_lower, bw_vals, i)

        l1_score = 0.0
        l1_notes = []

        has_range = range_info is not None
        has_squeeze = squeeze_info["score"] > 0

        if has_range and has_squeeze:
            l1_score = 0.15
            l1_notes.append(
                f"Range: {range_info['bars']} bars, "
                f"{range_info['height_atr']} ATR wide, "
                f"{range_info['total_touches']} touches "
                f"(top {range_info['touches_top']}, bottom {range_info['touches_bottom']})"
            )
            if squeeze_info["bb_inside_keltner"]:
                l1_score += 0.05
                l1_notes.append(
                    f"TTM squeeze active ({squeeze_info['squeeze_bars']} bars)"
                )
            if squeeze_info["firing"]:
                l1_score += 0.05
                l1_notes.append("Squeeze FIRING — BB just expanded outside Keltner")
            # Range symmetry bonus
            if range_info["symmetry"] > 0.6:
                l1_score += 0.02
                l1_notes.append(f"Symmetric range (ratio {range_info['symmetry']})")
        elif has_range:
            l1_score = 0.12
            l1_notes.append(
                f"S/R range: {range_info['bars']} bars, "
                f"{range_info['height_atr']} ATR wide, "
                f"{range_info['total_touches']} touches"
            )
        elif has_squeeze:
            l1_score = squeeze_info["score"]
            l1_notes.append(
                f"BB squeeze (percentile {squeeze_info['bw_percentile']*100:.0f}%) "
                f"but no clear S/R range"
            )
        else:
            return None  # No range and no squeeze

        l1_score = round(min(0.28, l1_score), 4)

        # ═════════════════════════════════════════════════════
        # LAYER 2: VOLUME COMPRESSION DURING CONSOLIDATION
        # ═════════════════════════════════════════════════════

        l2_score = 0.0
        l2_notes = []

        range_bars = range_info["bars"] if range_info else p["min_range_bars"]
        scan_start = max(0, i - range_bars)

        if i >= 10:
            # Split range volume into early and late halves
            mid_bar = scan_start + (i - scan_start) // 2
            early_vols = volumes[scan_start:mid_bar]
            late_vols = volumes[mid_bar:i]

            early_avg = sum(early_vols) / len(early_vols) if early_vols else 1
            late_avg = sum(late_vols) / len(late_vols) if late_vols else 1

            if early_avg > 0:
                vol_decline = 1 - (late_avg / early_avg)
                if vol_decline > p["volume_decline_threshold"] * 2:
                    l2_score = 0.12
                    l2_notes.append(
                        f"Strong volume compression: {vol_decline*100:.1f}% decline "
                        f"(early avg {early_avg:.0f} → late avg {late_avg:.0f})"
                    )
                elif vol_decline > p["volume_decline_threshold"]:
                    l2_score = 0.08
                    l2_notes.append(
                        f"Volume declining: {vol_decline*100:.1f}% decrease"
                    )
                elif vol_decline > 0:
                    l2_score = 0.04
                    l2_notes.append(f"Mild volume decrease: {vol_decline*100:.1f}%")
                else:
                    l2_notes.append("No volume compression")

            # Check for volume dry-up in last few bars
            dryup_count = sum(1 for j in range(max(0, i - 5), i) if vol_dryup[j])
            if dryup_count >= 2:
                l2_score += 0.04
                l2_notes.append(f"Volume dry-up: {dryup_count} of last 5 bars below threshold")

        l2_score = round(min(0.16, l2_score), 4)

        # ═════════════════════════════════════════════════════
        # DETERMINE BREAKOUT DIRECTION
        # ═════════════════════════════════════════════════════

        bo_dir: Optional[str] = None
        range_top = range_info["top"] if range_info else self._safe(bb_upper[i])
        range_bottom = range_info["bottom"] if range_info else self._safe(bb_lower[i])

        # Check for breakout above range top
        if range_top > 0 and closes[i] > range_top:
            bo_dir = "bullish"
        elif range_bottom > 0 and closes[i] < range_bottom:
            bo_dir = "bearish"

        # Fallback: BB breakout if no S/R range
        if bo_dir is None and not range_info:
            bb_u = self._safe(bb_upper[i])
            bb_l = self._safe(bb_lower[i])
            if bb_u > 0 and closes[i] > bb_u:
                bo_dir = "bullish"
            elif bb_l > 0 and closes[i] < bb_l:
                bo_dir = "bearish"

        if bo_dir is None:
            return None

        # ═════════════════════════════════════════════════════
        # LAYER 3: BREAKOUT CANDLE QUALITY
        # ═════════════════════════════════════════════════════

        candle_info = self._score_breakout_candle(opens, closes, highs, lows, cur_atr, bo_dir, i)
        l3_score = candle_info["score"]
        l3_notes = candle_info["notes"]

        if l3_score < 0.02:
            return None

        # ═════════════════════════════════════════════════════
        # LAYER 4: BREAKOUT VOLUME CONFIRMATION
        # ═════════════════════════════════════════════════════

        l4_score = 0.0
        l4_notes = []

        vol_ratio = volumes[i] / cur_vol_sma if cur_vol_sma > 0 else 1.0

        if vol_spikes[i]:
            l4_score = 0.12
            l4_notes.append(
                f"Volume spike: {vol_ratio:.1f}x average "
                f"(threshold {p['breakout_volume_mult']}x)"
            )
            # Extra credit for extreme volume
            if vol_ratio > p["breakout_volume_mult"] * 1.5:
                l4_score += 0.04
                l4_notes.append(f"Extreme volume: {vol_ratio:.1f}x — institutional participation likely")
        elif vol_ratio > p["breakout_volume_min"]:
            l4_score = 0.06
            l4_notes.append(f"Elevated volume: {vol_ratio:.1f}x average")
        else:
            # No volume on breakout is a red flag
            l4_score = 0.0
            l4_notes.append(f"Low volume breakout: {vol_ratio:.1f}x average — suspect")

        # OBV thrust check
        if p["obv_enabled"] and i >= 5:
            obv_now = obv_vals[i]
            obv_5ago = obv_vals[i - 5]
            obv_change = obv_now - obv_5ago
            obv_aligned = (bo_dir == "bullish" and obv_change > 0) or \
                          (bo_dir == "bearish" and obv_change < 0)
            if obv_aligned:
                l4_score += 0.03
                l4_notes.append("OBV confirming breakout direction")
            else:
                l4_score -= 0.02
                l4_notes.append("OBV diverging from breakout — warning")

        l4_score = round(max(0.0, min(0.20, l4_score)), 4)

        # Gate: need at least some volume
        if l4_score < 0.03 and l3_score < 0.10:
            return None

        # ═════════════════════════════════════════════════════
        # LAYER 5: FALSE BREAKOUT FILTER
        # ═════════════════════════════════════════════════════

        l5_score = 0.0
        l5_notes = []

        # Prior false breakouts count
        if range_info:
            prior_fakes = range_info["false_breakouts"]
        else:
            prior_fakes = self._count_prior_false_breakouts(
                highs, lows, closes, range_top, range_bottom, i, 40
            )

        if prior_fakes > p["max_false_breakouts"]:
            l5_score = -0.06
            l5_notes.append(
                f"{prior_fakes} prior false breakouts — level unreliable"
            )
        elif prior_fakes > 0:
            l5_notes.append(f"{prior_fakes} prior false breakout(s)")
        else:
            l5_score += 0.03
            l5_notes.append("No prior false breakouts — clean level")

        # Hold bars: price must have closed outside range for N bars
        held_bars = 0
        for j in range(1, min(p["hold_bars"] + 1, bar_idx)):
            prev_i = i - j
            if prev_i < 0:
                break
            if bo_dir == "bullish" and closes[prev_i] > range_top:
                held_bars += 1
            elif bo_dir == "bearish" and closes[prev_i] < range_bottom:
                held_bars += 1

        if held_bars >= p["hold_bars"]:
            l5_score += 0.10
            l5_notes.append(
                f"Price held outside range for {held_bars}/{p['hold_bars']} bars — confirmed"
            )
        elif held_bars >= 1:
            l5_score += 0.05
            l5_notes.append(f"Partial hold: {held_bars}/{p['hold_bars']} bars")
        else:
            l5_score += 0.02
            l5_notes.append("First bar of breakout — no hold confirmation yet")

        # Re-entry rejection check (price tried to come back in but was rejected)
        if i >= 3 and held_bars >= 1:
            rejection_found = False
            for j in range(1, min(p["reentry_rejection_bars"] + 1, i)):
                prev_j = i - j
                if bo_dir == "bullish":
                    if lows[prev_j] <= range_top and closes[prev_j] > range_top:
                        rejection_found = True
                        break
                else:
                    if highs[prev_j] >= range_bottom and closes[prev_j] < range_bottom:
                        rejection_found = True
                        break
            if rejection_found:
                l5_score += 0.04
                l5_notes.append("Re-entry rejection found — level flip confirmed")

        l5_score = round(max(-0.06, min(0.18, l5_score)), 4)

        # ═════════════════════════════════════════════════════
        # LAYER 6: MOMENTUM ALIGNMENT
        # ═════════════════════════════════════════════════════

        l6_score = 0.0
        l6_notes = []

        # ADX rising (trending strength increasing)
        adx_rising = False
        if i >= p["adx_rising_bars"]:
            adx_values = [self._safe(adx_vals[i - j]) for j in range(p["adx_rising_bars"] + 1)]
            adx_rising = all(adx_values[j] >= adx_values[j + 1] for j in range(len(adx_values) - 1))
            if adx_rising and cur_adx > 20:
                l6_score += 0.06
                l6_notes.append(f"ADX rising: {adx_values[-1]:.1f} → {cur_adx:.1f} over {p['adx_rising_bars']} bars")
            elif adx_rising:
                l6_score += 0.03
                l6_notes.append(f"ADX rising from low level ({cur_adx:.1f})")
            elif cur_adx > 25:
                l6_score += 0.02
                l6_notes.append(f"ADX strong at {cur_adx:.1f} but not rising")

        # DI alignment
        cur_pdi = self._safe(plus_di[i])
        cur_mdi = self._safe(minus_di[i])
        di_aligned = (bo_dir == "bullish" and cur_pdi > cur_mdi) or \
                     (bo_dir == "bearish" and cur_mdi > cur_pdi)
        if di_aligned:
            l6_score += 0.02
            l6_notes.append(f"+DI {cur_pdi:.1f} / -DI {cur_mdi:.1f} — aligned with breakout")

        # RSI confirmation
        if bo_dir == "bullish":
            if 50 < cur_rsi < p["rsi_ob"]:
                l6_score += 0.03
                l6_notes.append(f"RSI {cur_rsi:.1f} — bullish momentum, not overbought")
            elif cur_rsi >= p["rsi_ob"]:
                l6_score -= 0.03
                l6_notes.append(f"RSI {cur_rsi:.1f} — overbought, caution on long breakout")
        else:
            if p["rsi_os"] < cur_rsi < 50:
                l6_score += 0.03
                l6_notes.append(f"RSI {cur_rsi:.1f} — bearish momentum, not oversold")
            elif cur_rsi <= p["rsi_os"]:
                l6_score -= 0.03
                l6_notes.append(f"RSI {cur_rsi:.1f} — oversold, caution on short breakout")

        # MACD histogram expanding in breakout direction
        if i >= 2:
            prev_hist = self._safe(macd_hist[i - 1])
            if bo_dir == "bullish" and cur_macd_h > prev_hist and cur_macd_h > 0:
                l6_score += 0.04
                l6_notes.append(
                    f"MACD histogram expanding bullish: {prev_hist:.4f} → {cur_macd_h:.4f}"
                )
            elif bo_dir == "bearish" and cur_macd_h < prev_hist and cur_macd_h < 0:
                l6_score += 0.04
                l6_notes.append(
                    f"MACD histogram expanding bearish: {prev_hist:.4f} → {cur_macd_h:.4f}"
                )
            else:
                l6_notes.append(f"MACD histogram: {cur_macd_h:.4f} (not expanding in breakout direction)")

        l6_score = round(max(-0.03, min(0.18, l6_score)), 4)

        # ═════════════════════════════════════════════════════
        # LAYER 7: HIGHER TIMEFRAME BIAS
        # ═════════════════════════════════════════════════════

        l7_score = 0.0
        l7_notes = []

        ef_htf = self._safe(ema_fast_htf[i])
        es_htf = self._safe(ema_slow_htf[i])

        if ef_htf > 0 and es_htf > 0:
            htf_bullish = ef_htf > es_htf
            htf_bearish = ef_htf < es_htf

            # EMA slope
            htf_slope = 0.0
            if i >= 5:
                prev_ef = self._safe(ema_fast_htf[i - 5])
                if prev_ef > 0:
                    htf_slope = (ef_htf - prev_ef) / prev_ef

            htf_dir = "bullish" if htf_bullish else "bearish" if htf_bearish else "neutral"
            aligned = (bo_dir == "bullish" and htf_dir == "bullish") or \
                      (bo_dir == "bearish" and htf_dir == "bearish")

            if aligned:
                l7_score = 0.10
                l7_notes.append(
                    f"HTF EMA {p['higher_tf_ema_fast']}/{p['higher_tf_ema_slow']} — "
                    f"{htf_dir}, aligned with breakout (slope {htf_slope*100:.2f}%)"
                )
                # Strong slope bonus
                if abs(htf_slope) > 0.005:
                    l7_score += 0.03
                    l7_notes.append("Strong HTF slope")
            elif htf_dir == "neutral":
                l7_score = 0.05
                l7_notes.append("HTF neutral — no directional bias")
            else:
                l7_score = 0.01
                l7_notes.append(f"HTF {htf_dir} — counter to breakout direction")

        # HTF from data.extra
        htf_trend = data.extra.get("htf_trend", "")
        if htf_trend:
            if htf_trend == bo_dir:
                l7_score += 0.02
                l7_notes.append("External HTF confirms breakout direction")
            else:
                l7_notes.append(f"External HTF: {htf_trend} (different from breakout)")

        l7_score = round(min(0.15, l7_score), 4)

        # ═════════════════════════════════════════════════════
        # LAYER 8: SESSION + REGIME + CONTEXT
        # ═════════════════════════════════════════════════════

        l8_score = 0.0
        l8_notes = []

        # Session timing
        session_name = "off_hours"
        if data.timestamps:
            ts = data.timestamps[-1] if isinstance(data.timestamps[-1], datetime) else datetime.now(timezone.utc)
            if ind.is_session_overlap(ts):
                l8_score += 0.05
                session_name = "london_ny_overlap"
            elif ind.is_london_session(ts):
                l8_score += 0.04
                session_name = "london"
            elif ind.is_ny_session(ts):
                l8_score += 0.03
                session_name = "new_york"
            elif ind.is_asia_session(ts):
                l8_score += 0.02
                session_name = "asia"
            else:
                l8_score += 0.01
            l8_notes.append(f"Session: {session_name.replace('_', ' ').title()}")

            # Day of week
            dow = ind.day_of_week(ts)
            if dow == 0:  # Monday
                l8_notes.append("Monday — gap breakouts possible")
            elif dow == 4:
                l8_score -= 0.01
                l8_notes.append("Friday — reduced conviction for breakouts")

        # Regime filter (breakouts prefer RANGING or early VOLATILE)
        regime_name = str(data.extra.get("regime", "UNKNOWN"))
        if hasattr(data.extra.get("regime"), "value"):
            regime_name = data.extra["regime"].value

        if regime_name == "RANGING":
            l8_score += 0.06
            l8_notes.append("Regime RANGING — ideal for breakout strategies")
        elif regime_name == "VOLATILE":
            l8_score += 0.04
            l8_notes.append("Regime VOLATILE — breakout potential but wider stops needed")
        elif regime_name in ("TRENDING_UP", "TRENDING_DOWN"):
            # Trending regime: breakouts are continuation, slightly less ideal
            l8_score += 0.02
            l8_notes.append(f"Regime {regime_name} — continuation breakout")
        else:
            l8_notes.append(f"Regime: {regime_name}")

        # VWAP context
        cur_vwap = self._safe(vwap_vals[i])
        if cur_vwap > 0:
            vwap_aligned = (bo_dir == "bullish" and closes[i] > cur_vwap) or \
                           (bo_dir == "bearish" and closes[i] < cur_vwap)
            if vwap_aligned:
                l8_score += 0.01
                l8_notes.append("Price on correct side of VWAP")

        l8_score = round(max(-0.02, min(0.12, l8_score)), 4)

        # ═════════════════════════════════════════════════════
        # CONFIDENCE AGGREGATION
        # ═════════════════════════════════════════════════════

        pair_adj = self._get_pair_hit_rate_adj(pair)

        cc = {
            "range_quality": l1_score,
            "volume_compression": l2_score,
            "breakout_candle": l3_score,
            "breakout_volume": l4_score,
            "false_bo_filter": l5_score,
            "momentum_alignment": l6_score,
            "higher_tf_bias": l7_score,
            "session_regime": l8_score,
        }
        raw_confidence = sum(cc.values())

        if pair_adj != 0:
            cc["pair_history_adj"] = pair_adj

        confidence = min(1.0, max(0.0, raw_confidence + pair_adj))

        threshold = p["loss_adj_confidence"] if self._consecutive_losses >= 2 else p["min_confidence"]
        if confidence < threshold:
            return None

        # ═════════════════════════════════════════════════════
        # ENTRY / EXIT CALCULATION
        # ═════════════════════════════════════════════════════

        direction = Direction.LONG if bo_dir == "bullish" else Direction.SHORT
        entry = closes[i]
        range_height = range_info["height"] if range_info else cur_atr * 2

        if range_info:
            if p["sl_placement"] == "midrange":
                sl = range_info["midpoint"]
            else:
                sl = range_info["bottom"] - cur_atr * p["sl_atr_buffer"] if direction == Direction.LONG \
                    else range_info["top"] + cur_atr * p["sl_atr_buffer"]
        else:
            sl = entry - cur_atr * 2 if direction == Direction.LONG else entry + cur_atr * 2

        sl_dist = abs(entry - sl)
        if sl_dist <= 0:
            return None

        # Sanity: SL shouldn't be too far
        if sl_dist > cur_atr * 6:
            sl = entry - cur_atr * 3 if direction == Direction.LONG else entry + cur_atr * 3
            sl_dist = abs(entry - sl)
            if sl_dist <= 0:
                return None

        tp1_dist = range_height * p["tp1_range_mult"]
        tp2_dist = range_height * p["tp2_range_mult"]
        tp1 = entry + tp1_dist if direction == Direction.LONG else entry - tp1_dist
        tp2 = entry + tp2_dist if direction == Direction.LONG else entry - tp2_dist
        tp = tp1  # Primary TP

        # R:R check
        if tp1_dist / sl_dist < 1.2:
            return None

        # ═════════════════════════════════════════════════════
        # REASONING
        # ═════════════════════════════════════════════════════

        primary_parts = [f"{'Bullish' if bo_dir == 'bullish' else 'Bearish'} breakout"]
        if range_info and squeeze_info["bb_inside_keltner"]:
            primary_parts.append("from TTM squeeze + S/R range")
        elif range_info:
            primary_parts.append(f"from {range_info['bars']}-bar S/R range")
        elif squeeze_info["score"] > 0:
            primary_parts.append("from BB squeeze")
        if vol_spikes[i]:
            primary_parts.append(f"with {vol_ratio:.1f}x volume spike")

        reasoning = {
            "primary_trigger": " ".join(primary_parts),
            "L1_range": "; ".join(l1_notes) if l1_notes else "No range data",
            "L2_vol_compression": "; ".join(l2_notes) if l2_notes else "No volume analysis",
            "L3_candle": "; ".join(l3_notes) if l3_notes else "No candle data",
            "L4_volume": "; ".join(l4_notes) if l4_notes else "No breakout volume data",
            "L5_false_bo": "; ".join(l5_notes) if l5_notes else "No hold data",
            "L6_momentum": "; ".join(l6_notes) if l6_notes else "No momentum data",
            "L7_htf": "; ".join(l7_notes) if l7_notes else "No HTF data",
            "L8_context": "; ".join(l8_notes) if l8_notes else session_name,
            "exit_plan": (
                f"SL at {sl:.5f} ({p['sl_placement']} placement). "
                f"TP1 at {tp1:.5f} ({p['tp1_range_mult']}x range, close {p['tp1_close_pct']*100:.0f}%). "
                f"TP2 at {tp2:.5f} ({p['tp2_range_mult']}x range, close {p['tp2_close_pct']*100:.0f}%). "
                f"Trail remaining at {p['trailing_atr_mult']}x ATR."
            ),
            "risk_reward": (
                f"Range height: {range_height:.5f} ({range_height/cur_atr:.1f} ATR). "
                f"SL dist: {sl_dist:.5f}. R:R = 1:{tp1_dist/sl_dist:.1f} (TP1), 1:{tp2_dist/sl_dist:.1f} (TP2)"
            ),
            "confidence_breakdown": cc,
        }

        if pair_adj != 0:
            hist = self._pair_history.get(pair, {})
            reasoning["pair_history"] = (
                f"Pair adjustment: {pair_adj:+.4f} based on "
                f"{hist.get('wins', 0)}/{hist.get('total', 0)} wins"
            )

        # ── Bookkeeping ──
        self._last_signal_bar[pair] = bar_idx
        self._daily_count[pair] = self._daily_count.get(pair, 0) + 1

        return self._make_signal(
            direction=direction,
            pair=pair,
            entry=entry,
            sl=sl,
            tp=tp,
            confidence=confidence,
            regime=Regime(regime_name) if regime_name in [r.value for r in Regime] else Regime.UNKNOWN,
            reasoning=reasoning,
            market=data.market,
            broker=data.broker,
        )

    # ─────────────────────────────────────────────────────────
    # PARAMETER SPACE (25+ tunable)
    # ─────────────────────────────────────────────────────────

    def get_parameter_space(self) -> Dict[str, ParameterRange]:
        p = self._parameters
        return {k: ParameterRange(k, *v) for k, v in {
            # Range detection
            "bb_period": (15, 30, 1, p["bb_period"], "int", "BB period"),
            "bb_std": (1.5, 3.0, 0.25, p["bb_std"], "float", "BB std dev"),
            "keltner_atr_mult": (1.0, 2.5, 0.25, p["keltner_atr_mult"], "float", "Keltner ATR multiplier"),
            "bb_squeeze_pctile": (0.10, 0.40, 0.05, p["bb_squeeze_pctile"], "float", "Squeeze percentile threshold"),
            "min_range_bars": (8, 40, 4, p["min_range_bars"], "int", "Min bars in range"),
            "max_range_bars": (40, 120, 10, p["max_range_bars"], "int", "Max bars in range"),
            "min_range_touches": (1, 5, 1, p["min_range_touches"], "int", "Min S/R touches"),
            "range_atr_max_width": (2.0, 6.0, 0.5, p["range_atr_max_width"], "float", "Max range width in ATRs"),
            # Volume
            "volume_decline_threshold": (0.05, 0.30, 0.05, p["volume_decline_threshold"], "float", "Volume decline threshold"),
            "volume_dryup_mult": (0.3, 0.7, 0.1, p["volume_dryup_mult"], "float", "Volume dry-up multiplier"),
            # Breakout candle
            "breakout_min_body_pct": (0.30, 0.60, 0.05, p["breakout_min_body_pct"], "float", "Min breakout body %"),
            "breakout_min_atr_range": (0.5, 2.0, 0.25, p["breakout_min_atr_range"], "float", "Min breakout bar ATR range"),
            "breakout_close_pct": (0.50, 0.85, 0.05, p["breakout_close_pct"], "float", "Min close position in bar"),
            # Breakout volume
            "breakout_volume_mult": (1.5, 3.5, 0.25, p["breakout_volume_mult"], "float", "Breakout volume spike mult"),
            "breakout_volume_min": (1.1, 2.0, 0.1, p["breakout_volume_min"], "float", "Min elevated volume"),
            # False breakout
            "hold_bars": (1, 5, 1, p["hold_bars"], "int", "Hold confirmation bars"),
            "max_false_breakouts": (1, 4, 1, p["max_false_breakouts"], "int", "Max prior false breakouts"),
            # Momentum
            "adx_period": (10, 20, 2, p["adx_period"], "int", "ADX period"),
            "adx_rising_bars": (2, 6, 1, p["adx_rising_bars"], "int", "ADX rising lookback"),
            "rsi_ob": (65, 80, 5, p["rsi_ob"], "int", "RSI overbought"),
            "rsi_os": (20, 35, 5, p["rsi_os"], "int", "RSI oversold"),
            # Higher TF
            "higher_tf_ema_fast": (15, 30, 5, p["higher_tf_ema_fast"], "int", "HTF fast EMA"),
            "higher_tf_ema_slow": (40, 100, 10, p["higher_tf_ema_slow"], "int", "HTF slow EMA"),
            # Entry / exit
            "sl_atr_buffer": (0.1, 1.0, 0.1, p["sl_atr_buffer"], "float", "SL ATR buffer"),
            "atr_period": (10, 20, 1, p["atr_period"], "int", "ATR period"),
            "tp1_range_mult": (0.5, 2.0, 0.25, p["tp1_range_mult"], "float", "TP1 range mult"),
            "tp2_range_mult": (1.5, 3.5, 0.25, p["tp2_range_mult"], "float", "TP2 range mult"),
            "trailing_atr_mult": (1.0, 3.0, 0.25, p["trailing_atr_mult"], "float", "Trailing ATR mult"),
            # Confidence
            "min_confidence": (0.40, 0.70, 0.05, p["min_confidence"], "float", "Min confidence"),
            "loss_adj_confidence": (0.55, 0.80, 0.05, p["loss_adj_confidence"], "float", "Confidence after losses"),
            # Rate limits
            "cooldown_bars": (5, 20, 1, p["cooldown_bars"], "int", "Cooldown bars"),
            "max_daily_signals": (1, 5, 1, p["max_daily_signals"], "int", "Max daily signals"),
            # Auto-pause
            "auto_pause_losses": (2, 6, 1, p["auto_pause_losses"], "int", "Consecutive losses for pause"),
        }.items()}

    # ─────────────────────────────────────────────────────────
    # LIFECYCLE
    # ─────────────────────────────────────────────────────────

    def set_parameters(self, params: Dict[str, Any]) -> None:
        for k, v in params.items():
            if k in self._parameters:
                self._parameters[k] = v

    def get_state(self) -> Dict[str, Any]:
        return {
            "strategy_id": self._strategy_id,
            "parameters": dict(self._parameters),
            "status": self._status.value,
            "consecutive_losses": self._consecutive_losses,
            "auto_paused": self._auto_paused,
            "auto_pause_until": self._auto_pause_until,
            "daily_signal_counts": dict(self._daily_count),
            "pair_history": {
                pair: {
                    "total": h["total"],
                    "wins": h["wins"],
                    "hit_rate": round(h["wins"] / max(1, h["total"]), 3),
                }
                for pair, h in self._pair_history.items()
            },
            "active_ranges": {
                pair: {
                    "top": r["top"], "bottom": r["bottom"],
                    "bars": r.get("bars", 0), "touches": r.get("total_touches", 0),
                }
                for pair, r in self._active_ranges.items()
            },
        }

    def get_supported_regimes(self) -> List[Regime]:
        return [Regime.RANGING, Regime.VOLATILE]

    def on_trade_closed(self, result: Dict[str, Any]) -> None:
        """Update tracking after trade closes."""
        is_win = result.get("is_win", False)

        if is_win:
            self._consecutive_losses = 0
        else:
            self._consecutive_losses += 1

        if self._consecutive_losses >= self._parameters["auto_pause_losses"]:
            self._auto_paused = True
            from datetime import timedelta
            pause_until = datetime.now(timezone.utc) + timedelta(hours=24)
            self._auto_pause_until = pause_until.strftime("%Y-%m-%d")
            logger.warning(
                f"[Breakout] Auto-paused after {self._consecutive_losses} losses. "
                f"Resumes {self._auto_pause_until}"
            )

        pair = result.get("pair", "unknown")
        if pair not in self._pair_history:
            self._pair_history[pair] = {"total": 0, "wins": 0, "total_r": 0.0}
        hist = self._pair_history[pair]
        hist["total"] += 1
        if is_win:
            hist["wins"] += 1
        hist["total_r"] += result.get("r_multiple", 0)

    def reset(self) -> None:
        """Reset all internal state."""
        self._last_signal_bar.clear()
        self._daily_count.clear()
        self._consecutive_losses = 0
        self._bar_count.clear()
        self._auto_paused = False
        self._auto_pause_until = ""
        self._pair_history.clear()
        self._active_ranges.clear()

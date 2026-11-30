"""
Throne OS -- Trend Continuation Strategy (cluster1.trend_continuation).

PRODUCTION DEPTH -- Reference implementation. 8 confirmation layers,
impulse-leg measurement, pullback structure validation, EMA convergence
detection, MACD histogram turning, partial TPs, trailing stop, historical
performance tracking, and auto-pause logic.

Enters established trends on pullbacks to structure. The safest strategy
in trending markets. Multi-timeframe EMA alignment + ADX trend strength +
impulse quality + Fibonacci pullback zone + volume profile + MACD turning +
entry trigger candle + session/regime filters.

Confirmation Layers:
  1. ADX trend strength + multi-TF EMA alignment (fast/slow/anchor + HTF)
  2. Impulse-leg quality (min 2 ATR, consecutive bars, velocity)
  3. Pullback structure (Fib 38.2-61.8, EMA zone, swing intact, time ratio)
  4. Volume profile (pullback dry-up, entry surge, OBV direction)
  5. MACD + momentum (histogram turning, RSI zone, stochastic hook)
  6. Entry trigger candle (engulfing, pin bar, strong body)
  7. EMA convergence/divergence (spacing trend, slope alignment)
  8. Session timing + regime filter + Bollinger/Keltner context

Entry/Exit:
  - Entry at close of trigger candle
  - SL below pullback low + ATR buffer (longs) / above pullback high + ATR buffer (shorts)
  - TP1 at 1.5R (close 50%), TP2 at 2.5R (close 30%), Trail at 2xATR (20%)
  - Breakeven move after TP1 hit

25+ tunable parameters via get_parameter_space().
Historical performance tracking with pair-specific hit-rate adjustment.
Auto-pause after configurable consecutive losses.
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple, Unpack

from apex.throne.base_strategy import BaseStrategy
from apex.throne.strategies.breakout_strategy import ThroneOverlayInputs, _apply_throne_overlay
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

WAVE33_INFRA_UPGRADED = True
WAVE34_RESURRECTION_UPGRADED = True


def apply_wave33_infra_overlay(**inputs: Unpack[ThroneOverlayInputs]) -> dict[str, Any]:
    """Require the O2 cascade to confirm the trend resumption direction."""
    return _apply_throne_overlay(
        "trend_continuation", cascade_confirmation=True, vpin_limit=Decimal("0.80"), **inputs,
    )

NaN = float("nan")


class TrendContinuationStrategy(BaseStrategy):
    """
    Production-depth trend continuation with 8 confirmation layers.

    Identifies established trends via ADX + multi-TF EMA stack, waits for
    healthy pullbacks to structure, confirms with MACD histogram turning
    and volume dry-up, then enters on a strong candle trigger. Historical
    outcome tracking adjusts confidence per pair. Auto-pauses after
    consecutive losses.
    """

    # ─────────────────────────────────────────────────────────
    # INIT
    # ─────────────────────────────────────────────────────────

    def __init__(self) -> None:
        super().__init__(
            strategy_id="cluster1.trend_continuation",
            name="Trend Continuation",
            cluster="cluster1",
            description="Enters established trends on pullbacks to structure with multi-TF alignment",
        )
        self._parameters: Dict[str, Any] = {
            # ── EMA stack ──
            "ema_fast": 21,                    # Fast EMA period
            "ema_slow": 55,                    # Slow EMA period
            "ema_anchor": 100,                 # Anchor EMA (long-term direction)
            "ema_slope_bars": 5,               # Bars to measure EMA slope
            "ema_spacing_min_pct": 0.001,      # Min fast-slow spacing as % of price
            # ── ADX trend strength ──
            "adx_period": 14,                  # ADX calculation period
            "adx_trend_threshold": 22.0,       # ADX above this = trending
            "adx_strong_threshold": 35.0,      # ADX above this = strong trend bonus
            # ── Impulse leg ──
            "impulse_min_atr": 2.0,            # Min impulse size in ATR multiples
            "impulse_min_bars": 3,             # Min consecutive directional bars
            "impulse_lookback": 30,            # Bars to search for impulse leg
            "impulse_velocity_min": 0.3,       # Min ATR-per-bar velocity
            # ── Pullback structure ──
            "pullback_min_depth": 0.30,        # Min Fib retracement depth
            "pullback_max_depth": 0.65,        # Max Fib retracement depth (beyond = reversal)
            "pullback_max_bars": 20,           # Max bars in pullback before stale
            "pullback_time_ratio_max": 1.5,    # Max pullback_bars / impulse_bars ratio
            "fib_zone_tolerance": 0.03,        # Tolerance around Fib levels (38.2, 50, 61.8)
            # ── Volume ──
            "volume_sma_period": 20,           # Period for volume baseline
            "volume_decrease_min_pct": 0.15,   # Min volume decrease during pullback
            "volume_entry_surge_mult": 1.3,    # Entry bar volume > this x pullback avg
            "obv_enabled": True,               # Check OBV direction alignment
            # ── MACD + Momentum ──
            "macd_fast": 12,                   # MACD fast period
            "macd_slow": 26,                   # MACD slow period
            "macd_signal": 9,                  # MACD signal period
            "rsi_period": 14,                  # RSI period
            "rsi_ob": 72,                      # RSI overbought (avoid long entry)
            "rsi_os": 28,                      # RSI oversold (avoid short entry)
            "stoch_k": 14,                     # Stochastic %K period
            "stoch_d": 3,                      # Stochastic %D period
            # ── Entry candle ──
            "entry_candle_min_body_pct": 0.40,  # Min body-to-range ratio
            "entry_candle_wick_max_pct": 0.35,  # Max adverse wick (upper for long, lower for short)
            # ── Entry / Exit ──
            "sl_atr_buffer": 0.5,              # ATR x this added below pullback low (SL)
            "atr_period": 14,                  # ATR calculation period
            "tp1_r": 1.5,                      # TP1 R-multiple
            "tp2_r": 2.5,                      # TP2 R-multiple
            "tp1_close_pct": 0.50,             # Close 50% at TP1
            "tp2_close_pct": 0.30,             # Close 30% at TP2
            "trailing_atr_mult": 2.0,          # Trail stop at 2x ATR (remaining 20%)
            # ── Confidence ──
            "min_confidence": 0.45,            # Min confidence to fire
            "loss_adj_confidence": 0.55,       # Raised threshold after 2+ losses
            # ── Rate limits ──
            "max_daily_signals": 3,            # Max signals per pair per day
            "cooldown_bars": 8,                # Bars between signals on same pair
            # ── Regime ──
            "regime_penalty": 0.08,            # Confidence penalty for non-trending regime
            "swing_lookback": 10,              # Swing detection lookback period
            # ── Historical tracking ──
            "auto_pause_losses": 4,            # Consecutive losses before auto-pause
            "hit_rate_adj_min_trades": 15,     # Min trades for pair-specific adjustment
            "hit_rate_adj_weight": 0.08,       # Weight of pair hit-rate adjustment
        }

        # ── Internal state ──
        self._last_signal_bar: Dict[str, int] = {}
        self._daily_signal_count: Dict[str, int] = {}
        self._daily_date: str = ""
        self._consecutive_losses: int = 0
        self._bar_count: Dict[str, int] = {}
        self._auto_paused: bool = False
        self._auto_pause_until: str = ""

        # ── Historical tracking ──
        self._pair_history: Dict[str, Dict[str, Any]] = {}
        # { pair: { total: N, wins: N, total_r: float, avg_confidence: float } }

        # ── Impulse tracking ──
        self._last_impulse: Dict[str, Dict[str, Any]] = {}
        # { pair: { direction, start_bar, end_bar, size_atr, bars, velocity } }

    # ─────────────────────────────────────────────────────────
    # HELPERS
    # ─────────────────────────────────────────────────────────

    def _safe(self, val: float, fallback: float = 0.0) -> float:
        """Return fallback if val is NaN or inf."""
        if math.isnan(val) or math.isinf(val):
            return fallback
        return val

    def _ema_slope(self, ema_vals: List[float], i: int, bars: int) -> float:
        """Calculate EMA slope over N bars as % change."""
        if i < bars:
            return 0.0
        prev = self._safe(ema_vals[i - bars])
        curr = self._safe(ema_vals[i])
        if prev <= 0:
            return 0.0
        return (curr - prev) / prev

    def _find_impulse_leg(self, closes: List[float], highs: List[float],
                          lows: List[float], atr_val: float, i: int,
                          direction: str, lookback: int) -> Optional[Dict[str, Any]]:
        """
        Search backward from index i for the most recent impulse leg.

        An impulse leg is a sequence of bars moving strongly in the trend
        direction, covering at least impulse_min_atr ATRs.
        Returns dict with start_idx, end_idx, size, bars, velocity or None.
        """
        p = self._parameters
        if atr_val <= 0 or i < lookback:
            return None

        best_impulse: Optional[Dict[str, Any]] = None
        search_start = max(0, i - lookback)

        # Walk backward to find the end of the last big move
        for end_idx in range(i - 1, search_start, -1):
            # Find how far back this impulse started
            start_idx = end_idx
            consecutive = 0
            for j in range(end_idx, search_start - 1, -1):
                if j == 0:
                    break
                if direction == "bullish":
                    if closes[j] > closes[j - 1]:
                        consecutive += 1
                        start_idx = j - 1
                    else:
                        break
                else:
                    if closes[j] < closes[j - 1]:
                        consecutive += 1
                        start_idx = j - 1
                    else:
                        break

            if consecutive < p["impulse_min_bars"]:
                continue

            # Measure impulse size
            if direction == "bullish":
                impulse_size = highs[end_idx] - lows[start_idx]
            else:
                impulse_size = highs[start_idx] - lows[end_idx]

            impulse_atr = impulse_size / atr_val if atr_val > 0 else 0
            impulse_bars = end_idx - start_idx
            velocity = impulse_atr / impulse_bars if impulse_bars > 0 else 0

            if impulse_atr >= p["impulse_min_atr"] and velocity >= p["impulse_velocity_min"]:
                best_impulse = {
                    "start_idx": start_idx,
                    "end_idx": end_idx,
                    "size": impulse_size,
                    "size_atr": round(impulse_atr, 2),
                    "bars": impulse_bars,
                    "velocity": round(velocity, 3),
                    "high": max(highs[start_idx:end_idx + 1]),
                    "low": min(lows[start_idx:end_idx + 1]),
                }
                break  # Take the most recent qualifying impulse

        return best_impulse

    def _check_pullback_structure(self, closes: List[float], highs: List[float],
                                  lows: List[float], swing_h: List[Optional[float]],
                                  swing_l: List[Optional[float]], impulse: Dict[str, Any],
                                  direction: str, i: int) -> Dict[str, Any]:
        """
        Validate pullback structure after an impulse leg.

        Checks:
          - Fibonacci retracement depth (ideal: 38.2% - 61.8%)
          - Whether pullback violated the last swing (structure broken)
          - Pullback duration vs impulse duration (time ratio)
          - Corrective vs impulsive character
        """
        p = self._parameters
        result = {
            "valid": False, "depth": 0.0, "fib_level": "none",
            "fib_confluence": False, "structure_intact": True,
            "pullback_bars": 0, "time_ratio": 0.0,
            "corrective": False, "score": 0.0,
        }

        imp_end = impulse["end_idx"]
        pullback_bars = i - imp_end
        result["pullback_bars"] = pullback_bars

        if pullback_bars <= 0 or pullback_bars > p["pullback_max_bars"]:
            return result

        # Time ratio check
        if impulse["bars"] > 0:
            result["time_ratio"] = pullback_bars / impulse["bars"]
        if result["time_ratio"] > p["pullback_time_ratio_max"]:
            return result

        # Calculate Fibonacci depth
        if direction == "bullish":
            imp_high = impulse["high"]
            imp_low = impulse["low"]
            rng = imp_high - imp_low
            if rng <= 0:
                return result
            depth = (imp_high - closes[i]) / rng
            # Check structure: price must not have broken below impulse low
            pullback_low = min(lows[imp_end:i + 1])
            result["structure_intact"] = pullback_low > imp_low
        else:
            imp_high = impulse["high"]
            imp_low = impulse["low"]
            rng = imp_high - imp_low
            if rng <= 0:
                return result
            depth = (closes[i] - imp_low) / rng
            # Check structure: price must not have broken above impulse high
            pullback_high = max(highs[imp_end:i + 1])
            result["structure_intact"] = pullback_high < imp_high

        result["depth"] = round(depth, 4)

        # Fibonacci level confluence
        for fib_val, fib_name in [(0.382, "38.2%"), (0.5, "50.0%"), (0.618, "61.8%")]:
            if abs(depth - fib_val) < p["fib_zone_tolerance"]:
                result["fib_level"] = fib_name
                result["fib_confluence"] = True
                break

        # Depth in valid range?
        in_range = p["pullback_min_depth"] <= depth <= p["pullback_max_depth"]

        # Check if pullback is corrective (fewer directional bars than impulse)
        if pullback_bars >= 3:
            counter_bars = 0
            for j in range(imp_end + 1, i + 1):
                if direction == "bullish" and closes[j] < closes[j - 1]:
                    counter_bars += 1
                elif direction == "bearish" and closes[j] > closes[j - 1]:
                    counter_bars += 1
            corrective_ratio = counter_bars / pullback_bars if pullback_bars > 0 else 0
            result["corrective"] = corrective_ratio > 0.5

        # Score the pullback
        score = 0.0
        if in_range and result["structure_intact"]:
            result["valid"] = True
            score += 0.10  # Base: valid pullback
            if result["fib_confluence"]:
                score += 0.08  # Fib level confluence
            if result["corrective"]:
                score += 0.04  # Corrective character (healthy)
            if result["time_ratio"] < 0.8:
                score += 0.03  # Quick pullback (strong trend)
            # Ideal depth bonus (50% retracement is golden)
            if 0.45 <= depth <= 0.55:
                score += 0.05
            elif 0.35 <= depth <= 0.65:
                score += 0.02
        elif in_range and not result["structure_intact"]:
            # Broken structure but in range: reduced score
            result["valid"] = True
            score += 0.04

        result["score"] = round(min(0.30, score), 4)
        return result

    def _get_pair_hit_rate_adj(self, pair: str) -> float:
        """
        Return a confidence adjustment based on historical hit rate for this pair.

        Positive adjustment for above-average hit rates, negative for below.
        Returns 0.0 if insufficient data.
        """
        p = self._parameters
        hist = self._pair_history.get(pair)
        if not hist or hist["total"] < p["hit_rate_adj_min_trades"]:
            return 0.0
        hit_rate = hist["wins"] / hist["total"]
        baseline = 0.50  # Expected 50% hit rate
        adj = (hit_rate - baseline) * p["hit_rate_adj_weight"]
        return round(max(-0.06, min(0.06, adj)), 4)

    # ─────────────────────────────────────────────────────────
    # SIGNAL GENERATION
    # ─────────────────────────────────────────────────────────

    def generate_signal(self, data: MarketData) -> Optional[Signal]:
        """
        Main signal generation with 8 confirmation layers.

        Returns a Signal with named confidence components and detailed
        reasoning sentences, or None if any gate fails.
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
            self._daily_signal_count.clear()
            # Check auto-pause expiry
            if self._auto_paused and self._auto_pause_until <= today:
                self._auto_paused = False
                logger.info(f"[TrendCont] Auto-pause expired for {pair}")

        if self._auto_paused:
            return None
        if bar_idx - self._last_signal_bar.get(pair, -999) < self._parameters["cooldown_bars"]:
            return None
        if self._daily_signal_count.get(pair, 0) >= self._parameters["max_daily_signals"]:
            return None

        p = self._parameters
        closes = data.closes
        highs = data.highs
        lows = data.lows
        volumes = data.volumes
        opens = list(data.opens) if data.opens else closes
        i = n - 1

        # ── Pre-compute indicators ──
        ema_f = ind.ema(closes, p["ema_fast"])
        ema_s = ind.ema(closes, p["ema_slow"])
        ema_a = ind.ema(closes, p["ema_anchor"])
        atr_vals = ind.atr(highs, lows, closes, p["atr_period"])
        adx_vals, plus_di, minus_di = ind.adx(highs, lows, closes, p["adx_period"])
        macd_line, macd_sig, macd_hist = ind.macd(closes, p["macd_fast"], p["macd_slow"], p["macd_signal"])
        rsi_vals = ind.rsi(closes, p["rsi_period"])
        stoch_k, stoch_d = ind.stochastic(highs, lows, closes, p["stoch_k"], p["stoch_d"])
        obv_vals = ind.obv(closes, volumes)
        swing_h = ind.swing_highs(highs, lookback=p["swing_lookback"])
        swing_l = ind.swing_lows(lows, lookback=p["swing_lookback"])
        bb_upper, bb_mid, bb_lower = ind.bollinger(closes, 20, 2.0)
        kelt_upper, kelt_mid, kelt_lower = ind.keltner(highs, lows, closes, 20, 14, 2.0)
        vwap_vals = ind.vwap(highs, lows, closes, volumes)
        vol_spikes = ind.volume_spike(volumes, p["volume_sma_period"], 2.0)
        vol_dryup = ind.volume_dryup(volumes, p["volume_sma_period"], 0.5)

        # Safe value extraction
        cur_atr = self._safe(atr_vals[i], closes[i] * 0.005)
        cur_adx = self._safe(adx_vals[i], 0.0)
        cur_pdi = self._safe(plus_di[i], 0.0)
        cur_mdi = self._safe(minus_di[i], 0.0)
        ef = self._safe(ema_f[i])
        es = self._safe(ema_s[i])
        ea = self._safe(ema_a[i])
        cur_rsi = self._safe(rsi_vals[i], 50.0)
        cur_macd_h = self._safe(macd_hist[i], 0.0)
        cur_stoch_k = self._safe(stoch_k[i], 50.0)
        cur_stoch_d = self._safe(stoch_d[i], 50.0)

        if cur_atr <= 0 or ef <= 0 or es <= 0:
            return None

        # ═════════════════════════════════════════════════════
        # LAYER 1: ADX TREND STRENGTH + MULTI-TF EMA ALIGNMENT
        # ═════════════════════════════════════════════════════

        # Determine primary trend direction from EMA stack
        bullish_stack = ef > es > ea if ea > 0 else ef > es
        bearish_stack = ef < es < ea if ea > 0 else ef < es

        if not bullish_stack and not bearish_stack:
            # EMAs not stacked = no clear trend
            return None

        trend_dir = "bullish" if bullish_stack else "bearish"

        # ADX confirms trend strength
        adx_trending = cur_adx >= p["adx_trend_threshold"]
        adx_strong = cur_adx >= p["adx_strong_threshold"]

        # DI alignment: +DI > -DI for bullish, vice versa
        di_aligned = (cur_pdi > cur_mdi) if trend_dir == "bullish" else (cur_mdi > cur_pdi)

        # EMA slopes (all should confirm direction)
        slope_fast = self._ema_slope(ema_f, i, p["ema_slope_bars"])
        slope_slow = self._ema_slope(ema_s, i, p["ema_slope_bars"])
        slope_anchor = self._ema_slope(ema_a, i, min(p["ema_slope_bars"] * 2, 10))

        if trend_dir == "bullish":
            slope_confirms = slope_fast > 0 and slope_slow > 0
            anchor_confirms = slope_anchor >= 0 if ea > 0 else True
        else:
            slope_confirms = slope_fast < 0 and slope_slow < 0
            anchor_confirms = slope_anchor <= 0 if ea > 0 else True

        # EMA spacing (fast-slow distance as fraction of price)
        ema_spacing = abs(ef - es) / closes[i] if closes[i] > 0 else 0
        spacing_sufficient = ema_spacing >= p["ema_spacing_min_pct"]

        # Higher timeframe alignment from data.extra
        htf_trend = data.extra.get("htf_trend", "")
        htf_aligned = htf_trend == trend_dir if htf_trend else True

        # Score layer 1
        l1_score = 0.0
        l1_notes = []

        if adx_trending and di_aligned and slope_confirms:
            l1_score = 0.18
            l1_notes.append(f"ADX {cur_adx:.1f} confirms trending")
            if adx_strong:
                l1_score = 0.22
                l1_notes.append(f"strong trend (ADX > {p['adx_strong_threshold']})")
        elif adx_trending and slope_confirms:
            l1_score = 0.14
            l1_notes.append(f"ADX {cur_adx:.1f} trending but DI not aligned")
        elif slope_confirms:
            l1_score = 0.08
            l1_notes.append(f"EMA slopes confirm but ADX weak at {cur_adx:.1f}")
        else:
            # No trend confirmation at all
            return None

        if htf_aligned and htf_trend:
            l1_score += 0.04
            l1_notes.append("HTF trend aligned")
        if anchor_confirms and ea > 0:
            l1_score += 0.02
            l1_notes.append(f"EMA {p['ema_anchor']} anchor confirms")
        if spacing_sufficient:
            l1_score += 0.02
            l1_notes.append(f"EMA spacing {ema_spacing*100:.2f}% adequate")

        l1_score = round(min(0.30, l1_score), 4)

        # Gate: minimum L1 score
        if l1_score < 0.10:
            return None

        # ═════════════════════════════════════════════════════
        # LAYER 2: IMPULSE-LEG QUALITY
        # ═════════════════════════════════════════════════════

        impulse = self._find_impulse_leg(
            closes, highs, lows, cur_atr, i, trend_dir, p["impulse_lookback"]
        )

        l2_score = 0.0
        l2_notes = []

        if impulse is None:
            # No qualifying impulse found: still allow trade but reduced score
            l2_score = 0.02
            l2_notes.append(f"No clear impulse leg in last {p['impulse_lookback']} bars")
        else:
            self._last_impulse[pair] = impulse
            l2_score = 0.08  # Base: qualifying impulse exists
            l2_notes.append(
                f"Impulse: {impulse['size_atr']} ATR over {impulse['bars']} bars "
                f"(velocity {impulse['velocity']} ATR/bar)"
            )

            # Size bonus
            if impulse["size_atr"] >= 4.0:
                l2_score += 0.06
                l2_notes.append("Large impulse (4+ ATR)")
            elif impulse["size_atr"] >= 3.0:
                l2_score += 0.04
                l2_notes.append("Strong impulse (3+ ATR)")
            elif impulse["size_atr"] >= 2.0:
                l2_score += 0.02

            # Velocity bonus
            if impulse["velocity"] >= 0.6:
                l2_score += 0.03
                l2_notes.append(f"High velocity ({impulse['velocity']})")
            elif impulse["velocity"] >= 0.4:
                l2_score += 0.01

            # Bar count bonus (more consecutive = stronger)
            if impulse["bars"] >= 7:
                l2_score += 0.02
            elif impulse["bars"] >= 5:
                l2_score += 0.01

        l2_score = round(min(0.20, l2_score), 4)

        # ═════════════════════════════════════════════════════
        # LAYER 3: PULLBACK STRUCTURE VALIDATION
        # ═════════════════════════════════════════════════════

        l3_score = 0.0
        l3_notes = []
        pullback_info = None

        if impulse is not None:
            pullback_info = self._check_pullback_structure(
                closes, highs, lows, swing_h, swing_l, impulse, trend_dir, i
            )
            l3_score = pullback_info["score"]

            if pullback_info["valid"]:
                l3_notes.append(
                    f"Pullback depth {pullback_info['depth']*100:.1f}% "
                    f"over {pullback_info['pullback_bars']} bars"
                )
                if pullback_info["fib_confluence"]:
                    l3_notes.append(f"Fib {pullback_info['fib_level']} confluence")
                if pullback_info["structure_intact"]:
                    l3_notes.append("Swing structure intact")
                else:
                    l3_notes.append("WARNING: swing structure broken (reduced score)")
                if pullback_info["corrective"]:
                    l3_notes.append("Corrective pullback character (healthy)")
                l3_notes.append(f"Time ratio: {pullback_info['time_ratio']:.2f}")
            else:
                l3_notes.append("Pullback structure invalid")
        else:
            # No impulse: check EMA zone proximity instead
            in_ema_zone = min(ef, es) <= closes[i] <= max(ef, es)
            near_zone = False
            if not in_ema_zone:
                zone_top = max(ef, es) + cur_atr * 0.3
                zone_bottom = min(ef, es) - cur_atr * 0.3
                near_zone = zone_bottom <= closes[i] <= zone_top
            if in_ema_zone:
                l3_score = 0.10
                l3_notes.append("Price inside EMA zone (no impulse reference)")
            elif near_zone:
                l3_score = 0.06
                l3_notes.append("Price near EMA zone (no impulse reference)")
            else:
                return None  # Price not near any structure

            # Fibonacci levels from swing points
            recent_sh = [v for v in swing_h[max(0, i - 40):i] if v is not None]
            recent_sl = [v for v in swing_l[max(0, i - 40):i] if v is not None]
            if recent_sh and recent_sl:
                sh_val = max(recent_sh)
                sl_val = min(recent_sl)
                if sh_val > sl_val:
                    fibs = ind.fibonacci_levels(sh_val, sl_val)
                    for fib_key, fib_price in fibs.items():
                        if abs(closes[i] - fib_price) / closes[i] < 0.003:
                            l3_score += 0.04
                            l3_notes.append(f"Near Fib {fib_key} level at {fib_price:.4f}")
                            break

        l3_score = round(min(0.30, l3_score), 4)

        # Gate: need at least some pullback structure
        if l3_score < 0.04:
            return None

        # ═════════════════════════════════════════════════════
        # LAYER 4: VOLUME PROFILE
        # ═════════════════════════════════════════════════════

        l4_score = 0.0
        l4_notes = []

        if i >= 12 and len(volumes) > i:
            # Volume during pullback vs impulse
            pb_start = impulse["end_idx"] if impulse else max(0, i - 10)
            pb_start = max(0, min(pb_start, i - 2))
            imp_start = impulse["start_idx"] if impulse else max(0, i - 20)
            imp_start = max(0, min(imp_start, pb_start - 2))

            # Average volume during impulse
            imp_vol_slice = volumes[imp_start:pb_start + 1]
            imp_vol_avg = sum(imp_vol_slice) / len(imp_vol_slice) if imp_vol_slice else 1

            # Average volume during pullback
            pb_vol_slice = volumes[pb_start:i]
            pb_vol_avg = sum(pb_vol_slice) / len(pb_vol_slice) if pb_vol_slice else 1

            # Volume decrease during pullback (healthy)
            if imp_vol_avg > 0:
                vol_decrease = 1 - (pb_vol_avg / imp_vol_avg)
                if vol_decrease >= p["volume_decrease_min_pct"]:
                    l4_score += 0.08
                    l4_notes.append(
                        f"Volume decreased {vol_decrease*100:.1f}% during pullback "
                        f"(impulse avg {imp_vol_avg:.0f} vs pullback avg {pb_vol_avg:.0f})"
                    )
                elif vol_decrease > 0:
                    l4_score += 0.04
                    l4_notes.append(f"Mild volume decrease: {vol_decrease*100:.1f}%")
                else:
                    l4_notes.append("Volume did NOT decrease during pullback")

            # Entry bar volume surge
            if pb_vol_avg > 0 and volumes[i] > pb_vol_avg * p["volume_entry_surge_mult"]:
                surge_ratio = volumes[i] / pb_vol_avg
                l4_score += 0.06
                l4_notes.append(
                    f"Entry volume surge: {surge_ratio:.1f}x pullback average"
                )
            elif vol_spikes[i]:
                l4_score += 0.04
                l4_notes.append("Volume spike on entry bar")

            # Volume dry-up at pullback termination (good sign)
            if i >= 2 and vol_dryup[i - 1]:
                l4_score += 0.03
                l4_notes.append("Volume dry-up at pullback low — potential exhaustion")

            # OBV direction alignment
            if p["obv_enabled"] and i >= 5:
                obv_slope = obv_vals[i] - obv_vals[i - 5]
                obv_aligned = (obv_slope > 0 and trend_dir == "bullish") or \
                              (obv_slope < 0 and trend_dir == "bearish")
                if obv_aligned:
                    l4_score += 0.03
                    l4_notes.append("OBV confirms trend direction")
                else:
                    l4_score -= 0.02
                    l4_notes.append("OBV diverging from trend — caution")
        else:
            l4_notes.append("Insufficient volume data")

        l4_score = round(max(0.0, min(0.20, l4_score)), 4)

        # ═════════════════════════════════════════════════════
        # LAYER 5: MACD + MOMENTUM CONFIRMATION
        # ═════════════════════════════════════════════════════

        l5_score = 0.0
        l5_notes = []

        # MACD histogram turning in trend direction
        macd_turning = False
        if i >= 3:
            prev_hist_1 = self._safe(macd_hist[i - 1])
            prev_hist_2 = self._safe(macd_hist[i - 2])
            prev_hist_3 = self._safe(macd_hist[i - 3])

            if trend_dir == "bullish":
                # Histogram was declining (pullback) now turning up
                declining = prev_hist_3 > prev_hist_2 > prev_hist_1 or prev_hist_2 > prev_hist_1
                turning_up = cur_macd_h > prev_hist_1
                macd_turning = declining and turning_up
                # MACD line above signal = bullish
                macd_line_val = self._safe(macd_line[i])
                macd_sig_val = self._safe(macd_sig[i])
                macd_bullish_pos = macd_line_val > macd_sig_val
            else:
                # Histogram was rising (pullback) now turning down
                rising = prev_hist_3 < prev_hist_2 < prev_hist_1 or prev_hist_2 < prev_hist_1
                turning_down = cur_macd_h < prev_hist_1
                macd_turning = rising and turning_down
                macd_line_val = self._safe(macd_line[i])
                macd_sig_val = self._safe(macd_sig[i])
                macd_bullish_pos = macd_line_val < macd_sig_val

            if macd_turning:
                l5_score += 0.10
                l5_notes.append(
                    f"MACD histogram turning {'up' if trend_dir == 'bullish' else 'down'} "
                    f"(current {cur_macd_h:.4f}, prev {prev_hist_1:.4f})"
                )
            elif macd_bullish_pos:
                l5_score += 0.04
                l5_notes.append("MACD line in trend direction but histogram not turning")
            else:
                l5_notes.append("MACD not confirming")

        # RSI zone check
        rsi_ok = True
        if trend_dir == "bullish" and cur_rsi > p["rsi_ob"]:
            l5_score -= 0.04
            rsi_ok = False
            l5_notes.append(f"RSI overbought at {cur_rsi:.1f} — avoid fresh longs")
        elif trend_dir == "bearish" and cur_rsi < p["rsi_os"]:
            l5_score -= 0.04
            rsi_ok = False
            l5_notes.append(f"RSI oversold at {cur_rsi:.1f} — avoid fresh shorts")
        elif (trend_dir == "bullish" and 40 <= cur_rsi <= 60) or \
             (trend_dir == "bearish" and 40 <= cur_rsi <= 60):
            l5_score += 0.04
            l5_notes.append(f"RSI at {cur_rsi:.1f} — ideal pullback zone")
        else:
            l5_score += 0.02
            l5_notes.append(f"RSI at {cur_rsi:.1f}")

        # Stochastic hook (turning from pullback extreme)
        stoch_hook = False
        if i >= 2:
            prev_k = self._safe(stoch_k[i - 1], 50)
            if trend_dir == "bullish" and prev_k < 30 and cur_stoch_k > prev_k:
                stoch_hook = True
                l5_score += 0.04
                l5_notes.append(
                    f"Stochastic hook up from {prev_k:.1f} to {cur_stoch_k:.1f}"
                )
            elif trend_dir == "bearish" and prev_k > 70 and cur_stoch_k < prev_k:
                stoch_hook = True
                l5_score += 0.04
                l5_notes.append(
                    f"Stochastic hook down from {prev_k:.1f} to {cur_stoch_k:.1f}"
                )

        l5_score = round(max(0.0, min(0.20, l5_score)), 4)

        # ═════════════════════════════════════════════════════
        # LAYER 6: ENTRY TRIGGER CANDLE
        # ═════════════════════════════════════════════════════

        l6_score = 0.0
        l6_notes = []
        trigger_type = "none"

        # Engulfing pattern
        engulf = ind.is_engulfing(opens, closes, highs, lows, i)
        pin = ind.is_pin_bar(opens, closes, highs, lows, i, wick_ratio=2.0)
        body_pct = ind.candle_body_pct(opens, closes, highs, lows, i)

        if trend_dir == "bullish":
            adverse_wick = ind.upper_wick_pct(opens, closes, highs, lows, i)
        else:
            adverse_wick = ind.lower_wick_pct(opens, closes, highs, lows, i)

        expected = "bullish" if trend_dir == "bullish" else "bearish"

        # Check engulfing first (strongest trigger)
        if engulf in (f"{expected}_engulfing", expected, f"{expected}"):
            if body_pct >= p["entry_candle_min_body_pct"]:
                l6_score = 0.18
                trigger_type = f"{expected}_engulfing"
                l6_notes.append(
                    f"{expected.title()} engulfing with {body_pct*100:.1f}% body "
                    f"(min {p['entry_candle_min_body_pct']*100:.0f}%)"
                )
            else:
                l6_score = 0.10
                trigger_type = f"weak_{expected}_engulfing"
                l6_notes.append(
                    f"Engulfing but weak body at {body_pct*100:.1f}%"
                )

        # Pin bar (second strongest)
        if l6_score < 0.12 and pin == expected:
            l6_score = 0.14
            trigger_type = f"{expected}_pin_bar"
            rejection_wick = ind.lower_wick_pct(opens, closes, highs, lows, i) if expected == "bullish" \
                else ind.upper_wick_pct(opens, closes, highs, lows, i)
            l6_notes.append(
                f"{expected.title()} pin bar with {rejection_wick*100:.1f}% rejection wick"
            )

        # Strong directional close (weakest trigger)
        if l6_score == 0:
            bullish_close = closes[i] > opens[i] and trend_dir == "bullish"
            bearish_close = closes[i] < opens[i] and trend_dir == "bearish"
            if (bullish_close or bearish_close) and body_pct >= p["entry_candle_min_body_pct"]:
                l6_score = 0.08
                trigger_type = f"{expected}_body"
                l6_notes.append(
                    f"Strong {expected} close with {body_pct*100:.1f}% body"
                )
            else:
                # No valid trigger candle
                return None

        # Adverse wick penalty
        if adverse_wick > p["entry_candle_wick_max_pct"]:
            penalty = min(0.06, (adverse_wick - p["entry_candle_wick_max_pct"]) * 0.2)
            l6_score -= penalty
            l6_notes.append(
                f"Adverse wick {adverse_wick*100:.1f}% exceeds {p['entry_candle_wick_max_pct']*100:.0f}% max — "
                f"penalty {penalty:.3f}"
            )

        l6_score = round(max(0.0, min(0.20, l6_score)), 4)

        # Gate: must have some trigger
        if l6_score < 0.04:
            return None

        # ═════════════════════════════════════════════════════
        # LAYER 7: EMA CONVERGENCE / DIVERGENCE
        # ═════════════════════════════════════════════════════

        l7_score = 0.0
        l7_notes = []

        # EMA spacing trend (expanding = strong trend, contracting = weakening)
        if i >= 10:
            spacing_now = abs(ef - es)
            spacing_prev = abs(self._safe(ema_f[i - 5]) - self._safe(ema_s[i - 5]))
            spacing_old = abs(self._safe(ema_f[i - 10]) - self._safe(ema_s[i - 10]))

            if spacing_prev > 0 and spacing_old > 0:
                # After impulse: spacing expanded. During pullback: may contract.
                # Ideal: spacing was expanding during impulse, contracting during pullback,
                # now starting to expand again on entry.
                contracting_during_pb = spacing_now < spacing_prev
                was_expanding = spacing_prev > spacing_old

                if was_expanding and contracting_during_pb:
                    l7_score = 0.06
                    l7_notes.append(
                        f"EMAs expanded then contracted — healthy pullback "
                        f"(now {spacing_now:.4f}, was {spacing_prev:.4f})"
                    )
                elif was_expanding and not contracting_during_pb:
                    l7_score = 0.08
                    l7_notes.append("EMAs still expanding — very strong trend")
                elif not was_expanding and not contracting_during_pb:
                    l7_score = 0.03
                    l7_notes.append("EMAs flat — weak trend momentum")
                else:
                    l7_score = 0.04
                    l7_notes.append("EMAs contracting after contraction — watch for reversal")

        # All EMA slopes aligned
        all_slopes_aligned = slope_confirms and anchor_confirms
        if all_slopes_aligned:
            l7_score += 0.03
            l7_notes.append("All EMA slopes aligned in trend direction")

        # EMA stacking order quality
        if trend_dir == "bullish" and ef > es and es > ea and ea > 0:
            l7_score += 0.02
            l7_notes.append(f"Perfect bullish stack: EMA{p['ema_fast']} > EMA{p['ema_slow']} > EMA{p['ema_anchor']}")
        elif trend_dir == "bearish" and ef < es and es < ea and ea > 0:
            l7_score += 0.02
            l7_notes.append(f"Perfect bearish stack: EMA{p['ema_fast']} < EMA{p['ema_slow']} < EMA{p['ema_anchor']}")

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
                l8_score += 0.06
                session_name = "london_ny_overlap"
            elif ind.is_london_session(ts):
                l8_score += 0.04
                session_name = "london"
            elif ind.is_ny_session(ts):
                l8_score += 0.04
                session_name = "new_york"
            elif ind.is_asia_session(ts):
                l8_score += 0.02
                session_name = "asia"
            else:
                l8_score += 0.01
            l8_notes.append(f"Session: {session_name.replace('_', ' ').title()}")

            # Day of week (Mon-Thu preferred for forex)
            dow = ind.day_of_week(ts)
            if dow <= 3:  # Mon-Thu
                l8_score += 0.01
            elif dow == 4:  # Friday
                l8_score -= 0.01
                l8_notes.append("Friday — reduced confidence for trend trades")
        else:
            l8_score += 0.02

        # Regime filter
        regime_name = str(data.extra.get("regime", "UNKNOWN"))
        if hasattr(data.extra.get("regime"), "value"):
            regime_name = data.extra["regime"].value

        if (trend_dir == "bullish" and regime_name == "TRENDING_UP") or \
           (trend_dir == "bearish" and regime_name == "TRENDING_DOWN"):
            l8_score += 0.06
            l8_notes.append(f"Regime {regime_name} — perfectly aligned")
        elif regime_name in ("TRENDING_UP", "TRENDING_DOWN"):
            l8_score += 0.02
            l8_notes.append(f"Regime {regime_name} — trending but opposite direction")
        elif regime_name == "RANGING":
            l8_score -= p["regime_penalty"]
            l8_notes.append(f"Regime RANGING — penalty {p['regime_penalty']}")
        elif regime_name == "VOLATILE":
            l8_score -= p["regime_penalty"] * 0.5
            l8_notes.append("Regime VOLATILE — mild penalty")
        else:
            l8_notes.append(f"Regime: {regime_name}")

        # Bollinger Band position context
        bb_pos = self._safe(bb_upper[i]) - self._safe(bb_lower[i])
        if bb_pos > 0 and not math.isnan(bb_upper[i]):
            price_bb_pos = (closes[i] - self._safe(bb_lower[i])) / bb_pos
            if trend_dir == "bullish" and 0.3 <= price_bb_pos <= 0.7:
                l8_score += 0.02
                l8_notes.append(f"BB position {price_bb_pos:.2f} — mid-band pullback zone")
            elif trend_dir == "bearish" and 0.3 <= price_bb_pos <= 0.7:
                l8_score += 0.02
                l8_notes.append(f"BB position {price_bb_pos:.2f} — mid-band pullback zone")

        # VWAP alignment
        cur_vwap = self._safe(vwap_vals[i])
        if cur_vwap > 0:
            vwap_aligned = (trend_dir == "bullish" and closes[i] >= cur_vwap) or \
                           (trend_dir == "bearish" and closes[i] <= cur_vwap)
            if vwap_aligned:
                l8_score += 0.01
                l8_notes.append("Price on correct side of VWAP")

        # Keltner channel: price should be within channel for pullback
        kelt_u = self._safe(kelt_upper[i])
        kelt_l = self._safe(kelt_lower[i])
        if kelt_u > 0 and kelt_l > 0:
            if kelt_l <= closes[i] <= kelt_u:
                l8_score += 0.01
                l8_notes.append("Inside Keltner channel — normal range")

        l8_score = round(max(-0.05, min(0.15, l8_score)), 4)

        # ═════════════════════════════════════════════════════
        # CONFIDENCE AGGREGATION
        # ═════════════════════════════════════════════════════

        # Historical pair adjustment
        pair_adj = self._get_pair_hit_rate_adj(pair)

        cc = {
            "trend_alignment": l1_score,
            "impulse_quality": l2_score,
            "pullback_structure": l3_score,
            "volume_profile": l4_score,
            "macd_momentum": l5_score,
            "entry_trigger": l6_score,
            "ema_convergence": l7_score,
            "session_regime": l8_score,
        }
        raw_confidence = sum(cc.values())

        # Apply pair-specific adjustment
        if pair_adj != 0:
            cc["pair_history_adj"] = pair_adj

        confidence = min(1.0, max(0.0, raw_confidence + pair_adj))

        # Threshold check (raised after consecutive losses)
        threshold = p["loss_adj_confidence"] if self._consecutive_losses >= 2 else p["min_confidence"]
        if confidence < threshold:
            return None

        # ═════════════════════════════════════════════════════
        # ENTRY / EXIT CALCULATION
        # ═════════════════════════════════════════════════════

        direction = Direction.LONG if trend_dir == "bullish" else Direction.SHORT
        entry = closes[i]

        if direction == Direction.LONG:
            # SL below recent pullback low + ATR buffer
            pb_scan_start = impulse["end_idx"] if impulse else max(0, i - 12)
            pb_scan_start = max(0, pb_scan_start)
            pb_lows = lows[pb_scan_start:i + 1]
            if not pb_lows:
                return None
            pb_low = min(pb_lows)
            sl = pb_low - cur_atr * p["sl_atr_buffer"]
            sl_dist = entry - sl
        else:
            # SL above recent pullback high + ATR buffer
            pb_scan_start = impulse["end_idx"] if impulse else max(0, i - 12)
            pb_scan_start = max(0, pb_scan_start)
            pb_highs = highs[pb_scan_start:i + 1]
            if not pb_highs:
                return None
            pb_high = max(pb_highs)
            sl = pb_high + cur_atr * p["sl_atr_buffer"]
            sl_dist = sl - entry

        if sl_dist <= 0:
            return None

        # Sanity: SL distance shouldn't be more than 5 ATR
        if sl_dist > cur_atr * 5:
            sl = entry - cur_atr * 2.5 if direction == Direction.LONG else entry + cur_atr * 2.5
            sl_dist = abs(entry - sl)
            if sl_dist <= 0:
                return None

        tp1 = entry + sl_dist * p["tp1_r"] if direction == Direction.LONG else entry - sl_dist * p["tp1_r"]
        tp2 = entry + sl_dist * p["tp2_r"] if direction == Direction.LONG else entry - sl_dist * p["tp2_r"]
        tp = tp1  # Primary TP for signal

        # R:R check
        rr = sl_dist * p["tp1_r"] / sl_dist if sl_dist > 0 else 0
        if rr < 1.0:
            return None

        # ═════════════════════════════════════════════════════
        # REASONING (detailed sentences with specific values)
        # ═════════════════════════════════════════════════════

        # Build primary trigger sentence
        primary_parts = [f"Trend continuation {trigger_type.replace('_', ' ')}"]
        primary_parts.append(f"in {'uptrend' if trend_dir == 'bullish' else 'downtrend'}")
        if impulse:
            primary_parts.append(f"after {impulse['size_atr']} ATR impulse")
        if pullback_info and pullback_info["valid"]:
            primary_parts.append(f"with {pullback_info['depth']*100:.1f}% pullback")
            if pullback_info["fib_confluence"]:
                primary_parts.append(f"at Fib {pullback_info['fib_level']}")

        reasoning = {
            "primary_trigger": " ".join(primary_parts),
            "L1_trend": f"ADX {cur_adx:.1f}, +DI {cur_pdi:.1f} -DI {cur_mdi:.1f}. "
                        f"EMA {p['ema_fast']}/{p['ema_slow']}/{p['ema_anchor']} "
                        f"{'perfect stack' if l1_score >= 0.22 else 'stacked'}. "
                        f"Slopes: fast {slope_fast*100:.2f}%, slow {slope_slow*100:.2f}%. "
                        + ("; ".join(l1_notes) if l1_notes else ""),
            "L2_impulse": "; ".join(l2_notes) if l2_notes else "No impulse data",
            "L3_pullback": "; ".join(l3_notes) if l3_notes else "No pullback data",
            "L4_volume": "; ".join(l4_notes) if l4_notes else "No volume analysis",
            "L5_momentum": "; ".join(l5_notes) if l5_notes else "No momentum data",
            "L6_trigger": "; ".join(l6_notes) if l6_notes else trigger_type,
            "L7_ema_conv": "; ".join(l7_notes) if l7_notes else "No EMA convergence data",
            "L8_context": "; ".join(l8_notes) if l8_notes else session_name,
            "exit_plan": (
                f"SL at {sl:.5f} ({sl_dist/cur_atr:.1f} ATR below entry). "
                f"TP1 at {tp1:.5f} ({p['tp1_r']}R, close {p['tp1_close_pct']*100:.0f}%). "
                f"TP2 at {tp2:.5f} ({p['tp2_r']}R, close {p['tp2_close_pct']*100:.0f}%). "
                f"Trail remaining {100 - p['tp1_close_pct']*100 - p['tp2_close_pct']*100:.0f}% "
                f"at {p['trailing_atr_mult']}x ATR."
            ),
            "risk_reward": f"R:R = 1:{p['tp1_r']} (TP1), 1:{p['tp2_r']} (TP2). SL distance: {sl_dist:.5f} ({sl_dist/cur_atr:.1f} ATR)",
            "confidence_breakdown": cc,
        }

        if pair_adj != 0:
            hist = self._pair_history.get(pair, {})
            reasoning["pair_history"] = (
                f"Pair adjustment: {pair_adj:+.4f} based on "
                f"{hist.get('wins', 0)}/{hist.get('total', 0)} wins "
                f"({hist.get('wins', 0)/max(1, hist.get('total', 1))*100:.0f}% hit rate)"
            )

        # ── Bookkeeping ──
        self._last_signal_bar[pair] = bar_idx
        self._daily_signal_count[pair] = self._daily_signal_count.get(pair, 0) + 1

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
    # PARAMETER SPACE (25+ tunable parameters)
    # ─────────────────────────────────────────────────────────

    def get_parameter_space(self) -> Dict[str, ParameterRange]:
        p = self._parameters
        return {k: ParameterRange(k, *v) for k, v in {
            # EMA stack
            "ema_fast": (8, 30, 1, p["ema_fast"], "int", "Fast EMA period"),
            "ema_slow": (40, 100, 5, p["ema_slow"], "int", "Slow EMA period"),
            "ema_anchor": (80, 200, 10, p["ema_anchor"], "int", "Anchor EMA period"),
            "ema_slope_bars": (3, 10, 1, p["ema_slope_bars"], "int", "EMA slope measurement bars"),
            "ema_spacing_min_pct": (0.0005, 0.003, 0.0005, p["ema_spacing_min_pct"], "float", "Min EMA spacing as % of price"),
            # ADX
            "adx_period": (10, 20, 2, p["adx_period"], "int", "ADX period"),
            "adx_trend_threshold": (18.0, 30.0, 2.0, p["adx_trend_threshold"], "float", "ADX trending threshold"),
            "adx_strong_threshold": (30.0, 45.0, 5.0, p["adx_strong_threshold"], "float", "ADX strong trend threshold"),
            # Impulse
            "impulse_min_atr": (1.5, 4.0, 0.5, p["impulse_min_atr"], "float", "Min impulse size in ATRs"),
            "impulse_min_bars": (2, 6, 1, p["impulse_min_bars"], "int", "Min consecutive impulse bars"),
            "impulse_lookback": (15, 50, 5, p["impulse_lookback"], "int", "Impulse search lookback"),
            "impulse_velocity_min": (0.15, 0.6, 0.05, p["impulse_velocity_min"], "float", "Min impulse velocity ATR/bar"),
            # Pullback
            "pullback_min_depth": (0.20, 0.45, 0.05, p["pullback_min_depth"], "float", "Min pullback Fib depth"),
            "pullback_max_depth": (0.60, 0.80, 0.05, p["pullback_max_depth"], "float", "Max pullback Fib depth"),
            "pullback_max_bars": (10, 30, 5, p["pullback_max_bars"], "int", "Max bars in pullback"),
            "pullback_time_ratio_max": (1.0, 2.5, 0.25, p["pullback_time_ratio_max"], "float", "Max pullback/impulse time ratio"),
            "fib_zone_tolerance": (0.01, 0.06, 0.01, p["fib_zone_tolerance"], "float", "Fib level tolerance"),
            # Volume
            "volume_sma_period": (10, 30, 5, p["volume_sma_period"], "int", "Volume SMA baseline period"),
            "volume_decrease_min_pct": (0.05, 0.30, 0.05, p["volume_decrease_min_pct"], "float", "Min pullback volume decrease %"),
            "volume_entry_surge_mult": (1.1, 2.0, 0.1, p["volume_entry_surge_mult"], "float", "Entry volume surge multiplier"),
            # MACD / momentum
            "rsi_period": (10, 20, 2, p["rsi_period"], "int", "RSI period"),
            "rsi_ob": (65, 80, 5, p["rsi_ob"], "int", "RSI overbought level"),
            "rsi_os": (20, 35, 5, p["rsi_os"], "int", "RSI oversold level"),
            # Entry candle
            "entry_candle_min_body_pct": (0.30, 0.60, 0.05, p["entry_candle_min_body_pct"], "float", "Min entry candle body %"),
            "entry_candle_wick_max_pct": (0.20, 0.50, 0.05, p["entry_candle_wick_max_pct"], "float", "Max adverse wick %"),
            # Entry / exit
            "sl_atr_buffer": (0.2, 1.5, 0.1, p["sl_atr_buffer"], "float", "SL ATR buffer"),
            "atr_period": (10, 20, 1, p["atr_period"], "int", "ATR period"),
            "tp1_r": (1.0, 3.0, 0.25, p["tp1_r"], "float", "TP1 R-multiple"),
            "tp2_r": (2.0, 5.0, 0.25, p["tp2_r"], "float", "TP2 R-multiple"),
            "trailing_atr_mult": (1.0, 3.0, 0.25, p["trailing_atr_mult"], "float", "Trailing ATR mult"),
            # Confidence
            "min_confidence": (0.40, 0.70, 0.05, p["min_confidence"], "float", "Min confidence"),
            "loss_adj_confidence": (0.55, 0.80, 0.05, p["loss_adj_confidence"], "float", "Confidence after 2+ losses"),
            # Rate limits
            "cooldown_bars": (4, 20, 2, p["cooldown_bars"], "int", "Cooldown bars"),
            "max_daily_signals": (1, 6, 1, p["max_daily_signals"], "int", "Max daily signals per pair"),
            # Regime
            "regime_penalty": (0.0, 0.15, 0.01, p["regime_penalty"], "float", "Non-trend regime penalty"),
            "swing_lookback": (5, 20, 1, p["swing_lookback"], "int", "Swing detection lookback"),
            # Auto-pause
            "auto_pause_losses": (2, 6, 1, p["auto_pause_losses"], "int", "Consecutive losses before pause"),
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
            "daily_signal_counts": dict(self._daily_signal_count),
            "pair_history": {
                pair: {
                    "total": h["total"],
                    "wins": h["wins"],
                    "hit_rate": round(h["wins"] / max(1, h["total"]), 3),
                }
                for pair, h in self._pair_history.items()
            },
            "last_impulse": {
                pair: {
                    "size_atr": imp["size_atr"],
                    "bars": imp["bars"],
                    "velocity": imp["velocity"],
                }
                for pair, imp in self._last_impulse.items()
            },
        }

    def get_supported_regimes(self) -> List[Regime]:
        return [Regime.TRENDING_UP, Regime.TRENDING_DOWN]

    def on_trade_closed(self, result: Dict[str, Any]) -> None:
        """
        Update internal tracking after a trade closes.

        Tracks consecutive losses for auto-pause, and pair-specific
        historical performance for confidence adjustment.
        """
        is_win = result.get("is_win", False)

        # Consecutive loss tracking
        if is_win:
            self._consecutive_losses = 0
        else:
            self._consecutive_losses += 1

        # Auto-pause after N consecutive losses
        if self._consecutive_losses >= self._parameters["auto_pause_losses"]:
            self._auto_paused = True
            # Pause for 24 hours
            from datetime import timedelta
            pause_until = datetime.now(timezone.utc) + timedelta(hours=24)
            self._auto_pause_until = pause_until.strftime("%Y-%m-%d")
            logger.warning(
                f"[TrendCont] Auto-paused after {self._consecutive_losses} consecutive losses. "
                f"Resumes after {self._auto_pause_until}"
            )

        # Pair-specific history
        pair = result.get("pair", "unknown")
        if pair not in self._pair_history:
            self._pair_history[pair] = {"total": 0, "wins": 0, "total_r": 0.0, "avg_confidence": 0.0}
        hist = self._pair_history[pair]
        hist["total"] += 1
        if is_win:
            hist["wins"] += 1
        r_multiple = result.get("r_multiple", 0)
        hist["total_r"] += r_multiple
        conf = result.get("confidence", 0.5)
        hist["avg_confidence"] = (
            (hist["avg_confidence"] * (hist["total"] - 1) + conf) / hist["total"]
        )

    def reset(self) -> None:
        """Reset all internal state."""
        self._last_signal_bar.clear()
        self._daily_signal_count.clear()
        self._consecutive_losses = 0
        self._bar_count.clear()
        self._auto_paused = False
        self._auto_pause_until = ""
        self._pair_history.clear()
        self._last_impulse.clear()

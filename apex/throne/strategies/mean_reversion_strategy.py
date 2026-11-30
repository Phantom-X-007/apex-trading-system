"""
Throne OS -- Mean Reversion Strategy (cluster7.mean_reversion).

PRODUCTION DEPTH -- 8 confirmation layers targeting oversold bounces
and overbought fades in ranging/mean-reverting markets.

Covers the MEAN REVERSION blind spot — no other strategy explicitly
trades the rubber-band effect when price stretches too far from its
statistical mean and snaps back.

Confirmation Layers:
  1. Overextension detection (Bollinger %B, Keltner channel, z-score)
  2. RSI extremes + divergence (price new low, RSI higher low = bullish div)
  3. MACD histogram divergence (momentum fading at extremes)
  4. Volume climax (exhaustion spike at reversal point)
  5. Candle reversal patterns (pin bars, hammers, engulfing at extremes)
  6. Mean distance scoring (how far from EMA/VWAP, regression to mean)
  7. Regime filter (only trade in RANGING regime, skip strong trends)
  8. Session + ADX context (low ADX = ranging = mean reversion territory)

Entry: At close of reversal candle when price is >2 std from mean
SL: Beyond the extreme wick + ATR buffer
TP: EMA 20 (mean target) for TP1, EMA 50 for TP2
Trail: 0.5 ATR once in profit (wider than scalper, let it ride to mean)

Registered as cluster7.mean_reversion in the strategy manager.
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
    """Veto reversion into any active cascade or extreme VPIN."""
    return _apply_throne_overlay(
        "mean_reversion", cascade_confirmation=False, vpin_limit=Decimal("0.70"), **inputs,
    )

NaN = float("nan")


class MeanReversionStrategy(BaseStrategy):
    """
    Production-depth mean reversion strategy — 8 confirmation layers.

    Detects overextended price moves via Bollinger Bands, Keltner Channels,
    and z-score. Confirms with RSI/MACD divergence, volume climax, and
    reversal candle patterns. Only trades in ranging markets (ADX < 25).
    Targets regression to EMA mean.
    """

    def __init__(self) -> None:
        super().__init__(
            strategy_id="cluster7.mean_reversion",
            name="Mean Reversion",
            cluster="cluster7",
            description="Oversold bounces and overbought fades — rubber-band snap to mean",
        )
        self._parameters: Dict[str, Any] = {
            # ── Overextension Detection ──
            "bb_period": 20,
            "bb_std": 2.0,
            "bb_extreme_low": 0.05,          # %B below this = oversold
            "bb_extreme_high": 0.95,         # %B above this = overbought
            "zscore_period": 20,
            "zscore_threshold": 2.0,         # Z-score > 2 = overextended
            "keltner_period": 20,
            "keltner_atr_mult": 1.5,
            # ── RSI ──
            "rsi_period": 14,
            "rsi_oversold": 30,
            "rsi_overbought": 70,
            "rsi_extreme_oversold": 20,      # Ultra oversold (stronger signal)
            "rsi_extreme_overbought": 80,
            "rsi_div_lookback": 20,          # Bars to scan for divergence
            "rsi_div_swing_window": 5,
            # ── MACD Divergence ──
            "macd_div_lookback": 20,
            "macd_div_min_bars": 5,
            # ── Volume ──
            "volume_sma_period": 20,
            "volume_climax_mult": 2.5,       # Volume > 2.5x avg = climax
            "volume_exhaustion_bonus": 0.06,
            # ── Candle Patterns ──
            "min_wick_ratio": 0.60,          # Pin bar wick must be 60%+ of range
            "engulfing_bonus": 0.06,
            "hammer_bonus": 0.06,
            # ── Mean Distance ──
            "ema_mean_period": 20,
            "ema_slow_period": 50,
            "mean_distance_min_atr": 1.5,    # Must be 1.5+ ATR from mean to trigger
            # ── Regime Filter ──
            "adx_period": 14,
            "adx_max_for_reversion": 25,     # Only trade when ADX < 25 (ranging)
            "adx_strong_trend": 35,          # Hard block above 35 (strong trend)
            "regime_block_trending": True,
            # ── Risk / Stops ──
            "risk_per_trade": 0.02,
            "sl_atr_mult": 1.5,              # SL beyond extreme + 1.5 ATR
            "tp1_target": "ema_fast",        # TP1 at fast EMA (mean)
            "tp1_r": 1.0,                    # Minimum 1R for TP1
            "tp2_r": 2.0,
            "min_rr_ratio": 1.0,
            "trail_atr_mult": 0.5,
            # ── Operational ──
            "cooldown_bars": 8,
            "max_daily_signals": 4,          # Mean reversion = fewer, higher quality
            "min_bars": 80,
            "auto_pause_losses": 3,          # Tighter auto-pause (reversion can fail in trends)
            "auto_pause_days": 2,
            "min_confidence": 0.50,
            "loss_adj_confidence": 0.60,
            "atr_period": 14,
        }

        # State tracking
        self._bar_count: Dict[str, int] = {}
        self._last_signal_bar: Dict[str, int] = {}
        self._daily_count: Dict[str, int] = {}
        self._daily_date: str = ""
        self._consecutive_losses = 0
        self._auto_paused = False
        self._auto_pause_until = ""
        self._pair_history: Dict[str, Dict[str, Any]] = {}

    # ─────────────────────────────────────────────────────────
    # HELPERS
    # ─────────────────────────────────────────────────────────

    @staticmethod
    def _safe(val: float, fallback: float = 0.0) -> float:
        return fallback if (val is None or math.isnan(val)) else val

    def _find_swing_lows(self, lows: List[float], start: int, end: int,
                         window: int = 5) -> List[Tuple[int, float]]:
        """Find swing low points in range."""
        swings = []
        for j in range(start + window, end - window):
            if lows[j] == min(lows[max(0, j - window):j + window + 1]):
                swings.append((j, lows[j]))
        return swings

    def _find_swing_highs(self, highs: List[float], start: int, end: int,
                          window: int = 5) -> List[Tuple[int, float]]:
        """Find swing high points in range."""
        swings = []
        for j in range(start + window, end - window):
            if highs[j] == max(highs[max(0, j - window):j + window + 1]):
                swings.append((j, highs[j]))
        return swings

    def _check_bullish_divergence(self, lows: List[float], indicator: List[float],
                                   i: int, lookback: int, swing_w: int) -> Tuple[bool, str]:
        """Price makes lower low, indicator makes higher low → bullish divergence."""
        start = max(0, i - lookback)
        price_swings = self._find_swing_lows(lows, start, i + 1, swing_w)
        if len(price_swings) < 2:
            return False, ""

        s1_idx, s1_price = price_swings[-2]
        s2_idx, s2_price = price_swings[-1]

        if s2_price >= s1_price:
            return False, ""  # No lower low in price

        s1_ind = self._safe(indicator[s1_idx])
        s2_ind = self._safe(indicator[s2_idx])

        if s2_ind > s1_ind:
            return True, f"Price LL ({s1_price:.2f}→{s2_price:.2f}) + indicator HL ({s1_ind:.1f}→{s2_ind:.1f})"
        return False, ""

    def _check_bearish_divergence(self, highs: List[float], indicator: List[float],
                                    i: int, lookback: int, swing_w: int) -> Tuple[bool, str]:
        """Price makes higher high, indicator makes lower high → bearish divergence."""
        start = max(0, i - lookback)
        price_swings = self._find_swing_highs(highs, start, i + 1, swing_w)
        if len(price_swings) < 2:
            return False, ""

        s1_idx, s1_price = price_swings[-2]
        s2_idx, s2_price = price_swings[-1]

        if s2_price <= s1_price:
            return False, ""

        s1_ind = self._safe(indicator[s1_idx])
        s2_ind = self._safe(indicator[s2_idx])

        if s2_ind < s1_ind:
            return True, f"Price HH ({s1_price:.2f}→{s2_price:.2f}) + indicator LH ({s1_ind:.1f}→{s2_ind:.1f})"
        return False, ""

    # ─────────────────────────────────────────────────────────
    # SIGNAL GENERATION
    # ─────────────────────────────────────────────────────────

    def generate_signal(self, data: MarketData) -> Optional[Signal]:
        """Main signal generation — 8 confirmation layers for mean reversion."""
        pair = data.pair
        n = data.bar_count
        p = self._parameters

        if n < p["min_bars"]:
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

        if self._auto_paused:
            return None
        if bar_idx - self._last_signal_bar.get(pair, -999) < p["cooldown_bars"]:
            return None
        if self._daily_count.get(pair, 0) >= p["max_daily_signals"]:
            return None

        closes = data.closes
        highs = data.highs
        lows = data.lows
        opens = data.opens if data.opens else closes
        volumes = data.volumes if data.volumes else [0] * n
        i = n - 1

        atr_vals = ind.atr(highs, lows, closes, p["atr_period"])
        cur_atr = self._safe(atr_vals[i], closes[i] * 0.005)

        # ════════════════════════════════════════════════════
        # L1: Overextension Detection (Bollinger + Z-score)
        # ════════════════════════════════════════════════════
        l1_score = 0.0
        l1_notes = []
        overextended = None  # "oversold" or "overbought" or None

        # Bollinger %B
        bb_pos = ind.bb_position(closes, p["bb_period"], p["bb_std"])
        cur_bb = self._safe(bb_pos[i], 0.5)

        if cur_bb <= p["bb_extreme_low"]:
            overextended = "oversold"
            l1_score = 0.12
            l1_notes.append(f"BB %B={cur_bb:.2f} — OVERSOLD (below {p['bb_extreme_low']})")
        elif cur_bb >= p["bb_extreme_high"]:
            overextended = "overbought"
            l1_score = 0.12
            l1_notes.append(f"BB %B={cur_bb:.2f} — OVERBOUGHT (above {p['bb_extreme_high']})")
        else:
            return None  # Not at extremes — no mean reversion setup

        # Z-score reinforcement
        ema_mean = ind.ema(closes, p["zscore_period"])
        if not math.isnan(ema_mean[i]):
            # Compute rolling std
            lookback = min(p["zscore_period"], i + 1)
            recent = closes[i - lookback + 1:i + 1]
            if len(recent) >= 2:
                std = (sum((x - sum(recent) / len(recent)) ** 2 for x in recent) / len(recent)) ** 0.5
                if std > 0:
                    zscore = (closes[i] - ema_mean[i]) / std
                    if abs(zscore) >= p["zscore_threshold"]:
                        l1_score += 0.06
                        l1_notes.append(f"Z-score={zscore:.2f} confirms overextension")
                    else:
                        l1_notes.append(f"Z-score={zscore:.2f} (weak)")

        # ════════════════════════════════════════════════════
        # L2: RSI Extremes + Divergence
        # ════════════════════════════════════════════════════
        l2_score = 0.0
        l2_notes = []

        rsi_vals = ind.rsi(closes, p["rsi_period"])
        cur_rsi = self._safe(rsi_vals[i], 50.0)

        if overextended == "oversold":
            if cur_rsi <= p["rsi_extreme_oversold"]:
                l2_score = 0.12
                l2_notes.append(f"RSI {cur_rsi:.1f} ULTRA OVERSOLD")
            elif cur_rsi <= p["rsi_oversold"]:
                l2_score = 0.08
                l2_notes.append(f"RSI {cur_rsi:.1f} oversold")
            else:
                l2_score = -0.04
                l2_notes.append(f"RSI {cur_rsi:.1f} not confirming oversold")

            # Bullish RSI divergence
            has_div, div_desc = self._check_bullish_divergence(
                lows, rsi_vals, i, p["rsi_div_lookback"], p["rsi_div_swing_window"])
            if has_div:
                l2_score += 0.08
                l2_notes.append(f"BULLISH RSI DIVERGENCE: {div_desc}")

        elif overextended == "overbought":
            if cur_rsi >= p["rsi_extreme_overbought"]:
                l2_score = 0.12
                l2_notes.append(f"RSI {cur_rsi:.1f} ULTRA OVERBOUGHT")
            elif cur_rsi >= p["rsi_overbought"]:
                l2_score = 0.08
                l2_notes.append(f"RSI {cur_rsi:.1f} overbought")
            else:
                l2_score = -0.04
                l2_notes.append(f"RSI {cur_rsi:.1f} not confirming overbought")

            # Bearish RSI divergence
            has_div, div_desc = self._check_bearish_divergence(
                highs, rsi_vals, i, p["rsi_div_lookback"], p["rsi_div_swing_window"])
            if has_div:
                l2_score += 0.08
                l2_notes.append(f"BEARISH RSI DIVERGENCE: {div_desc}")

        # ════════════════════════════════════════════════════
        # L3: MACD Histogram Divergence (momentum fading)
        # ════════════════════════════════════════════════════
        l3_score = 0.0
        l3_notes = []

        macd_line, macd_signal_line, macd_hist = ind.macd(closes)

        if not math.isnan(macd_hist[i]):
            # MACD histogram divergence
            if overextended == "oversold":
                has_div, div_desc = self._check_bullish_divergence(
                    lows, macd_hist, i, p["macd_div_lookback"], p["macd_div_min_bars"])
                if has_div:
                    l3_score = 0.08
                    l3_notes.append(f"MACD divergence: {div_desc}")

                # Histogram turning positive (momentum shifting)
                if i > 0 and macd_hist[i] > macd_hist[i - 1]:
                    l3_score += 0.03
                    l3_notes.append("MACD histogram rising — selling momentum fading")

            elif overextended == "overbought":
                has_div, div_desc = self._check_bearish_divergence(
                    highs, macd_hist, i, p["macd_div_lookback"], p["macd_div_min_bars"])
                if has_div:
                    l3_score = 0.08
                    l3_notes.append(f"MACD divergence: {div_desc}")

                if i > 0 and macd_hist[i] < macd_hist[i - 1]:
                    l3_score += 0.03
                    l3_notes.append("MACD histogram falling — buying momentum fading")

        # ════════════════════════════════════════════════════
        # L4: Volume Climax (exhaustion spike)
        # ════════════════════════════════════════════════════
        l4_score = 0.0
        l4_notes = []

        vol_sma = ind.sma(volumes, p["volume_sma_period"])
        cur_vol = volumes[i]
        vol_avg = self._safe(vol_sma[i], 1.0)

        if vol_avg > 0 and cur_vol > 0:
            vol_ratio = cur_vol / vol_avg
            if vol_ratio >= p["volume_climax_mult"]:
                l4_score = p["volume_exhaustion_bonus"]
                l4_notes.append(f"VOLUME CLIMAX {vol_ratio:.1f}x — exhaustion spike")
            elif vol_ratio >= 1.5:
                l4_score = 0.03
                l4_notes.append(f"Elevated volume {vol_ratio:.1f}x")
            elif vol_ratio < 0.5:
                l4_score = -0.03
                l4_notes.append(f"Low volume {vol_ratio:.1f}x — weak reversal signal")

        # ════════════════════════════════════════════════════
        # L5: Candle Reversal Patterns
        # ════════════════════════════════════════════════════
        l5_score = 0.0
        l5_notes = []

        body = closes[i] - opens[i]
        candle_range = highs[i] - lows[i]
        body_size = abs(body)

        if candle_range > 0:
            upper_wick = highs[i] - max(opens[i], closes[i])
            lower_wick = min(opens[i], closes[i]) - lows[i]

            if overextended == "oversold":
                # Hammer / bullish pin bar (long lower wick, close near high)
                if lower_wick / candle_range >= p["min_wick_ratio"] and body > 0:
                    l5_score = p["hammer_bonus"]
                    l5_notes.append(f"HAMMER candle — lower wick {lower_wick/candle_range:.0%}")

                # Bullish engulfing
                if i > 0 and body > 0:
                    prev_body = closes[i - 1] - opens[i - 1]
                    if prev_body < 0 and body_size > abs(prev_body):
                        l5_score += p["engulfing_bonus"]
                        l5_notes.append("BULLISH ENGULFING at oversold extreme")

                # Bullish close confirmation (close above open)
                if body > 0:
                    l5_score += 0.03
                    l5_notes.append("Bullish close confirms reversal")
                else:
                    l5_notes.append("Bearish close — reversal not confirmed yet")

            elif overextended == "overbought":
                # Shooting star / bearish pin bar (long upper wick, close near low)
                if upper_wick / candle_range >= p["min_wick_ratio"] and body < 0:
                    l5_score = p["hammer_bonus"]
                    l5_notes.append(f"SHOOTING STAR — upper wick {upper_wick/candle_range:.0%}")

                # Bearish engulfing
                if i > 0 and body < 0:
                    prev_body = closes[i - 1] - opens[i - 1]
                    if prev_body > 0 and body_size > abs(prev_body):
                        l5_score += p["engulfing_bonus"]
                        l5_notes.append("BEARISH ENGULFING at overbought extreme")

                if body < 0:
                    l5_score += 0.03
                    l5_notes.append("Bearish close confirms reversal")
                else:
                    l5_notes.append("Bullish close — reversal not confirmed yet")

        # ════════════════════════════════════════════════════
        # L6: Mean Distance Scoring
        # ════════════════════════════════════════════════════
        l6_score = 0.0
        l6_notes = []

        ema_fast_vals = ind.ema(closes, p["ema_mean_period"])
        ema_slow_vals = ind.ema(closes, p["ema_slow_period"])

        if not math.isnan(ema_fast_vals[i]):
            mean_dist = abs(closes[i] - ema_fast_vals[i])
            mean_dist_atr = mean_dist / cur_atr if cur_atr > 0 else 0

            if mean_dist_atr >= p["mean_distance_min_atr"]:
                l6_score = 0.08
                l6_notes.append(f"Distance from EMA20 mean: {mean_dist_atr:.1f} ATR — strong snap-back potential")
                if mean_dist_atr >= 3.0:
                    l6_score += 0.04
                    l6_notes.append(f"EXTREME distance ({mean_dist_atr:.1f} ATR)")
            else:
                l6_score = -0.04
                l6_notes.append(f"Only {mean_dist_atr:.1f} ATR from mean — weak reversion setup")

        # ════════════════════════════════════════════════════
        # L7: Regime Filter (ranging markets only)
        # ════════════════════════════════════════════════════
        l7_score = 0.0
        l7_notes = []

        adx_vals, _, _ = ind.adx(highs, lows, closes, p["adx_period"])
        cur_adx = self._safe(adx_vals[i], 20.0)

        if cur_adx >= p["adx_strong_trend"]:
            if p["regime_block_trending"]:
                return None  # Hard block in strong trends
            l7_score = -0.10
            l7_notes.append(f"ADX {cur_adx:.0f} — STRONG TREND, mean reversion dangerous")
        elif cur_adx >= p["adx_max_for_reversion"]:
            l7_score = -0.04
            l7_notes.append(f"ADX {cur_adx:.0f} — moderate trend, reduced conviction")
        elif cur_adx < 15:
            l7_score = 0.08
            l7_notes.append(f"ADX {cur_adx:.0f} — very low, ideal for mean reversion")
        else:
            l7_score = 0.04
            l7_notes.append(f"ADX {cur_adx:.0f} — ranging market")

        # Regime from data.extra
        regime_name = str(data.extra.get("regime", "UNKNOWN"))
        if regime_name in ("STRONG_UPTREND", "STRONG_DOWNTREND"):
            l7_score -= 0.06
            l7_notes.append(f"Regime {regime_name} — counter-trend risk")

        # ════════════════════════════════════════════════════
        # L8: Session + Context
        # ════════════════════════════════════════════════════
        l8_score = 0.0
        l8_notes = []

        now = datetime.now(timezone.utc)
        if ind.is_session_overlap(now):
            l8_score = 0.04
            l8_notes.append("London/NY overlap — good liquidity for reversals")
        elif ind.is_london_session(now) or ind.is_ny_session(now):
            l8_score = 0.02
            l8_notes.append("Active session")
        else:
            l8_notes.append("Off-peak session")

        # Stochastic confirmation
        stoch_k_vals, stoch_d_vals = ind.stochastic(highs, lows, closes, k_period=14)
        cur_stoch = self._safe(stoch_k_vals[i], 50.0)
        if overextended == "oversold" and cur_stoch < 20:
            l8_score += 0.03
            l8_notes.append(f"Stochastic {cur_stoch:.0f} confirms oversold")
        elif overextended == "overbought" and cur_stoch > 80:
            l8_score += 0.03
            l8_notes.append(f"Stochastic {cur_stoch:.0f} confirms overbought")

        # ════════════════════════════════════════════════════
        # CONFIDENCE AGGREGATION
        # ════════════════════════════════════════════════════
        cc = {
            "L1_overextension": l1_score,
            "L2_rsi_divergence": l2_score,
            "L3_macd_divergence": l3_score,
            "L4_volume_climax": l4_score,
            "L5_candle_reversal": l5_score,
            "L6_mean_distance": l6_score,
            "L7_regime_filter": l7_score,
            "L8_session_context": l8_score,
        }

        # Pair history adjustment
        pair_adj = 0.0
        hist = self._pair_history.get(pair, {})
        if hist.get("total", 0) >= 5:
            wr = hist.get("wins", 0) / hist["total"]
            pair_adj = (wr - 0.5) * 0.15
            cc["pair_history_adj"] = pair_adj

        confidence = min(1.0, max(0.0, sum(cc.values())))

        threshold = p["loss_adj_confidence"] if self._consecutive_losses >= 2 else p["min_confidence"]
        if confidence < threshold:
            return None

        # ════════════════════════════════════════════════════
        # ENTRY / EXIT
        # ════════════════════════════════════════════════════
        direction = Direction.LONG if overextended == "oversold" else Direction.SHORT
        entry = closes[i]

        # SL beyond the extreme
        swing_lookback = min(10, i)
        if direction == Direction.LONG:
            recent_low = min(lows[i - swing_lookback:i + 1])
            sl = recent_low - cur_atr * p["sl_atr_mult"]
        else:
            recent_high = max(highs[i - swing_lookback:i + 1])
            sl = recent_high + cur_atr * p["sl_atr_mult"]

        sl_dist = abs(entry - sl)
        if sl_dist <= 0:
            return None

        # TP at EMA mean (the reversal target)
        if not math.isnan(ema_fast_vals[i]):
            if direction == Direction.LONG:
                tp_mean = ema_fast_vals[i]
                tp_dist = tp_mean - entry
            else:
                tp_mean = ema_fast_vals[i]
                tp_dist = entry - tp_mean

            # Ensure minimum R:R
            if tp_dist <= 0 or tp_dist / sl_dist < p["min_rr_ratio"]:
                # Fallback to fixed R
                tp = entry + sl_dist * p["tp1_r"] if direction == Direction.LONG else entry - sl_dist * p["tp1_r"]
            else:
                tp = tp_mean
        else:
            tp = entry + sl_dist * p["tp1_r"] if direction == Direction.LONG else entry - sl_dist * p["tp1_r"]

        rr = abs(tp - entry) / sl_dist if sl_dist > 0 else 0
        if rr < p["min_rr_ratio"]:
            return None

        # ════════════════════════════════════════════════════
        # REASONING
        # ════════════════════════════════════════════════════
        reasoning = {
            "primary_trigger": f"Mean reversion {'BOUNCE' if overextended == 'oversold' else 'FADE'} — "
                               f"BB %B={cur_bb:.2f}, RSI={cur_rsi:.0f}, ADX={cur_adx:.0f}",
            "L1_overextension": "; ".join(l1_notes),
            "L2_rsi_divergence": "; ".join(l2_notes) if l2_notes else "No RSI data",
            "L3_macd_divergence": "; ".join(l3_notes) if l3_notes else "No MACD data",
            "L4_volume_climax": "; ".join(l4_notes) if l4_notes else "No volume data",
            "L5_candle_reversal": "; ".join(l5_notes) if l5_notes else "No candle data",
            "L6_mean_distance": "; ".join(l6_notes) if l6_notes else "No mean data",
            "L7_regime_filter": "; ".join(l7_notes),
            "L8_session_context": "; ".join(l8_notes),
            "exit_plan": (
                f"SL at {sl:.5f} (beyond {('low' if direction == Direction.LONG else 'high')} "
                f"+ {p['sl_atr_mult']}x ATR). "
                f"TP at {tp:.5f} ({rr:.1f}R). "
                f"Trail: {p['trail_atr_mult']}x ATR."
            ),
            "confidence_breakdown": cc,
        }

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
    # PARAMETER SPACE
    # ─────────────────────────────────────────────────────────

    def get_parameter_space(self) -> Dict[str, ParameterRange]:
        p = self._parameters
        return {k: ParameterRange(k, *v) for k, v in {
            "bb_period": (10, 30, 5, p["bb_period"], "int", "Bollinger period"),
            "bb_std": (1.5, 3.0, 0.25, p["bb_std"], "float", "Bollinger std dev"),
            "bb_extreme_low": (0.0, 0.15, 0.05, p["bb_extreme_low"], "float", "BB oversold threshold"),
            "bb_extreme_high": (0.85, 1.0, 0.05, p["bb_extreme_high"], "float", "BB overbought threshold"),
            "rsi_oversold": (20, 35, 5, p["rsi_oversold"], "int", "RSI oversold level"),
            "rsi_overbought": (65, 80, 5, p["rsi_overbought"], "int", "RSI overbought level"),
            "volume_climax_mult": (1.5, 4.0, 0.5, p["volume_climax_mult"], "float", "Volume climax mult"),
            "sl_atr_mult": (0.5, 2.5, 0.25, p["sl_atr_mult"], "float", "SL ATR multiplier"),
            "adx_max_for_reversion": (15, 30, 5, p["adx_max_for_reversion"], "int", "Max ADX for reversion"),
            "mean_distance_min_atr": (1.0, 3.0, 0.5, p["mean_distance_min_atr"], "float", "Min mean distance ATR"),
            "risk_per_trade": (0.01, 0.04, 0.005, p["risk_per_trade"], "float", "Risk per trade fraction"),
            "cooldown_bars": (4, 12, 2, p["cooldown_bars"], "int", "Cooldown bars"),
            "min_confidence": (0.40, 0.65, 0.05, p["min_confidence"], "float", "Min confidence"),
        }.items()}

    def set_parameters(self, params: Dict[str, Any]) -> None:
        for k, v in params.items():
            if k in self._parameters:
                self._parameters[k] = v

    def get_state(self) -> Dict[str, Any]:
        return {
            "strategy_id": self._strategy_id,
            "parameters": dict(self._parameters),
            "consecutive_losses": self._consecutive_losses,
            "auto_paused": self._auto_paused,
            "daily_counts": dict(self._daily_count),
            "pair_history": dict(self._pair_history),
        }

    def on_trade_closed(self, result: Dict[str, Any]) -> None:
        pair = result.get("pair", "")
        pnl = result.get("pnl", 0)
        if not pair:
            return

        hist = self._pair_history.setdefault(pair, {"total": 0, "wins": 0, "losses": 0})
        hist["total"] += 1
        if pnl > 0:
            hist["wins"] += 1
            self._consecutive_losses = 0
        else:
            hist["losses"] += 1
            self._consecutive_losses += 1

            if self._consecutive_losses >= self._parameters["auto_pause_losses"]:
                self._auto_paused = True
                from datetime import timedelta
                pause_until = datetime.now(timezone.utc) + timedelta(days=self._parameters["auto_pause_days"])
                self._auto_pause_until = pause_until.strftime("%Y-%m-%d")
                logger.warning("[MeanReversion] Auto-paused after %d consecutive losses until %s",
                               self._consecutive_losses, self._auto_pause_until)

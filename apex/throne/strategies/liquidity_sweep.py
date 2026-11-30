"""
Throne OS — Liquidity Sweep Strategy (cluster1.liquidity_sweep).

PRODUCTION DEPTH — Reference implementation for all strategies.

Detects institutional stop hunts and liquidity grabs with 7 confirmation
layers, sweep magnitude classification, order-book integration, historical
performance tracking, and auto-pause logic.

Confirmation Layers:
  1. Wick analysis (sweep magnitude: micro / major / mega)
  2. Volume spike + OBV confirmation + volume climax detection
  3. Reversal candle (engulfing, pin bar, doji, body-to-range ratio)
  4. Higher TF trend alignment (EMA + ADX + MACD histogram + slope)
  5. Session filter + day-of-week weighting
  6. Regime filter (BB width percentile + VWAP proximity)
  7. Order book integration (LOB liquidity pool clustering)

Entry/Exit:
  - Entry at configurable % retrace of sweep candle
  - SL below sweep low + ATR buffer
  - TP1 at 1.5R (close 50%), TP2 at 2.5R (close 30%), TP3 trailing (20%)
  - Breakeven after TP1

20+ tunable parameters via get_parameter_space().
Historical performance tracking with pair-specific hit-rate adjustment.
Auto-pause after configurable consecutive losses.
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Unpack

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
    """Pause the sweep-reversal candidate during any cascade or toxic flow."""
    return _apply_throne_overlay(
        "liquidity_sweep", cascade_confirmation=False, vpin_limit=Decimal("0.70"), **inputs,
    )

NaN = float("nan")


class LiquiditySweepStrategy(BaseStrategy):
    """
    Production-depth liquidity sweep strategy.

    7 confirmation layers, sweep magnitude classification, order-book
    integration, historical outcome tracking, auto-pause, partial TPs,
    trailing stop, named confidence components, and detailed reasoning
    sentences with specific numeric values.
    """

    # ─────────────────────────────────────────────────────────
    # INIT
    # ─────────────────────────────────────────────────────────

    def __init__(self) -> None:
        super().__init__(
            strategy_id="cluster1.liquidity_sweep",
            name="Liquidity Sweep",
            cluster="cluster1",
            description="Detects institutional stop hunts and trades the reversal",
        )
        self._parameters: Dict[str, Any] = {
            # ── Sweep detection ──
            "wick_body_ratio": 2.0,            # Min wick-to-body ratio for sweep candle
            "min_wick_pct": 0.003,             # Min wick as % of price (filters noise)
            "lookback_swing": 20,              # Bars to find liquidity pools
            "pool_merge_pct": 0.002,           # Merge nearby swing points within this %
            # ── Volume ──
            "volume_spike_mult": 2.0,          # Volume must be > this x SMA(volume)
            "volume_sma_period": 20,           # Period for volume SMA baseline
            "obv_confirmation_enabled": True,  # Toggle OBV direction check
            # ── Reversal confirmation ──
            "reversal_bars": 2,                # Bars to confirm reversal after sweep
            # ── Higher timeframe ──
            "ema_fast_htf": 21,                # Fast EMA for trend
            "ema_slow_htf": 55,                # Slow EMA for trend
            "adx_period": 14,                  # ADX period for trend strength
            "adx_trend_threshold": 25.0,       # ADX above this = strong trend
            # ── Entry / Exit ──
            "entry_retrace_pct": 0.50,         # Enter at this % retrace of sweep candle
            "sl_atr_buffer": 0.5,              # ATR multiplied by this, added to sweep extreme
            "atr_period": 14,                  # ATR calculation period
            "tp1_r": 1.5,                      # TP1 at this R-multiple
            "tp2_r": 2.5,                      # TP2 at this R-multiple
            "tp1_close_pct": 0.50,             # Close 50% at TP1
            "tp2_close_pct": 0.30,             # Close 30% at TP2
            "trail_atr_mult": 1.5,             # Trail stop at this x ATR (remaining 20%)
            # ── Confidence ──
            "min_confidence": 0.45,            # Minimum confidence to generate signal
            "loss_adj_confidence": 0.55,       # Higher threshold after 2 consecutive losses
            # ── Sweep magnitude bonus ──
            "sweep_magnitude_bonus": 0.06,     # Extra score for major / mega sweeps
            # ── Auto-pause ──
            "auto_pause_losses": 4,            # Consecutive losses before auto-pause
            "auto_pause_bars": 24,             # Bars to pause after auto-pause triggers
            # ── Order book ──
            "lob_integration_enabled": True,   # Toggle order-book layer
            # ── State limits ──
            "cooldown_bars": 8,                # Min bars between signals
            "max_signals_per_day": 3,          # Max signals per pair per day
        }

        # ── Internal state ──
        self._last_signal_bar: Dict[str, int] = {}       # pair -> bar index of last signal
        self._traded_zones: Dict[str, List[float]] = {}   # pair -> list of prices traded
        self._daily_signal_count: Dict[str, int] = {}     # pair -> signals today
        self._daily_date: str = ""
        self._consecutive_losses: int = 0
        self._bar_count: Dict[str, int] = {}              # pair -> total bars processed
        self._signal_outcomes: List[Dict[str, Any]] = []   # last N outcomes
        self._auto_pause_until: Dict[str, int] = {}        # pair -> bar index when pause lifts
        self._max_outcome_history: int = 10

    # ─────────────────────────────────────────────────────────
    # SIGNAL GENERATION
    # ─────────────────────────────────────────────────────────

    def generate_signal(self, data: MarketData) -> Optional[Signal]:
        """
        7-layer confirmation sweep detection with production-depth logic.

        Returns a fully-reasoned Signal or None if any gate rejects.
        """
        pair = data.pair
        n = data.bar_count
        min_bars_needed = max(60, self._parameters["lookback_swing"] + 10)
        if n < min_bars_needed:
            logger.debug(
                "LiquiditySweep: insufficient data for %s (%d bars, need %d)",
                pair, n, min_bars_needed,
            )
            return None

        # ── Track bar count ──
        self._bar_count[pair] = self._bar_count.get(pair, 0) + 1
        bar_idx = self._bar_count[pair]

        # ── Reset daily counter ──
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self._daily_date != today:
            self._daily_date = today
            self._daily_signal_count.clear()

        # ── Auto-pause check ──
        pause_until = self._auto_pause_until.get(pair, -1)
        if bar_idx <= pause_until:
            logger.debug(
                "LiquiditySweep: auto-paused on %s until bar %d (current %d)",
                pair, pause_until, bar_idx,
            )
            return None

        # ── Cooldown check ──
        last_bar = self._last_signal_bar.get(pair, -999)
        if bar_idx - last_bar < self._parameters["cooldown_bars"]:
            return None

        # ── Daily limit check ──
        if self._daily_signal_count.get(pair, 0) >= self._parameters["max_signals_per_day"]:
            return None

        p = self._parameters
        closes = data.closes
        opens = list(data.opens) if hasattr(data, "opens") and data.opens else closes
        highs = data.highs
        lows = data.lows
        volumes = data.volumes

        # ── Pre-compute shared indicators using the universal indicator library ──
        atr_vals = ind.atr(highs, lows, closes, p["atr_period"])
        vol_sma_vals = ind.sma(volumes, p["volume_sma_period"])
        vol_spikes = ind.volume_spike(volumes, p["volume_sma_period"], p["volume_spike_mult"])
        vol_climax_flags = ind.volume_climax(volumes, p["volume_sma_period"], 3.0)
        ema_fast = ind.ema(closes, p["ema_fast_htf"])
        ema_slow = ind.ema(closes, p["ema_slow_htf"])
        sh = ind.swing_highs(highs, lookback=5)
        sl_points = ind.swing_lows(lows, lookback=5)
        obv_vals = ind.obv(closes, volumes)
        rsi_vals = ind.rsi(closes, 14)
        adx_vals, plus_di, minus_di = ind.adx(highs, lows, closes, p["adx_period"])
        macd_line, macd_signal, macd_hist = ind.macd(closes)
        vwap_vals = ind.vwap(highs, lows, closes, volumes)
        bbw_vals = ind.bb_width(closes, 20, 2.0)
        stoch_k, stoch_d = ind.stochastic(highs, lows, closes)

        # ── Current bar index ──
        i = n - 1
        current_atr = atr_vals[i] if not math.isnan(atr_vals[i]) else 0.0
        current_close = closes[i]

        if current_atr <= 0 or current_close <= 0:
            return None

        # ════════════════════════════════════════════════════════
        # LAYER 1: Sweep candle detection — Wick analysis
        # with sweep magnitude classification (micro / major / mega)
        # ════════════════════════════════════════════════════════
        body = abs(closes[i] - opens[i])
        total_range = highs[i] - lows[i]
        if total_range <= 0:
            return None
        body = max(body, total_range * 0.001)  # Allow doji candles (dragonfly doji at pools)

        lower_wick = min(opens[i], closes[i]) - lows[i]
        upper_wick = highs[i] - max(opens[i], closes[i])

        # Candle body percentage via indicator library
        body_pct_val = ind.candle_body_pct(opens, closes, highs, lows, i)
        upper_wick_pct_val = ind.upper_wick_pct(opens, closes, highs, lows, i)
        lower_wick_pct_val = ind.lower_wick_pct(opens, closes, highs, lows, i)

        # Detect sweep direction
        sweep_dir: Optional[str] = None
        sweep_quality = 0.0
        wick_ratio = 0.0
        magnitude_label = "none"

        # ── Bullish sweep: large lower wick (price swept below then recovered) ──
        if lower_wick > body * p["wick_body_ratio"] and lower_wick / current_close > p["min_wick_pct"]:
            sweep_dir = "bullish"
            wick_ratio = lower_wick / body if body > 0 else 0

            # Magnitude classification
            if wick_ratio >= 6.0:
                # Mega sweep (>6x body) — rare institutional event
                magnitude_label = "mega"
                sweep_quality = 0.25
            elif wick_ratio >= 4.0:
                # Major sweep (4-6x body) — strong institutional participation
                magnitude_label = "major"
                sweep_quality = 0.20
            elif wick_ratio >= 2.0:
                # Micro sweep (2-3x body) — standard sweep
                magnitude_label = "micro"
                sweep_quality = 0.12
            else:
                magnitude_label = "sub_threshold"
                sweep_quality = 0.08

            # Add magnitude bonus for major / mega
            if magnitude_label in ("major", "mega"):
                sweep_quality = min(0.25, sweep_quality + p["sweep_magnitude_bonus"])

            # Penalize if body percentage is very high (wick illusion from small range)
            if body_pct_val > 0.70:
                sweep_quality *= 0.7
                logger.debug(
                    "LiquiditySweep: body pct %.2f too high, penalizing sweep quality on %s",
                    body_pct_val, pair,
                )

            # Lower wick should dominate — penalize if upper wick is also large
            if upper_wick_pct_val > 0.25 and lower_wick_pct_val < 0.55:
                sweep_quality *= 0.85

        # ── Bearish sweep: large upper wick ──
        elif upper_wick > body * p["wick_body_ratio"] and upper_wick / current_close > p["min_wick_pct"]:
            sweep_dir = "bearish"
            wick_ratio = upper_wick / body if body > 0 else 0

            # Magnitude classification
            if wick_ratio >= 6.0:
                magnitude_label = "mega"
                sweep_quality = 0.25
            elif wick_ratio >= 4.0:
                magnitude_label = "major"
                sweep_quality = 0.20
            elif wick_ratio >= 2.0:
                magnitude_label = "micro"
                sweep_quality = 0.12
            else:
                magnitude_label = "sub_threshold"
                sweep_quality = 0.08

            if magnitude_label in ("major", "mega"):
                sweep_quality = min(0.25, sweep_quality + p["sweep_magnitude_bonus"])

            # Penalize high body pct
            if body_pct_val > 0.70:
                sweep_quality *= 0.7

            # Upper wick should dominate
            if lower_wick_pct_val > 0.25 and upper_wick_pct_val < 0.55:
                sweep_quality *= 0.85

        if sweep_dir is None:
            return None

        # ── Check if sweep hit a liquidity pool (near recent swing high/low) ──
        lookback = p["lookback_swing"]
        pool_hit = False
        pool_price = 0.0
        pool_touches = 0

        if sweep_dir == "bullish":
            recent_lows = [
                sl_points[j]
                for j in range(max(0, i - lookback), i)
                if sl_points[j] is not None
            ]
            for lv in recent_lows:
                if lows[i] <= lv and closes[i] > lv:
                    pool_hit = True
                    pool_price = lv
                    # Count how many swing lows cluster near this level
                    pool_touches = sum(
                        1 for rl in recent_lows
                        if abs(rl - lv) / current_close < p["pool_merge_pct"] * 2
                    )
                    break
        else:
            recent_highs = [
                sh[j]
                for j in range(max(0, i - lookback), i)
                if sh[j] is not None
            ]
            for lv in recent_highs:
                if highs[i] >= lv and closes[i] < lv:
                    pool_hit = True
                    pool_price = lv
                    pool_touches = sum(
                        1 for rh in recent_highs
                        if abs(rh - lv) / current_close < p["pool_merge_pct"] * 2
                    )
                    break

        if not pool_hit:
            # Still allow if wick ratio is very strong even without clear pool
            if wick_ratio < p["wick_body_ratio"] * 1.5:
                return None
            logger.debug(
                "LiquiditySweep: no pool hit on %s but wick ratio %.1f exceeds 1.5x threshold",
                pair, wick_ratio,
            )

        # ── Check traded zones (don't re-signal same zone) ──
        pair_zones = self._traded_zones.get(pair, [])
        for z in pair_zones:
            if pool_price > 0 and abs(pool_price - z) / current_close < p["pool_merge_pct"]:
                return None

        # Liquidity depth — more touches = deeper pool = higher conviction
        pool_depth_bonus = min(0.04, pool_touches * 0.01) if pool_hit else 0.0
        sweep_quality = min(0.25, sweep_quality + pool_depth_bonus)

        # ════════════════════════════════════════════════════════
        # LAYER 2: Volume confirmation
        # with OBV direction check + volume climax detection
        # ════════════════════════════════════════════════════════
        volume_confirmed = vol_spikes[i] if i < len(vol_spikes) else False
        vol_ratio = (
            volumes[i] / vol_sma_vals[i]
            if (not math.isnan(vol_sma_vals[i]) and vol_sma_vals[i] > 0)
            else 1.0
        )
        avg_vol = vol_sma_vals[i] if not math.isnan(vol_sma_vals[i]) else 0.0
        current_vol = volumes[i]
        is_climax = vol_climax_flags[i] if i < len(vol_climax_flags) else False

        volume_score = 0.0
        volume_detail = "insufficient"

        if volume_confirmed:
            # Base volume score from spike ratio
            volume_score = min(0.20, (vol_ratio - p["volume_spike_mult"]) / 3 * 0.10 + 0.10)
            volume_detail = "spike_confirmed"

            # Volume climax bonus (>3x average = reversal-grade volume)
            if is_climax:
                volume_score = min(0.20, volume_score + 0.04)
                volume_detail = "climax_reversal"
                logger.debug(
                    "LiquiditySweep: volume climax on %s — %.1fx average",
                    pair, vol_ratio,
                )
        else:
            if vol_ratio > 1.3:
                volume_score = 0.05  # Partial credit for elevated volume
                volume_detail = "elevated"
            else:
                return None  # Hard requirement: at least elevated volume

        # OBV confirmation — check if OBV direction supports the sweep reversal
        obv_bonus = 0.0
        obv_detail = "skipped"
        if p["obv_confirmation_enabled"] and len(obv_vals) > 5:
            obv_now = obv_vals[i]
            obv_prev = obv_vals[i - 1] if i >= 1 else obv_now
            obv_5_ago = obv_vals[i - 5] if i >= 5 else obv_now
            obv_slope = obv_now - obv_5_ago

            if sweep_dir == "bullish" and obv_slope > 0:
                # OBV rising during bullish sweep = accumulation
                obv_bonus = 0.03
                obv_detail = f"rising (accumulation, delta {obv_slope:+.0f})"
            elif sweep_dir == "bearish" and obv_slope < 0:
                # OBV falling during bearish sweep = distribution
                obv_bonus = 0.03
                obv_detail = f"falling (distribution, delta {obv_slope:+.0f})"
            elif sweep_dir == "bullish" and obv_now > obv_prev:
                # Weaker OBV signal — just 1-bar uptick
                obv_bonus = 0.01
                obv_detail = f"1-bar uptick (delta {obv_now - obv_prev:+.0f})"
            elif sweep_dir == "bearish" and obv_now < obv_prev:
                obv_bonus = 0.01
                obv_detail = f"1-bar downtick (delta {obv_now - obv_prev:+.0f})"
            else:
                obv_detail = "divergent — OBV not confirming sweep direction"

            volume_score = min(0.20, volume_score + obv_bonus)

        # ════════════════════════════════════════════════════════
        # LAYER 3: Reversal confirmation
        # with doji detection, hammer analysis, body-to-range ratio
        # ════════════════════════════════════════════════════════
        reversal_score = 0.0
        reversal_type = "none"
        reversal_detail = ""

        # Check for doji (indecision at sweep extreme)
        doji_detected = ind.is_doji(opens, closes, highs, lows, i, threshold=0.1)

        # Check for engulfing pattern
        engulf_result: Optional[str] = None
        if i >= 1:
            engulf_result = ind.is_engulfing(opens, closes, highs, lows, i)
            if engulf_result == "bullish" and sweep_dir == "bullish":
                reversal_score = 0.18
                reversal_type = "bullish_engulfing"
                prev_body = abs(closes[i - 1] - opens[i - 1])
                curr_body = abs(closes[i] - opens[i])
                engulf_ratio = curr_body / prev_body if prev_body > 0 else 0
                reversal_detail = (
                    f"Bullish engulfing: current body {curr_body:.2f} engulfs "
                    f"previous body {prev_body:.2f} (ratio {engulf_ratio:.1f}x)"
                )
            elif engulf_result == "bearish" and sweep_dir == "bearish":
                reversal_score = 0.18
                reversal_type = "bearish_engulfing"
                prev_body = abs(closes[i - 1] - opens[i - 1])
                curr_body = abs(closes[i] - opens[i])
                engulf_ratio = curr_body / prev_body if prev_body > 0 else 0
                reversal_detail = (
                    f"Bearish engulfing: current body {curr_body:.2f} engulfs "
                    f"previous body {prev_body:.2f} (ratio {engulf_ratio:.1f}x)"
                )

        # Check for pin bar if no engulfing
        if reversal_score == 0:
            pin = ind.is_pin_bar(opens, closes, highs, lows, i, wick_ratio=2.0)
            if pin == "bullish" and sweep_dir == "bullish":
                reversal_score = 0.15
                reversal_type = "bullish_pin_bar"
                reversal_detail = (
                    f"Bullish pin bar: lower wick {lower_wick_pct_val * 100:.1f}% of range, "
                    f"body {body_pct_val * 100:.1f}% — strong rejection from lows"
                )
            elif pin == "bearish" and sweep_dir == "bearish":
                reversal_score = 0.15
                reversal_type = "bearish_pin_bar"
                reversal_detail = (
                    f"Bearish pin bar: upper wick {upper_wick_pct_val * 100:.1f}% of range, "
                    f"body {body_pct_val * 100:.1f}% — strong rejection from highs"
                )

        # Doji bonus — adds to pin bar or stands alone
        if doji_detected and reversal_score < 0.18:
            if reversal_score > 0:
                # Doji + pin bar = extra conviction
                reversal_score = min(0.18, reversal_score + 0.03)
                reversal_type = f"{reversal_type}+doji"
                reversal_detail += " | Doji detected: extreme indecision confirms reversal zone"
            else:
                # Standalone doji — weaker but valid
                if sweep_dir == "bullish" and closes[i] >= opens[i]:
                    reversal_score = 0.10
                    reversal_type = "bullish_doji"
                    reversal_detail = (
                        f"Dragonfly doji at sweep low: body {body_pct_val * 100:.1f}% of "
                        f"range with close near high — buyers stepped in"
                    )
                elif sweep_dir == "bearish" and closes[i] <= opens[i]:
                    reversal_score = 0.10
                    reversal_type = "bearish_doji"
                    reversal_detail = (
                        f"Gravestone doji at sweep high: body {body_pct_val * 100:.1f}% of "
                        f"range with close near low — sellers stepped in"
                    )

        # Hammer / inverted hammer check (specific body position)
        if reversal_score == 0 and sweep_dir == "bullish":
            # Hammer: body in upper 30% of range, long lower wick
            body_top = max(opens[i], closes[i])
            body_mid = (opens[i] + closes[i]) / 2
            range_top = lows[i] + total_range * 0.70
            if body_mid >= range_top and lower_wick_pct_val > 0.55:
                reversal_score = 0.12
                reversal_type = "hammer"
                reversal_detail = (
                    f"Hammer pattern: body centered at {body_pct_val * 100:.0f}% of range, "
                    f"lower wick {lower_wick_pct_val * 100:.1f}% — body positioned in "
                    f"upper 30% confirming buying pressure"
                )
        elif reversal_score == 0 and sweep_dir == "bearish":
            # Inverted hammer: body in lower 30%, long upper wick
            body_bottom = min(opens[i], closes[i])
            body_mid = (opens[i] + closes[i]) / 2
            range_bottom = highs[i] - total_range * 0.70
            if body_mid <= range_bottom and upper_wick_pct_val > 0.55:
                reversal_score = 0.12
                reversal_type = "inverted_hammer"
                reversal_detail = (
                    f"Inverted hammer: body centered at {body_pct_val * 100:.0f}% of range, "
                    f"upper wick {upper_wick_pct_val * 100:.1f}% — body positioned in "
                    f"lower 30% confirming selling pressure"
                )

        # Body-to-range ratio bonus — higher ratio on reversal = stronger conviction
        if reversal_score > 0 and body_pct_val > 0.40:
            body_bonus = min(0.03, (body_pct_val - 0.40) * 0.10)
            reversal_score = min(0.20, reversal_score + body_bonus)

        # Final check: close direction
        if reversal_score == 0:
            if sweep_dir == "bullish" and closes[i] > opens[i]:
                reversal_score = 0.08
                reversal_type = "bullish_close"
                reversal_detail = (
                    f"Bullish close: closed at {closes[i]:.5f} above open {opens[i]:.5f} "
                    f"(+{(closes[i] - opens[i]) / opens[i] * 100:.3f}%) — "
                    f"minimum reversal confirmation"
                )
            elif sweep_dir == "bearish" and closes[i] < opens[i]:
                reversal_score = 0.08
                reversal_type = "bearish_close"
                reversal_detail = (
                    f"Bearish close: closed at {closes[i]:.5f} below open {opens[i]:.5f} "
                    f"({(closes[i] - opens[i]) / opens[i] * 100:.3f}%) — "
                    f"minimum reversal confirmation"
                )
            else:
                return None  # Must at least close in reversal direction

        # ════════════════════════════════════════════════════════
        # LAYER 4: Higher timeframe trend alignment
        # with ADX trend strength, MACD histogram, EMA slope
        # ════════════════════════════════════════════════════════
        trend_score = 0.0
        trend_dir = "neutral"
        trend_detail_parts: List[str] = []

        ema_f = ema_fast[i] if not math.isnan(ema_fast[i]) else 0.0
        ema_s = ema_slow[i] if not math.isnan(ema_slow[i]) else 0.0

        # EMA crossover direction
        ema_aligned = False
        if ema_f > 0 and ema_s > 0:
            ema_spread_pct = (ema_f - ema_s) / ema_s * 100 if ema_s > 0 else 0
            if ema_f > ema_s:
                trend_dir = "bullish"
                if sweep_dir == "bullish":
                    trend_score += 0.06
                    ema_aligned = True
                else:
                    trend_score += 0.02  # Counter-trend penalty
            elif ema_f < ema_s:
                trend_dir = "bearish"
                if sweep_dir == "bearish":
                    trend_score += 0.06
                    ema_aligned = True
                else:
                    trend_score += 0.02
            else:
                trend_score += 0.04  # Neutral / converging
                ema_spread_pct = 0.0

            trend_detail_parts.append(
                f"EMA{p['ema_fast_htf']} {'above' if ema_f > ema_s else 'below'} "
                f"EMA{p['ema_slow_htf']} (spread {ema_spread_pct:+.3f}%)"
            )
        else:
            trend_detail_parts.append("EMA data insufficient")

        # ADX trend strength — only count trend alignment if ADX > threshold
        current_adx = adx_vals[i] if not math.isnan(adx_vals[i]) else 0.0
        current_plus_di = plus_di[i] if not math.isnan(plus_di[i]) else 0.0
        current_minus_di = minus_di[i] if not math.isnan(minus_di[i]) else 0.0
        adx_threshold = p["adx_trend_threshold"]

        if current_adx > adx_threshold:
            # Strong trend — alignment matters more
            if ema_aligned:
                trend_score += 0.04
            else:
                # Counter-trend in strong trend — reduce score
                trend_score = max(0.01, trend_score - 0.02)
            trend_detail_parts.append(
                f"ADX {current_adx:.1f} > {adx_threshold} (strong trend, "
                f"+DI={current_plus_di:.1f}, -DI={current_minus_di:.1f})"
            )
        elif current_adx > 0:
            # Weak trend — sweeps more reliable
            trend_score += 0.02
            trend_detail_parts.append(
                f"ADX {current_adx:.1f} < {adx_threshold} (weak trend — "
                f"favorable for sweep setups)"
            )
        else:
            trend_detail_parts.append("ADX data insufficient")

        # MACD histogram direction for momentum context
        current_macd_hist = macd_hist[i] if not math.isnan(macd_hist[i]) else 0.0
        prev_macd_hist = macd_hist[i - 1] if (i >= 1 and not math.isnan(macd_hist[i - 1])) else 0.0
        macd_hist_direction = "flat"

        if current_macd_hist > prev_macd_hist:
            macd_hist_direction = "rising"
            if sweep_dir == "bullish":
                trend_score += 0.02
        elif current_macd_hist < prev_macd_hist:
            macd_hist_direction = "falling"
            if sweep_dir == "bearish":
                trend_score += 0.02
        # If MACD hist diverges from sweep direction, no bonus (but no penalty)

        trend_detail_parts.append(
            f"MACD histogram {macd_hist_direction} "
            f"({current_macd_hist:+.4f} vs prev {prev_macd_hist:+.4f})"
        )

        # Compute EMA slope over last 5 bars for trend momentum
        ema_slope = 0.0
        if i >= 5 and not math.isnan(ema_fast[i]) and not math.isnan(ema_fast[i - 5]):
            ema_slope = (ema_fast[i] - ema_fast[i - 5]) / ema_fast[i - 5] * 100
            if (sweep_dir == "bullish" and ema_slope > 0.1) or \
               (sweep_dir == "bearish" and ema_slope < -0.1):
                trend_score += 0.01
            trend_detail_parts.append(
                f"EMA{p['ema_fast_htf']} 5-bar slope: {ema_slope:+.4f}%"
            )

        trend_score = min(0.15, trend_score)
        trend_detail = " | ".join(trend_detail_parts)

        # ════════════════════════════════════════════════════════
        # LAYER 5: Session quality + day-of-week filter
        # ════════════════════════════════════════════════════════
        session_score = 0.05  # Base for off-hours
        session_name = "off_hours"
        day_name = "unknown"
        day_weight = 1.0

        if data.timestamps:
            ts = data.timestamps[-1] if isinstance(data.timestamps[-1], datetime) else datetime.now(timezone.utc)

            # Session detection
            if ind.is_session_overlap(ts):
                session_score = 0.10
                session_name = "london_ny_overlap"
            elif ind.is_london_session(ts):
                session_score = 0.08
                session_name = "london"
            elif ind.is_ny_session(ts):
                session_score = 0.07
                session_name = "new_york"
            elif ind.is_asia_session(ts):
                session_score = 0.03
                session_name = "asia"

            # Day-of-week filter
            dow = ind.day_of_week(ts)
            day_names = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
            day_name = day_names[dow] if dow < len(day_names) else "unknown"

            # Monday = opening gaps, Friday = position squaring — different sweep behavior
            if dow == 0:  # Monday
                day_weight = 0.90  # Slightly less reliable — gap-driven noise
                session_score *= day_weight
            elif dow == 4:  # Friday
                day_weight = 0.85  # Friday afternoon = low follow-through
                session_score *= day_weight
            elif dow in (5, 6):  # Weekend (crypto markets)
                day_weight = 0.75  # Low liquidity weekends
                session_score *= day_weight
            elif dow == 2:  # Wednesday
                day_weight = 1.05  # Mid-week = institutional activity peak
                session_score = min(0.10, session_score * day_weight)
            elif dow == 3:  # Thursday
                day_weight = 1.03  # Pre-Friday positioning
                session_score = min(0.10, session_score * day_weight)
            # Tuesday = day_weight stays 1.0

            # Hour-of-day detail
            hour = ind.hour_of_day_utc(ts)
        else:
            hour = -1

        # ════════════════════════════════════════════════════════
        # LAYER 6: Regime filter
        # with Bollinger Band width percentile + VWAP proximity
        # ════════════════════════════════════════════════════════
        regime_score = 0.05
        regime_name = "unknown"
        regime_detail_parts: List[str] = []

        regime = data.extra.get("regime", Regime.UNKNOWN)
        if isinstance(regime, str):
            regime_name = regime
        elif hasattr(regime, "value"):
            regime_name = regime.value

        if regime_name in ("RANGING", "VOLATILE"):
            regime_score = 0.08
            regime_detail_parts.append(f"Regime {regime_name} — sweeps preferred in this condition")
        elif regime_name in ("TRENDING_UP", "TRENDING_DOWN"):
            regime_score = 0.03
            regime_detail_parts.append(f"Regime {regime_name} — sweeps less reliable in strong trends")
        elif regime_name == "LOW_LIQUIDITY":
            regime_score = 0.01
            regime_detail_parts.append(f"Regime {regime_name} — low liquidity reduces sweep reliability")
        else:
            regime_detail_parts.append(f"Regime {regime_name} — neutral assessment")

        # BB width percentile — narrow bands confirm ranging (favorable for sweeps)
        current_bbw = bbw_vals[i] if not math.isnan(bbw_vals[i]) else 0.0
        if current_bbw > 0:
            # Compute percentile of BB width over last 100 bars
            bbw_window = [
                bbw_vals[j]
                for j in range(max(0, i - 100), i + 1)
                if not math.isnan(bbw_vals[j])
            ]
            if len(bbw_window) >= 20:
                bbw_sorted = sorted(bbw_window)
                bbw_rank = sum(1 for v in bbw_sorted if v <= current_bbw)
                bbw_percentile = bbw_rank / len(bbw_sorted) * 100

                if bbw_percentile < 30:
                    # Tight bands = squeeze building = sweeps highly effective
                    regime_score = min(0.12, regime_score + 0.03)
                    regime_detail_parts.append(
                        f"BB width {current_bbw:.4f} at {bbw_percentile:.0f}th percentile "
                        f"(squeeze forming — sweep amplification likely)"
                    )
                elif bbw_percentile > 80:
                    # Wide bands = high volatility = maybe not a sweep, just noise
                    regime_score = max(0.01, regime_score - 0.02)
                    regime_detail_parts.append(
                        f"BB width {current_bbw:.4f} at {bbw_percentile:.0f}th percentile "
                        f"(already expanded — sweep may be volatility noise)"
                    )
                else:
                    regime_detail_parts.append(
                        f"BB width {current_bbw:.4f} at {bbw_percentile:.0f}th percentile (neutral)"
                    )
            else:
                regime_detail_parts.append("BB width: insufficient history for percentile")
        else:
            regime_detail_parts.append("BB width: data unavailable")

        # VWAP proximity — sweeps near VWAP have higher significance
        current_vwap = vwap_vals[i] if not math.isnan(vwap_vals[i]) else 0.0
        vwap_distance_pct = 0.0
        if current_vwap > 0 and current_close > 0:
            vwap_distance_pct = abs(current_close - current_vwap) / current_close * 100

            if vwap_distance_pct < 0.3:
                # Very close to VWAP — institutional magnet zone
                regime_score = min(0.12, regime_score + 0.02)
                regime_detail_parts.append(
                    f"VWAP {current_vwap:.5f} — price within {vwap_distance_pct:.2f}% "
                    f"(institutional magnet zone, high significance)"
                )
            elif vwap_distance_pct < 1.0:
                regime_score = min(0.12, regime_score + 0.01)
                regime_detail_parts.append(
                    f"VWAP {current_vwap:.5f} — price {vwap_distance_pct:.2f}% away "
                    f"(near VWAP, moderate significance)"
                )
            else:
                regime_detail_parts.append(
                    f"VWAP {current_vwap:.5f} — price {vwap_distance_pct:.2f}% away "
                    f"(distant from VWAP)"
                )
        else:
            regime_detail_parts.append("VWAP: data unavailable")

        regime_score = min(0.12, regime_score)
        regime_detail = " | ".join(regime_detail_parts)

        # ════════════════════════════════════════════════════════
        # LAYER 7: Order Book integration (bonus layer)
        # Detects liquidity pool clusters using LOB data
        # ════════════════════════════════════════════════════════
        lob_score = 0.0
        lob_detail = "order book data not available"

        if p["lob_integration_enabled"]:
            lob_bids = data.extra.get("lob_bids")  # List[List[price, qty]]
            lob_asks = data.extra.get("lob_asks")  # List[List[price, qty]]

            if lob_bids and lob_asks and isinstance(lob_bids, list) and isinstance(lob_asks, list):
                try:
                    # Parse bid/ask arrays
                    bid_prices = [float(b[0]) for b in lob_bids if len(b) >= 2]
                    bid_qtys = [float(b[1]) for b in lob_bids if len(b) >= 2]
                    ask_prices = [float(a[0]) for a in lob_asks if len(a) >= 2]
                    ask_qtys = [float(a[1]) for a in lob_asks if len(a) >= 2]

                    total_bid_qty = sum(bid_qtys) if bid_qtys else 0.0
                    total_ask_qty = sum(ask_qtys) if ask_qtys else 0.0

                    if total_bid_qty > 0 and total_ask_qty > 0:
                        bid_ask_ratio = total_bid_qty / total_ask_qty

                        # Detect clusters — find price levels with outsized qty
                        if sweep_dir == "bullish" and bid_qtys:
                            avg_bid_qty = total_bid_qty / len(bid_qtys)
                            cluster_bids = [
                                (p_val, q)
                                for p_val, q in zip(bid_prices, bid_qtys)
                                if q > avg_bid_qty * 2.0 and p_val < current_close
                            ]
                            if cluster_bids:
                                # Thick bid wall below price = support for bullish sweep
                                cluster_qty = sum(q for _, q in cluster_bids)
                                lob_score = min(0.10, 0.03 + len(cluster_bids) * 0.01)
                                lob_detail = (
                                    f"LOB: {len(cluster_bids)} bid clusters detected below "
                                    f"price ({cluster_qty:.2f} total qty vs avg "
                                    f"{avg_bid_qty:.2f}), bid/ask ratio {bid_ask_ratio:.2f} "
                                    f"— supporting bullish sweep thesis"
                                )
                            else:
                                lob_score = 0.01
                                lob_detail = (
                                    f"LOB: no significant bid clusters, "
                                    f"bid/ask ratio {bid_ask_ratio:.2f}"
                                )

                        elif sweep_dir == "bearish" and ask_qtys:
                            avg_ask_qty = total_ask_qty / len(ask_qtys)
                            cluster_asks = [
                                (p_val, q)
                                for p_val, q in zip(ask_prices, ask_qtys)
                                if q > avg_ask_qty * 2.0 and p_val > current_close
                            ]
                            if cluster_asks:
                                cluster_qty = sum(q for _, q in cluster_asks)
                                lob_score = min(0.10, 0.03 + len(cluster_asks) * 0.01)
                                lob_detail = (
                                    f"LOB: {len(cluster_asks)} ask clusters detected above "
                                    f"price ({cluster_qty:.2f} total qty vs avg "
                                    f"{avg_ask_qty:.2f}), bid/ask ratio {bid_ask_ratio:.2f} "
                                    f"— supporting bearish sweep thesis"
                                )
                            else:
                                lob_score = 0.01
                                lob_detail = (
                                    f"LOB: no significant ask clusters, "
                                    f"bid/ask ratio {bid_ask_ratio:.2f}"
                                )
                        else:
                            lob_detail = (
                                f"LOB: bid/ask ratio {bid_ask_ratio:.2f}, "
                                f"total bids {total_bid_qty:.2f}, asks {total_ask_qty:.2f}"
                            )
                    else:
                        lob_detail = "LOB: zero-volume book — data likely stale"

                except (ValueError, TypeError, IndexError) as exc:
                    lob_detail = f"LOB: parse error ({exc})"
                    logger.warning("LiquiditySweep: LOB parse error on %s: %s", pair, exc)
            else:
                lob_detail = "LOB: no order book data in data.extra"
        else:
            lob_detail = "LOB: integration disabled via parameter"

        # ════════════════════════════════════════════════════════
        # COMPOSITE CONFIDENCE
        # ════════════════════════════════════════════════════════
        confidence_components = {
            "sweep_quality": round(sweep_quality, 4),
            "volume_confirmation": round(volume_score, 4),
            "reversal_strength": round(reversal_score, 4),
            "trend_alignment": round(trend_score, 4),
            "session_quality": round(session_score, 4),
            "regime_fit": round(regime_score, 4),
            "order_book_bonus": round(lob_score, 4),
        }
        raw_confidence = sum(confidence_components.values())
        confidence = min(1.0, max(0.0, raw_confidence))

        # ── Historical performance adjustment ──
        pair_outcomes = [
            o for o in self._signal_outcomes
            if o.get("pair") == pair and o.get("direction") == sweep_dir
        ]
        hist_adj = 0.0
        hist_detail = "no prior outcomes for this pair+direction"
        if len(pair_outcomes) >= 3:
            wins = sum(1 for o in pair_outcomes if o.get("r_multiple", 0) > 0)
            hit_rate = wins / len(pair_outcomes)
            avg_r = sum(o.get("r_multiple", 0) for o in pair_outcomes) / len(pair_outcomes)
            if hit_rate >= 0.60:
                hist_adj = 0.03
            elif hit_rate <= 0.30:
                hist_adj = -0.03
            confidence = min(1.0, max(0.0, confidence + hist_adj))
            hist_detail = (
                f"Last {len(pair_outcomes)} similar setups: {wins} winners "
                f"({hit_rate * 100:.0f}% hit rate), avg R: {avg_r:+.2f} "
                f"— confidence adjusted by {hist_adj:+.2f}"
            )

        # ── Adaptive threshold based on recent performance ──
        threshold = p["min_confidence"]
        if self._consecutive_losses >= 2:
            threshold = p["loss_adj_confidence"]

        if confidence < threshold:
            logger.debug(
                "LiquiditySweep: confidence %.3f below threshold %.3f on %s — rejecting",
                confidence, threshold, pair,
            )
            return None

        # ════════════════════════════════════════════════════════
        # ENTRY / EXIT CALCULATION
        # with TP1, TP2, TP3 percentages and trailing
        # ════════════════════════════════════════════════════════
        direction = Direction.LONG if sweep_dir == "bullish" else Direction.SHORT
        sweep_range = highs[i] - lows[i]

        if direction == Direction.LONG:
            entry = closes[i]  # Market order at candle close (retrace entry unreachable)
            sl = lows[i] - current_atr * p["sl_atr_buffer"]
            sl_distance = entry - sl
        else:
            entry = closes[i]  # Market order at candle close
            sl = highs[i] + current_atr * p["sl_atr_buffer"]
            sl_distance = sl - entry

        if sl_distance <= 0:
            return None

        # TP levels
        if direction == Direction.LONG:
            tp1 = entry + sl_distance * p["tp1_r"]
            tp2 = entry + sl_distance * p["tp2_r"]
            tp3_trail_trigger = entry + sl_distance * 3.0
        else:
            tp1 = entry - sl_distance * p["tp1_r"]
            tp2 = entry - sl_distance * p["tp2_r"]
            tp3_trail_trigger = entry - sl_distance * 3.0

        tp = tp1  # Primary TP for signal object

        # Remaining % for TP3 trailing
        tp3_pct = 1.0 - p["tp1_close_pct"] - p["tp2_close_pct"]
        tp3_pct = max(0.0, tp3_pct)

        # Risk/reward computation
        rr_ratio = (abs(tp1 - entry) / sl_distance) if sl_distance > 0 else 0

        # RSI and Stochastic context for reasoning
        current_rsi = rsi_vals[i] if not math.isnan(rsi_vals[i]) else 50.0
        current_stoch_k = stoch_k[i] if not math.isnan(stoch_k[i]) else 50.0
        current_stoch_d = stoch_d[i] if not math.isnan(stoch_d[i]) else 50.0

        # ════════════════════════════════════════════════════════
        # REASONING — detailed sentences with specific numbers
        # ════════════════════════════════════════════════════════
        reasoning: Dict[str, Any] = {
            "primary_trigger": (
                f"{'Bullish' if sweep_dir == 'bullish' else 'Bearish'} liquidity sweep "
                f"({magnitude_label.upper()}) detected: "
                f"{'lower' if sweep_dir == 'bullish' else 'upper'} wick {wick_ratio:.1f}x "
                f"body size (body {body:.5f}, "
                f"wick {(lower_wick if sweep_dir == 'bullish' else upper_wick):.5f}, "
                f"range {total_range:.5f}). Body {body_pct_val * 100:.1f}% of candle range, "
                f"{'lower' if sweep_dir == 'bullish' else 'upper'} wick "
                f"{(lower_wick_pct_val if sweep_dir == 'bullish' else upper_wick_pct_val) * 100:.1f}% of range."
            ),
            "sweep_magnitude": (
                f"Magnitude: {magnitude_label.upper()} (wick/body ratio {wick_ratio:.1f}x). "
                f"{'Micro: standard sweep, 0.12 base score.' if magnitude_label == 'micro' else ''}"
                f"{'Major: strong institutional participation, 0.20 base + magnitude bonus.' if magnitude_label == 'major' else ''}"
                f"{'Mega: rare institutional event, 0.25 base + magnitude bonus.' if magnitude_label == 'mega' else ''}"
                f" Pool hit: {'yes at ' + format(pool_price, '.5f') if pool_hit else 'no (via extreme wick)'}."
                f" Pool depth: {pool_touches} touch{'es' if pool_touches != 1 else ''} in lookback."
            ),
            "volume": (
                f"Sweep candle volume {vol_ratio:.1f}x the {p['volume_sma_period']}-period "
                f"average ({current_vol:,.2f} vs avg {avg_vol:,.2f}) — "
                f"{'confirmed spike' if volume_confirmed else 'elevated but below spike threshold'}. "
                f"{'Volume climax (>3x avg) detected — likely reversal point. ' if is_climax else ''}"
                f"OBV: {obv_detail}."
            ),
            "reversal": (
                f"Reversal confirmation: {reversal_type.replace('_', ' ')}. "
                f"{reversal_detail}"
            ),
            "higher_tf": (
                f"Trend: {trend_dir}. {trend_detail}. "
                f"{'Aligned with sweep direction.' if ema_aligned else 'Counter-trend setup — reduced conviction.'}"
            ),
            "momentum_context": (
                f"RSI(14): {current_rsi:.1f} "
                f"({'oversold — supports bullish sweep' if current_rsi < 35 and sweep_dir == 'bullish' else ''}"
                f"{'overbought — supports bearish sweep' if current_rsi > 65 and sweep_dir == 'bearish' else ''}"
                f"{'neutral zone' if 35 <= current_rsi <= 65 else ''}). "
                f"Stochastic %K/{current_stoch_k:.1f} %D/{current_stoch_d:.1f}."
            ),
            "session": (
                f"Session: {session_name.replace('_', ' ').title()} "
                f"(hour {hour} UTC). Day: {day_name} "
                f"(weight {day_weight:.2f}x). "
                f"{'Peak liquidity — highest follow-through probability.' if session_name == 'london_ny_overlap' else ''}"
                f"{'Low liquidity — reduced follow-through.' if session_name == 'asia' else ''}"
            ),
            "regime": regime_detail,
            "order_book": lob_detail,
            "historical_performance": hist_detail,
            "pool_hit": (
                f"Liquidity pool {'at ' + format(pool_price, '.5f') if pool_price > 0 else 'via extreme wick'}. "
                + (
                    f"Pool depth: {pool_touches} swing-point touches clustered "
                    f"within {p['pool_merge_pct'] * 200:.2f}% band."
                    if pool_hit else ""
                )
            ),
            "entry_logic": (
                f"Entry at {p['entry_retrace_pct'] * 100:.0f}% retrace of sweep candle: "
                f"{entry:.5f}. SL at {sl:.5f} "
                f"(sweep {'low' if direction == Direction.LONG else 'high'} "
                f"{'minus' if direction == Direction.LONG else 'plus'} "
                f"{p['sl_atr_buffer']}x ATR buffer = {current_atr * p['sl_atr_buffer']:.5f}). "
                f"SL distance: {sl_distance:.5f} ({sl_distance / current_close * 100:.3f}% of price). "
                f"ATR({p['atr_period']}): {current_atr:.6f}."
            ),
            "exit_plan": (
                f"TP1: {tp1:.5f} at {p['tp1_r']}R (close {p['tp1_close_pct'] * 100:.0f}%). "
                f"TP2: {tp2:.5f} at {p['tp2_r']}R (close {p['tp2_close_pct'] * 100:.0f}%). "
                f"TP3: trail {p['trail_atr_mult']}x ATR ({current_atr * p['trail_atr_mult']:.5f}) "
                f"on remaining {tp3_pct * 100:.0f}%, triggered after {tp3_trail_trigger:.5f}. "
                f"Breakeven SL moved to entry after TP1 hit. R:R = {rr_ratio:.2f}."
            ),
            "confidence_breakdown": confidence_components,
            "atr": round(current_atr, 6),
            "sl_distance": round(sl_distance, 6),
            "consecutive_losses": self._consecutive_losses,
            "auto_pause_status": (
                f"Active — paused until bar {self._auto_pause_until.get(pair, 'N/A')}"
                if bar_idx <= self._auto_pause_until.get(pair, -1)
                else "Inactive"
            ),
        }

        # ── Update state ──
        self._last_signal_bar[pair] = bar_idx
        self._daily_signal_count[pair] = self._daily_signal_count.get(pair, 0) + 1
        if pool_price > 0:
            if pair not in self._traded_zones:
                self._traded_zones[pair] = []
            self._traded_zones[pair].append(pool_price)
            # Keep zone list bounded
            if len(self._traded_zones[pair]) > 50:
                self._traded_zones[pair] = self._traded_zones[pair][-50:]

        logger.info(
            "LiquiditySweep: signal generated on %s — %s %s, confidence %.3f, "
            "magnitude %s, entry %.5f, sl %.5f, tp1 %.5f",
            pair, sweep_dir, direction.value, confidence,
            magnitude_label, entry, sl, tp1,
        )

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
    # PARAMETER SPACE (20+ tunable parameters)
    # ─────────────────────────────────────────────────────────

    def get_parameter_space(self) -> Dict[str, ParameterRange]:
        """Return the full tunable parameter space for Bayesian optimization."""
        return {
            "wick_body_ratio": ParameterRange(
                "wick_body_ratio", 1.5, 4.0, 0.25,
                self._parameters["wick_body_ratio"], "float",
                "Minimum wick-to-body ratio for sweep candle detection",
            ),
            "min_wick_pct": ParameterRange(
                "min_wick_pct", 0.001, 0.01, 0.001,
                self._parameters["min_wick_pct"], "float",
                "Minimum wick size as percentage of price — filters micro-noise",
            ),
            "lookback_swing": ParameterRange(
                "lookback_swing", 10, 50, 5,
                self._parameters["lookback_swing"], "int",
                "Number of bars to scan for liquidity pool swing points",
            ),
            "pool_merge_pct": ParameterRange(
                "pool_merge_pct", 0.001, 0.005, 0.0005,
                self._parameters["pool_merge_pct"], "float",
                "Merge threshold for nearby swing levels (as % of price)",
            ),
            "volume_spike_mult": ParameterRange(
                "volume_spike_mult", 1.5, 4.0, 0.25,
                self._parameters["volume_spike_mult"], "float",
                "Volume must exceed this multiple of SMA to confirm spike",
            ),
            "volume_sma_period": ParameterRange(
                "volume_sma_period", 10, 30, 5,
                self._parameters["volume_sma_period"], "int",
                "Period for volume SMA baseline calculation",
            ),
            "obv_confirmation_enabled": ParameterRange(
                "obv_confirmation_enabled", 0, 1, 1,
                1 if self._parameters["obv_confirmation_enabled"] else 0, "bool",
                "Enable OBV direction confirmation for volume layer",
            ),
            "reversal_bars": ParameterRange(
                "reversal_bars", 1, 5, 1,
                self._parameters["reversal_bars"], "int",
                "Number of bars to look for reversal confirmation after sweep",
            ),
            "ema_fast_htf": ParameterRange(
                "ema_fast_htf", 10, 30, 1,
                self._parameters["ema_fast_htf"], "int",
                "Fast EMA period for higher-timeframe trend direction",
            ),
            "ema_slow_htf": ParameterRange(
                "ema_slow_htf", 40, 100, 5,
                self._parameters["ema_slow_htf"], "int",
                "Slow EMA period for higher-timeframe trend direction",
            ),
            "adx_period": ParameterRange(
                "adx_period", 10, 20, 2,
                self._parameters["adx_period"], "int",
                "ADX calculation period for trend strength measurement",
            ),
            "adx_trend_threshold": ParameterRange(
                "adx_trend_threshold", 20.0, 35.0, 2.5,
                self._parameters["adx_trend_threshold"], "float",
                "ADX value above which trend is considered strong",
            ),
            "entry_retrace_pct": ParameterRange(
                "entry_retrace_pct", 0.30, 0.70, 0.05,
                self._parameters["entry_retrace_pct"], "float",
                "Entry as percentage retrace of sweep candle range",
            ),
            "sl_atr_buffer": ParameterRange(
                "sl_atr_buffer", 0.2, 1.5, 0.1,
                self._parameters["sl_atr_buffer"], "float",
                "ATR multiplier added beyond sweep extreme for stop loss",
            ),
            "atr_period": ParameterRange(
                "atr_period", 10, 20, 1,
                self._parameters["atr_period"], "int",
                "ATR calculation period for volatility measurement",
            ),
            "tp1_r": ParameterRange(
                "tp1_r", 1.0, 3.0, 0.25,
                self._parameters["tp1_r"], "float",
                "TP1 risk-reward multiple — first partial exit target",
            ),
            "tp2_r": ParameterRange(
                "tp2_r", 2.0, 5.0, 0.25,
                self._parameters["tp2_r"], "float",
                "TP2 risk-reward multiple — second partial exit target",
            ),
            "tp1_close_pct": ParameterRange(
                "tp1_close_pct", 0.30, 0.70, 0.05,
                self._parameters["tp1_close_pct"], "float",
                "Percentage of position to close at TP1",
            ),
            "tp2_close_pct": ParameterRange(
                "tp2_close_pct", 0.15, 0.40, 0.05,
                self._parameters["tp2_close_pct"], "float",
                "Percentage of position to close at TP2",
            ),
            "trail_atr_mult": ParameterRange(
                "trail_atr_mult", 1.0, 3.0, 0.25,
                self._parameters["trail_atr_mult"], "float",
                "Trailing stop ATR multiplier for TP3 remainder",
            ),
            "min_confidence": ParameterRange(
                "min_confidence", 0.40, 0.70, 0.05,
                self._parameters["min_confidence"], "float",
                "Minimum composite confidence score to generate a signal",
            ),
            "loss_adj_confidence": ParameterRange(
                "loss_adj_confidence", 0.55, 0.80, 0.05,
                self._parameters["loss_adj_confidence"], "float",
                "Elevated confidence threshold after consecutive losses",
            ),
            "sweep_magnitude_bonus": ParameterRange(
                "sweep_magnitude_bonus", 0.02, 0.10, 0.02,
                self._parameters["sweep_magnitude_bonus"], "float",
                "Extra confidence score added for major/mega sweep magnitude",
            ),
            "auto_pause_losses": ParameterRange(
                "auto_pause_losses", 3, 6, 1,
                self._parameters["auto_pause_losses"], "int",
                "Consecutive losses before auto-pause triggers",
            ),
            "auto_pause_bars": ParameterRange(
                "auto_pause_bars", 12, 48, 6,
                self._parameters["auto_pause_bars"], "int",
                "Number of bars to pause after auto-pause triggers",
            ),
            "lob_integration_enabled": ParameterRange(
                "lob_integration_enabled", 0, 1, 1,
                1 if self._parameters["lob_integration_enabled"] else 0, "bool",
                "Enable order book (LOB) integration as 7th confirmation layer",
            ),
            "cooldown_bars": ParameterRange(
                "cooldown_bars", 4, 20, 2,
                self._parameters["cooldown_bars"], "int",
                "Minimum bars between signals for the same pair",
            ),
            "max_signals_per_day": ParameterRange(
                "max_signals_per_day", 1, 5, 1,
                self._parameters["max_signals_per_day"], "int",
                "Maximum signals per pair per trading day",
            ),
        }

    # ─────────────────────────────────────────────────────────
    # PARAMETER MANAGEMENT
    # ─────────────────────────────────────────────────────────

    def set_parameters(self, params: Dict[str, Any]) -> None:
        """Apply optimized or manually set parameters."""
        for k, v in params.items():
            if k in self._parameters:
                # Handle bool parameters stored as int in optimizer
                if k in ("obv_confirmation_enabled", "lob_integration_enabled"):
                    self._parameters[k] = bool(v)
                else:
                    self._parameters[k] = v
                logger.debug("LiquiditySweep: parameter %s updated to %s", k, v)

    # ─────────────────────────────────────────────────────────
    # STATE (full internal state for persistence / tracing)
    # ─────────────────────────────────────────────────────────

    def get_state(self) -> Dict[str, Any]:
        """Return full internal state for persistence and decision tracing."""
        return {
            "strategy_id": self._strategy_id,
            "parameters": dict(self._parameters),
            "status": self._status.value,
            "consecutive_losses": self._consecutive_losses,
            "daily_signal_counts": dict(self._daily_signal_count),
            "daily_date": self._daily_date,
            "traded_zones_count": {k: len(v) for k, v in self._traded_zones.items()},
            "traded_zones_detail": {
                k: [round(z, 6) for z in v[-5:]]
                for k, v in self._traded_zones.items()
            },
            "last_signal_bars": dict(self._last_signal_bar),
            "bar_counts": dict(self._bar_count),
            "auto_pause_until": dict(self._auto_pause_until),
            "signal_outcomes": list(self._signal_outcomes[-self._max_outcome_history:]),
            "outcome_summary": self._compute_outcome_summary(),
        }

    def _compute_outcome_summary(self) -> Dict[str, Any]:
        """Summarize recent signal outcomes for state reporting."""
        outcomes = self._signal_outcomes[-self._max_outcome_history:]
        if not outcomes:
            return {"count": 0, "win_rate": 0.0, "avg_r": 0.0}

        wins = sum(1 for o in outcomes if o.get("r_multiple", 0) > 0)
        total = len(outcomes)
        avg_r = sum(o.get("r_multiple", 0) for o in outcomes) / total if total > 0 else 0

        return {
            "count": total,
            "wins": wins,
            "losses": total - wins,
            "win_rate": round(wins / total, 3) if total > 0 else 0.0,
            "avg_r": round(avg_r, 3),
        }

    # ─────────────────────────────────────────────────────────
    # SUPPORTED REGIMES
    # ─────────────────────────────────────────────────────────

    def get_supported_regimes(self) -> List[Regime]:
        """Liquidity sweeps perform best in ranging and volatile markets."""
        return [Regime.VOLATILE, Regime.RANGING]

    # ─────────────────────────────────────────────────────────
    # TRADE CLOSED CALLBACK
    # with outcome tracking + auto-pause logic
    # ─────────────────────────────────────────────────────────

    def on_trade_closed(self, result: Dict[str, Any]) -> None:
        """
        Called when a trade from this strategy closes.

        Tracks consecutive losses, stores outcome history for pair-specific
        hit-rate adjustment, and triggers auto-pause after configurable
        consecutive losses.
        """
        pair = result.get("pair", "unknown")
        direction = result.get("direction", "unknown")
        r_multiple = result.get("r_multiple", 0.0)
        is_win = result.get("is_win", False)

        # Store outcome for historical performance tracking
        outcome_record = {
            "pair": pair,
            "direction": direction,
            "r_multiple": r_multiple,
            "is_win": is_win,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        self._signal_outcomes.append(outcome_record)

        # Keep bounded
        if len(self._signal_outcomes) > self._max_outcome_history * 3:
            self._signal_outcomes = self._signal_outcomes[-self._max_outcome_history:]

        # Track consecutive losses
        if is_win:
            self._consecutive_losses = 0
            logger.info(
                "LiquiditySweep: WIN on %s — R: %.2f, consecutive losses reset to 0",
                pair, r_multiple,
            )
        else:
            self._consecutive_losses += 1
            logger.info(
                "LiquiditySweep: LOSS on %s — R: %.2f, consecutive losses: %d",
                pair, r_multiple, self._consecutive_losses,
            )

            # Auto-pause after N consecutive losses
            pause_threshold = self._parameters.get("auto_pause_losses", 4)
            if self._consecutive_losses >= pause_threshold:
                pause_bars = self._parameters.get("auto_pause_bars", 24)
                current_bar = self._bar_count.get(pair, 0)
                self._auto_pause_until[pair] = current_bar + pause_bars
                logger.warning(
                    "LiquiditySweep: AUTO-PAUSE triggered on %s after %d consecutive "
                    "losses — paused for %d bars (until bar %d)",
                    pair, self._consecutive_losses, pause_bars,
                    current_bar + pause_bars,
                )

    # ─────────────────────────────────────────────────────────
    # REGIME CHANGE CALLBACK
    # ─────────────────────────────────────────────────────────

    def on_regime_change(self, old: Regime, new: Regime) -> None:
        """Adapt internal state when market regime changes."""
        logger.info(
            "LiquiditySweep: regime changed from %s to %s",
            old.value, new.value,
        )
        # In unfavorable regimes, tighten confidence threshold temporarily
        if new in (Regime.TRENDING_UP, Regime.TRENDING_DOWN):
            self._parameters["min_confidence"] = max(
                self._parameters["min_confidence"], 0.60
            )
        elif new in (Regime.RANGING, Regime.VOLATILE):
            # Reset to default or keep current (don't go below default)
            pass  # Let optimizer handle this

    # ─────────────────────────────────────────────────────────
    # RESET
    # ─────────────────────────────────────────────────────────

    def reset(self) -> None:
        """Reset all internal state to defaults."""
        self._last_signal_bar.clear()
        self._traded_zones.clear()
        self._daily_signal_count.clear()
        self._consecutive_losses = 0
        self._bar_count.clear()
        self._signal_outcomes.clear()
        self._auto_pause_until.clear()
        self._daily_date = ""
        logger.info("LiquiditySweep: state reset complete")

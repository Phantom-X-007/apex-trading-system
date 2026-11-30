"""
Throne OS -- Professional Scalping Strategy (cluster6.scalper).

Inspired by SignalEdge Elite Candle Bubble Masa Depan Scalping.
Fast 5m/15m entries with SuperTrend direction, EMA ribbon confirmation,
supply/demand zone awareness, session filtering, and tight ATR-based
position management.

Covers the SCALPING blind spot — no other strategy targets fast
intraday entries with sub-R exits and session-aware rate limiting.

Confirmation Layers:
  1. SuperTrend direction (ATR 22, mult 3.0 on HL2)
  2. EMA Ribbon alignment (EMA 20/50 stack)
  3. Candle structure (body ratio, wick rejection, engulfing)
  4. Supply/Demand zone proximity (institutional order flow)
  5. Session filter (London/NY overlap = best, Asia = skip)
  6. Momentum confirmation (RSI sweet zone, not extreme)
  7. Volume confirmation (above average)
  8. Tight position management (ATR 14 * 0.3 trailing)

Entry: At close of confirmation candle when SuperTrend is bullish/bearish
       and price is near a demand/supply zone with candle pattern.
SL: SuperTrend line + small ATR buffer
TP: 1.0-1.5R (scalping targets, quick exit)
Trail: ATR 14 * 0.3 (very tight, locks profits fast)

Registered as cluster6.scalper in the strategy manager.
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
    """Admit only ALO scalps within 20 ms, with stricter toxicity and cascade guards."""
    return _apply_throne_overlay(
        "scalping", cascade_confirmation=False, vpin_limit=Decimal("0.65"), max_rtt_ms=20, **inputs,
    )

NaN = float("nan")


class ScalpingStrategy(BaseStrategy):
    """
    Professional scalping strategy — fast entries, tight exits, session-aware.

    SuperTrend provides trend bias. EMA ribbon confirms alignment.
    Supply/demand zones give institutional context. Candle patterns
    trigger entries. Session filter avoids low-liquidity periods.
    Very tight ATR-based trailing locks profits quickly.
    """

    def __init__(self) -> None:
        super().__init__(
            strategy_id="cluster6.scalper",
            name="Professional Scalper",
            cluster="cluster6",
            description="Fast intraday scalping with SuperTrend, S/D zones, session filter, tight trailing",
        )
        self._parameters: Dict[str, Any] = {
            # ── SuperTrend ──
            "st_atr_period": 22,
            "st_multiplier": 3.0,
            "st_use_hl2": True,
            # ── EMA Ribbon ──
            "ema_fast": 20,
            "ema_slow": 50,
            # ── Candle Structure ──
            "min_body_ratio": 0.55,      # Body must be >55% of candle range
            "max_wick_ratio": 0.35,      # Opposing wick < 35% of range
            "engulfing_bonus": 0.06,     # Bonus for engulfing patterns
            # ── Supply/Demand ──
            "sd_lookback": 50,           # Bars to scan for S/D zones
            "sd_min_move_atr": 1.5,      # Min explosion size for zone
            "sd_proximity_atr": 1.0,     # Must be within 1 ATR of zone
            "sd_bonus": 0.08,            # Confidence bonus near zone
            # ── Session Filter ──
            "session_london_ny_bonus": 0.06,    # Bonus during best sessions
            "session_asia_penalty": -0.08,      # Penalty during low-vol Asia
            "session_overlap_bonus": 0.10,      # Extra bonus during L/NY overlap
            "block_asia": False,                # Hard block Asia session
            # ── Momentum ──
            "rsi_period": 14,
            "rsi_sweet_low": 35,         # RSI sweet zone lower (wider for scalping)
            "rsi_sweet_high": 65,
            "rsi_extreme_high": 78,      # Overbought rejection
            "rsi_extreme_low": 22,       # Oversold rejection
            # ── Volume ──
            "volume_sma_period": 20,
            "volume_min_ratio": 0.8,     # Volume must be at least 80% of SMA
            # ── Risk / Position Management ──
            "risk_per_trade": 0.015,     # 1.5% per scalp (smaller than swing)
            "sl_atr_mult": 0.5,          # SL = SuperTrend + 0.5 ATR buffer
            "tp_r": 1.0,                 # TP at 1R (quick scalp)
            "trail_atr_period": 14,
            "trail_atr_mult": 0.3,       # Very tight trail (30% of ATR)
            "min_rr_ratio": 0.8,         # Allow sub-1R with tight trail
            # ── Operational ──
            "cooldown_bars": 4,          # 4 bars between signals (~20 min on 5m)
            "max_daily_signals": 8,      # More signals allowed (scalping)
            "min_bars": 60,              # Minimum data bars
            "auto_pause_losses": 4,      # Pause after 4 consecutive losses
            "auto_pause_days": 1,
            "atr_period": 14,
            "min_confidence": 0.45,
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

    def generate_signal(self, data: MarketData) -> Optional[Signal]:
        """
        Main signal generation — 8 confirmation layers for scalping.
        """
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
        i = n - 1  # Current bar

        # Pre-compute ATR (used across multiple layers)
        atr_vals = ind.atr(highs, lows, closes, p["atr_period"])
        cur_atr = atr_vals[i] if not math.isnan(atr_vals[i]) else closes[i] * 0.005

        # ════════════════════════════════════════════════════
        # L1: SuperTrend Direction
        # ════════════════════════════════════════════════════
        st_line, st_dir = ind.supertrend(
            highs, lows, closes,
            atr_period=p["st_atr_period"],
            multiplier=p["st_multiplier"],
            use_hl2=p["st_use_hl2"],
        )

        if st_dir[i] == 0:
            return None

        trend_bullish = st_dir[i] == 1
        st_level = st_line[i]
        if math.isnan(st_level) or st_level <= 0:
            return None

        # SuperTrend flip detection (fresh signal bonus)
        st_flips = ind.supertrend_flip(st_dir)
        fresh_flip = st_flips[i] != 0

        # Trend strength: count consecutive bars in current direction
        st_streak = 0
        for j in range(i, max(0, i - 50), -1):
            if st_dir[j] == st_dir[i]:
                st_streak += 1
            else:
                break

        # Score: fresh flips get highest, established trends get moderate,
        # very old trends (>30 bars) get reduced (exhaustion risk)
        l1_score = 0.04
        l1_notes = [f"SuperTrend {'BULL' if trend_bullish else 'BEAR'} @ {st_level:.2f}"]

        if fresh_flip:
            l1_score = 0.14
            l1_notes.append("FRESH FLIP — highest conviction scalp entry")
        elif st_streak <= 5:
            l1_score = 0.12
            l1_notes.append(f"Young trend ({st_streak} bars)")
        elif st_streak <= 20:
            l1_score = 0.08
            l1_notes.append(f"Established trend ({st_streak} bars)")
        else:
            l1_score = 0.04
            l1_notes.append(f"Aging trend ({st_streak} bars) — exhaustion risk")

        # Distance from SuperTrend line (closer = better risk/reward for scalp)
        st_dist_atr = abs(closes[i] - st_level) / cur_atr if cur_atr > 0 else 0
        if st_dist_atr < 1.0:
            l1_score += 0.04
            l1_notes.append(f"Close to ST line ({st_dist_atr:.1f} ATR) — tight SL")
        elif st_dist_atr > 3.0:
            l1_score -= 0.04
            l1_notes.append(f"Far from ST line ({st_dist_atr:.1f} ATR) — wide SL")

        # ════════════════════════════════════════════════════
        # L2: EMA Ribbon Alignment
        # ════════════════════════════════════════════════════
        ema_fast_vals = ind.ema(closes, p["ema_fast"])
        ema_slow_vals = ind.ema(closes, p["ema_slow"])
        l2_score = 0.0
        l2_notes = []

        if not math.isnan(ema_fast_vals[i]) and not math.isnan(ema_slow_vals[i]):
            ema_aligned = (trend_bullish and ema_fast_vals[i] > ema_slow_vals[i]) or \
                          (not trend_bullish and ema_fast_vals[i] < ema_slow_vals[i])

            # EMA ribbon spread (wider = stronger trend)
            ribbon_spread = abs(ema_fast_vals[i] - ema_slow_vals[i]) / cur_atr if cur_atr > 0 else 0

            if ema_aligned:
                l2_score = 0.08
                l2_notes.append("EMA ribbon aligned with SuperTrend")
                if ribbon_spread > 1.0:
                    l2_score += 0.04
                    l2_notes.append(f"Wide ribbon spread ({ribbon_spread:.1f} ATR) — strong trend")
                elif ribbon_spread < 0.3:
                    l2_notes.append(f"Narrow ribbon ({ribbon_spread:.1f} ATR) — weak trend")
            else:
                l2_score = -0.06
                l2_notes.append("EMA ribbon AGAINST SuperTrend — caution")

            # EMA slope (rising/falling confirmation)
            if i >= 3 and not math.isnan(ema_fast_vals[i - 3]):
                ema_slope = (ema_fast_vals[i] - ema_fast_vals[i - 3]) / (cur_atr * 3) if cur_atr > 0 else 0
                if (trend_bullish and ema_slope > 0.05) or (not trend_bullish and ema_slope < -0.05):
                    l2_score += 0.03
                    l2_notes.append(f"EMA slope confirms ({ema_slope:.3f})")
                elif (trend_bullish and ema_slope < -0.02) or (not trend_bullish and ema_slope > 0.02):
                    l2_score -= 0.03
                    l2_notes.append(f"EMA slope diverges ({ema_slope:.3f})")

            # Price relative to EMAs (pullback entry = best for scalping)
            price_to_fast = (closes[i] - ema_fast_vals[i]) / cur_atr if cur_atr > 0 else 0
            if trend_bullish:
                if 0 < price_to_fast < 0.5:
                    l2_score += 0.04
                    l2_notes.append(f"Price near fast EMA ({price_to_fast:.1f} ATR) — pullback entry")
                elif price_to_fast > 2.0:
                    l2_score -= 0.03
                    l2_notes.append(f"Overextended above EMA ({price_to_fast:.1f} ATR)")
                elif price_to_fast < -0.5:
                    l2_score -= 0.04
                    l2_notes.append("Price below fast EMA — trend weakening")
            else:
                if -0.5 < price_to_fast < 0:
                    l2_score += 0.04
                    l2_notes.append(f"Price near fast EMA ({price_to_fast:.1f} ATR) — pullback entry")
                elif price_to_fast < -2.0:
                    l2_score -= 0.03
                    l2_notes.append(f"Overextended below EMA ({price_to_fast:.1f} ATR)")
                elif price_to_fast > 0.5:
                    l2_score -= 0.04
                    l2_notes.append("Price above fast EMA — trend weakening")

        # ════════════════════════════════════════════════════
        # L3: Candle Structure
        # ════════════════════════════════════════════════════
        l3_score = 0.0
        l3_notes = []

        body = closes[i] - opens[i]
        candle_range = highs[i] - lows[i]
        body_size = abs(body)

        if candle_range > 0:
            body_ratio = body_size / candle_range
            upper_wick = highs[i] - max(opens[i], closes[i])
            lower_wick = min(opens[i], closes[i]) - lows[i]

            # Bullish candle with body confirmation
            if trend_bullish and body > 0 and body_ratio >= p["min_body_ratio"]:
                l3_score = 0.10
                l3_notes.append(f"Bullish candle, body {body_ratio:.0%}")
                # Small upper wick = strong close
                if upper_wick / candle_range < p["max_wick_ratio"]:
                    l3_score += 0.03
                    l3_notes.append("Clean close (small upper wick)")
            elif not trend_bullish and body < 0 and body_ratio >= p["min_body_ratio"]:
                l3_score = 0.10
                l3_notes.append(f"Bearish candle, body {body_ratio:.0%}")
                if lower_wick / candle_range < p["max_wick_ratio"]:
                    l3_score += 0.03
                    l3_notes.append("Clean close (small lower wick)")
            else:
                l3_score = -0.05
                l3_notes.append("Weak candle structure")

            # Pin bar detection (wick rejection signal)
            if trend_bullish and lower_wick > body_size * 2 and upper_wick < candle_range * 0.15:
                l3_score += 0.06
                l3_notes.append("BULLISH PIN BAR — strong rejection wick")
            elif not trend_bullish and upper_wick > body_size * 2 and lower_wick < candle_range * 0.15:
                l3_score += 0.06
                l3_notes.append("BEARISH PIN BAR — strong rejection wick")

            # Engulfing pattern bonus
            if i > 0:
                prev_body = closes[i - 1] - opens[i - 1]
                prev_range = highs[i - 1] - lows[i - 1]
                if trend_bullish and body > 0 and prev_body < 0 and body_size > abs(prev_body):
                    l3_score += p["engulfing_bonus"]
                    l3_notes.append("BULLISH ENGULFING")
                elif not trend_bullish and body < 0 and prev_body > 0 and body_size > abs(prev_body):
                    l3_score += p["engulfing_bonus"]
                    l3_notes.append("BEARISH ENGULFING")

                # Inside bar (compression before expansion — scalp trigger)
                if highs[i] <= highs[i - 1] and lows[i] >= lows[i - 1]:
                    l3_score += 0.03
                    l3_notes.append("Inside bar — compression (pre-expansion)")

            # Doji filter (indecision = avoid)
            if body_ratio < 0.15:
                l3_score -= 0.06
                l3_notes.append(f"Doji candle (body {body_ratio:.0%}) — indecision, skip")

            # Multi-candle momentum: 3-bar sequence in direction
            if i >= 2:
                bodies = [closes[j] - opens[j] for j in range(i - 2, i + 1)]
                if trend_bullish and all(b > 0 for b in bodies):
                    l3_score += 0.04
                    l3_notes.append("3-bar bullish sequence")
                elif not trend_bullish and all(b < 0 for b in bodies):
                    l3_score += 0.04
                    l3_notes.append("3-bar bearish sequence")

        # ════════════════════════════════════════════════════
        # L4: Supply/Demand Zone Proximity
        # ════════════════════════════════════════════════════
        l4_score = 0.0
        l4_notes = []

        zones = ind.detect_supply_demand_zones(
            opens, highs, lows, closes,
            lookback=p["sd_lookback"],
            min_move_atr=p["sd_min_move_atr"],
            atr_period=p["atr_period"],
        )

        # Check if price is near a relevant zone
        near_zone = False
        if trend_bullish:
            for z_low, z_high, z_bar in zones["demand"]:
                dist = closes[i] - z_high
                if 0 <= dist <= cur_atr * p["sd_proximity_atr"]:
                    l4_score = p["sd_bonus"]
                    l4_notes.append(f"Near DEMAND zone [{z_low:.2f}-{z_high:.2f}]")
                    near_zone = True
                    break
        else:
            for z_low, z_high, z_bar in zones["supply"]:
                dist = z_low - closes[i]
                if 0 <= dist <= cur_atr * p["sd_proximity_atr"]:
                    l4_score = p["sd_bonus"]
                    l4_notes.append(f"Near SUPPLY zone [{z_low:.2f}-{z_high:.2f}]")
                    near_zone = True
                    break

        if not near_zone:
            l4_notes.append("No nearby S/D zone")

        # ════════════════════════════════════════════════════
        # L5: Session Filter
        # ════════════════════════════════════════════════════
        l5_score = 0.0
        l5_notes = []

        now = datetime.now(timezone.utc)
        in_london = ind.is_london_session(now)
        in_ny = ind.is_ny_session(now)
        in_asia = ind.is_asia_session(now)
        in_overlap = ind.is_session_overlap(now)

        if in_overlap:
            l5_score = p["session_overlap_bonus"]
            l5_notes.append("LONDON/NY OVERLAP — peak liquidity")
        elif in_london or in_ny:
            l5_score = p["session_london_ny_bonus"]
            l5_notes.append(f"{'London' if in_london else 'New York'} session")
        elif in_asia:
            if p["block_asia"]:
                return None
            l5_score = p["session_asia_penalty"]
            l5_notes.append("Asia session — reduced conviction")
        else:
            l5_notes.append("Off-session")

        # ════════════════════════════════════════════════════
        # L6: Momentum (RSI sweet zone)
        # ════════════════════════════════════════════════════
        l6_score = 0.0
        l6_notes = []

        rsi_vals = ind.rsi(closes, p["rsi_period"])
        cur_rsi = rsi_vals[i] if not math.isnan(rsi_vals[i]) else 50.0

        if trend_bullish:
            if p["rsi_sweet_low"] <= cur_rsi <= p["rsi_sweet_high"]:
                l6_score = 0.08
                l6_notes.append(f"RSI {cur_rsi:.1f} in sweet zone")
            elif cur_rsi > p["rsi_extreme_high"]:
                l6_score = -0.10
                l6_notes.append(f"RSI {cur_rsi:.1f} OVERBOUGHT — reject")
            elif cur_rsi < p["rsi_sweet_low"]:
                l6_score = 0.02
                l6_notes.append(f"RSI {cur_rsi:.1f} oversold — potential reversal")
        else:
            if p["rsi_sweet_low"] <= cur_rsi <= p["rsi_sweet_high"]:
                l6_score = 0.08
                l6_notes.append(f"RSI {cur_rsi:.1f} in sweet zone")
            elif cur_rsi < p["rsi_extreme_low"]:
                l6_score = -0.10
                l6_notes.append(f"RSI {cur_rsi:.1f} OVERSOLD — reject")
            elif cur_rsi > p["rsi_sweet_high"]:
                l6_score = 0.02
                l6_notes.append(f"RSI {cur_rsi:.1f} overbought — potential reversal")

        # Hard reject on extreme RSI
        if (trend_bullish and cur_rsi > p["rsi_extreme_high"]) or \
           (not trend_bullish and cur_rsi < p["rsi_extreme_low"]):
            return None

        # MACD confirmation
        macd_line, macd_signal, macd_hist = ind.macd(closes)
        if not math.isnan(macd_hist[i]):
            if (trend_bullish and macd_hist[i] > 0) or (not trend_bullish and macd_hist[i] < 0):
                l6_score += 0.03
                l6_notes.append(f"MACD histogram confirms ({macd_hist[i]:.4f})")
            # MACD histogram expanding (momentum accelerating)
            if i > 0 and not math.isnan(macd_hist[i - 1]):
                if trend_bullish and macd_hist[i] > macd_hist[i - 1] > 0:
                    l6_score += 0.02
                    l6_notes.append("MACD histogram expanding (acceleration)")
                elif not trend_bullish and macd_hist[i] < macd_hist[i - 1] < 0:
                    l6_score += 0.02
                    l6_notes.append("MACD histogram expanding (acceleration)")

        # Stochastic hook detection (fast scalp trigger)
        stoch_k, stoch_d = ind.stochastic(highs, lows, closes, k_period=14)
        if not math.isnan(stoch_k[i]) and not math.isnan(stoch_d[i]):
            if trend_bullish and stoch_k[i] > stoch_d[i] and stoch_k[i] < 80:
                l6_score += 0.02
                l6_notes.append(f"Stochastic bullish hook (K={stoch_k[i]:.0f})")
            elif not trend_bullish and stoch_k[i] < stoch_d[i] and stoch_k[i] > 20:
                l6_score += 0.02
                l6_notes.append(f"Stochastic bearish hook (K={stoch_k[i]:.0f})")

        # ADX trend strength
        adx_vals, _, _ = ind.adx(highs, lows, closes, period=14)
        if not math.isnan(adx_vals[i]):
            if adx_vals[i] > 25:
                l6_score += 0.03
                l6_notes.append(f"ADX {adx_vals[i]:.0f} — strong trend")
            elif adx_vals[i] < 15:
                l6_score -= 0.03
                l6_notes.append(f"ADX {adx_vals[i]:.0f} — weak/choppy, reduce size")

        # ════════════════════════════════════════════════════
        # L7: Volume Confirmation
        # ════════════════════════════════════════════════════
        l7_score = 0.0
        l7_notes = []

        vol_sma = ind.sma(volumes, p["volume_sma_period"])
        cur_vol = volumes[i]
        vol_avg = vol_sma[i] if not math.isnan(vol_sma[i]) else 1.0

        if vol_avg > 0 and cur_vol > 0:
            vol_ratio = cur_vol / vol_avg
            if vol_ratio >= 1.5:
                l7_score = 0.08
                l7_notes.append(f"Volume surge {vol_ratio:.1f}x")
            elif vol_ratio >= p["volume_min_ratio"]:
                l7_score = 0.04
                l7_notes.append(f"Volume OK {vol_ratio:.1f}x")
            else:
                l7_score = -0.04
                l7_notes.append(f"Low volume {vol_ratio:.1f}x")

        # ════════════════════════════════════════════════════
        # L8: Position Management Setup
        # ════════════════════════════════════════════════════
        trail_atr_vals = ind.atr(highs, lows, closes, p["trail_atr_period"])
        trail_atr = trail_atr_vals[i] if not math.isnan(trail_atr_vals[i]) else cur_atr

        l8_score = 0.0
        l8_notes = [f"Trail: ATR({p['trail_atr_period']}) * {p['trail_atr_mult']} = {trail_atr * p['trail_atr_mult']:.2f}"]

        # ════════════════════════════════════════════════════
        # CONFIDENCE AGGREGATION
        # ════════════════════════════════════════════════════
        cc = {
            "L1_supertrend": l1_score,
            "L2_ema_ribbon": l2_score,
            "L3_candle_structure": l3_score,
            "L4_supply_demand": l4_score,
            "L5_session": l5_score,
            "L6_momentum": l6_score,
            "L7_volume": l7_score,
            "L8_position_mgmt": l8_score,
        }

        # Pair history adjustment
        pair_adj = 0.0
        hist = self._pair_history.get(pair, {})
        if hist.get("total", 0) >= 5:
            wr = hist.get("wins", 0) / hist["total"]
            pair_adj = (wr - 0.5) * 0.15
            cc["pair_history_adj"] = pair_adj

        confidence = min(1.0, max(0.0, sum(cc.values())))

        if confidence < p["min_confidence"]:
            return None

        # ════════════════════════════════════════════════════
        # ENTRY / EXIT
        # ════════════════════════════════════════════════════
        direction = Direction.LONG if trend_bullish else Direction.SHORT
        entry = closes[i]

        # SL at SuperTrend line + buffer
        if direction == Direction.LONG:
            sl = st_level - cur_atr * p["sl_atr_mult"]
        else:
            sl = st_level + cur_atr * p["sl_atr_mult"]

        sl_dist = abs(entry - sl)
        if sl_dist <= 0:
            return None

        # Sanity: SL too far for scalping (max 3 ATR)
        if sl_dist > cur_atr * 3:
            sl = entry - cur_atr * 1.5 if direction == Direction.LONG else entry + cur_atr * 1.5
            sl_dist = abs(entry - sl)
            if sl_dist <= 0:
                return None

        tp = entry + sl_dist * p["tp_r"] if direction == Direction.LONG else entry - sl_dist * p["tp_r"]

        # R:R check
        rr = abs(tp - entry) / sl_dist if sl_dist > 0 else 0
        if rr < p["min_rr_ratio"]:
            return None

        # ════════════════════════════════════════════════════
        # REASONING
        # ════════════════════════════════════════════════════
        reasoning = {
            "primary_trigger": f"{'Bullish' if trend_bullish else 'Bearish'} SuperTrend scalp" +
                               (" — FRESH FLIP" if fresh_flip else ""),
            "L1_supertrend": "; ".join(l1_notes),
            "L2_ema_ribbon": "; ".join(l2_notes) if l2_notes else "No EMA data",
            "L3_candle": "; ".join(l3_notes) if l3_notes else "No candle data",
            "L4_supply_demand": "; ".join(l4_notes) if l4_notes else "No S/D zones",
            "L5_session": "; ".join(l5_notes),
            "L6_momentum": "; ".join(l6_notes) if l6_notes else "No RSI",
            "L7_volume": "; ".join(l7_notes) if l7_notes else "No volume",
            "L8_position_mgmt": "; ".join(l8_notes),
            "exit_plan": (
                f"SL at SuperTrend {st_level:.2f} - buffer = {sl:.5f}. "
                f"TP at {tp:.5f} ({p['tp_r']}R). "
                f"Tight trail: {trail_atr * p['trail_atr_mult']:.2f} from price."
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
            regime=Regime.UNKNOWN,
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
            "st_atr_period": (10, 30, 2, p["st_atr_period"], "int", "SuperTrend ATR period"),
            "st_multiplier": (1.5, 5.0, 0.5, p["st_multiplier"], "float", "SuperTrend ATR multiplier"),
            "ema_fast": (10, 30, 5, p["ema_fast"], "int", "Fast EMA period"),
            "ema_slow": (30, 100, 10, p["ema_slow"], "int", "Slow EMA period"),
            "min_body_ratio": (0.4, 0.7, 0.05, p["min_body_ratio"], "float", "Min candle body ratio"),
            "sd_proximity_atr": (0.5, 2.0, 0.25, p["sd_proximity_atr"], "float", "S/D zone proximity"),
            "rsi_period": (7, 21, 7, p["rsi_period"], "int", "RSI period"),
            "sl_atr_mult": (0.2, 1.0, 0.1, p["sl_atr_mult"], "float", "SL ATR buffer"),
            "tp_r": (0.8, 2.0, 0.1, p["tp_r"], "float", "TP R-multiple"),
            "trail_atr_mult": (0.1, 0.5, 0.05, p["trail_atr_mult"], "float", "Trail ATR mult"),
            "risk_per_trade": (0.005, 0.03, 0.005, p["risk_per_trade"], "float", "Risk per trade fraction"),
            "cooldown_bars": (2, 8, 1, p["cooldown_bars"], "int", "Cooldown bars"),
            "min_confidence": (0.35, 0.60, 0.05, p["min_confidence"], "float", "Min confidence"),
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
        """Track pair-level performance for confidence adjustment."""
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
                logger.warning("[Scalper] Auto-paused after %d consecutive losses until %s",
                               self._consecutive_losses, self._auto_pause_until)

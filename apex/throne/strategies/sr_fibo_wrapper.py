"""
Throne OS -- S/R + Fibonacci Strategy (cluster2.sr_fibo).

PRODUCTION DEPTH -- 8 confirmation layers, multi-timeframe S/R detection,
Fibonacci confluence scoring, reaction candle analysis, volume profile at
level, momentum confirmation, level reliability tracking, historical
performance, auto-pause.

Trades bounces and rejections at key support/resistance levels with
Fibonacci confluence. The precision strategy — waits for price to reach
a high-probability level and confirms with candle pattern + volume.
Best in ranging markets, also effective as trend pullback entries.

Confirmation Layers:
  1. S/R level detection + strength scoring (touches, recency, proximity)
  2. Fibonacci confluence (multi-swing Fib, nested levels, extension targets)
  3. Price reaction candle (engulfing, pin, doji, body quality)
  4. Volume at level (spike on test, OBV, relative volume)
  5. Multi-TF alignment (level on wider lookback, HTF trend context)
  6. Momentum confirmation (RSI zone, MACD, stochastic at level)
  7. Level reliability (prior bounces vs breaks, historical win rate at level)
  8. Session + regime + Bollinger/VWAP context

Entry/Exit:
  - Entry at close of reaction candle
  - SL beyond level + ATR buffer
  - TP1 to next S/R level (close 50%), TP2 at R-multiple (close 30%), Trail (20%)

25+ tunable parameters. Historical level tracking. Auto-pause.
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
    ParameterRange,
    Regime,
    Signal,
)

logger = logging.getLogger(__name__)

WAVE33_INFRA_UPGRADED = True
WAVE34_RESURRECTION_UPGRADED = True


def apply_wave33_infra_overlay(**inputs: Unpack[ThroneOverlayInputs]) -> dict[str, Any]:
    """Pause support/resistance fades during any O2 cascade or extreme VPIN."""
    return _apply_throne_overlay(
        "sr_fibo", cascade_confirmation=False, vpin_limit=Decimal("0.70"), **inputs,
    )

NaN = float("nan")


class SRFiboStrategy(BaseStrategy):
    """
    Production-depth S/R + Fibonacci strategy with 8 confirmation layers.

    Detects high-probability S/R levels via swing-point clustering with
    touch-count and recency weighting, confirms Fibonacci confluence from
    multiple swing pairs, validates with reaction candle quality and volume
    profile, checks momentum alignment, and tracks level reliability
    history. Auto-pauses after consecutive losses.
    """

    # ─────────────────────────────────────────────────────────
    # INIT
    # ─────────────────────────────────────────────────────────

    def __init__(self) -> None:
        super().__init__(
            strategy_id="cluster2.sr_fibo",
            name="S/R + Fibonacci",
            cluster="cluster2",
            description="Trades bounces and rejections at key S/R levels with Fibonacci confluence",
        )
        self._parameters: Dict[str, Any] = {
            # ── S/R detection ──
            "sr_lookback": 100,                # Bars for S/R scan
            "sr_merge_pct": 0.003,             # Merge levels within this % of each other
            "sr_min_touches": 2,               # Min touches to qualify level
            "sr_proximity_pct": 0.005,         # Price within this % of level = "at level"
            "sr_recency_weight": 0.7,          # Weight for recent touches vs old
            "sr_lookback_wide": 200,           # Wider lookback for multi-TF level check
            # ── Fibonacci ──
            "fib_confluence_pct": 0.002,       # Level within this % of Fib = confluence
            "fib_swing_lookback": 50,          # Bars to find swing points for Fib
            "fib_levels_checked": [0.236, 0.382, 0.5, 0.618, 0.786],
            "fib_golden_bonus": 0.03,          # Extra score for 61.8% or 38.2% hit
            # ── Reaction candle ──
            "reaction_wick_ratio": 2.0,        # Pin bar wick-to-body ratio
            "reaction_min_body_pct": 0.35,     # Min body for engulfing
            "reaction_doji_threshold": 0.10,   # Doji body < this % of range
            # ── Volume ──
            "volume_sma_period": 20,           # Volume baseline
            "volume_increase_pct": 1.3,        # Min volume increase at level
            "obv_enabled": True,               # OBV alignment check
            # ── Momentum ──
            "rsi_period": 14,                  # RSI period
            "rsi_ob_zone": 65,                 # RSI overbought zone (for short at resistance)
            "rsi_os_zone": 35,                 # RSI oversold zone (for long at support)
            "stoch_k": 14,                     # Stochastic %K
            "stoch_d": 3,                      # Stochastic %D
            # ── Entry / Exit ──
            "sl_atr_buffer": 0.5,              # ATR x this beyond level for SL
            "atr_period": 14,                  # ATR period
            "tp1_to_next": True,               # TP1 targets next S/R level
            "tp1_r_fallback": 1.5,             # TP1 R-multiple if no next level
            "tp2_r": 2.0,                      # TP2 R-multiple
            "tp1_close_pct": 0.50,             # Close 50% at TP1
            "tp2_close_pct": 0.30,             # Close 30% at TP2
            "trailing_atr_mult": 1.5,          # Trail remaining at ATR x this
            # ── Confidence ──
            "min_confidence": 0.45,
            "loss_adj_confidence": 0.55,
            # ── Rate limits ──
            "cooldown_bars": 8,
            "max_daily_signals": 3,
            "swing_lookback": 8,
            # ── Auto-pause / history ──
            "auto_pause_losses": 4,
            "hit_rate_adj_min_trades": 12,
            "hit_rate_adj_weight": 0.08,
        }

        self._last_signal_bar: Dict[str, int] = {}
        self._daily_count: Dict[str, int] = {}
        self._daily_date: str = ""
        self._consecutive_losses: int = 0
        self._bar_count: Dict[str, int] = {}
        self._auto_paused: bool = False
        self._auto_pause_until: str = ""
        self._pair_history: Dict[str, Dict[str, Any]] = {}

        # Level reliability tracking: { "level_bucket": { bounces, breaks, last_bar } }
        self._level_history: Dict[str, Dict[str, Any]] = {}

    # ─────────────────────────────────────────────────────────
    # HELPERS
    # ─────────────────────────────────────────────────────────

    def _safe(self, val: float, fallback: float = 0.0) -> float:
        if math.isnan(val) or math.isinf(val):
            return fallback
        return val

    def _score_level_strength(self, level_price: float, highs: List[float],
                               lows: List[float], closes: List[float],
                               is_support: bool, i: int) -> Dict[str, Any]:
        """
        Score a S/R level's strength based on touches, recency, and price
        reaction history.
        """
        p = self._parameters
        lookback = p["sr_lookback"]
        touch_zone = level_price * 0.003  # 0.3% zone around level

        touches = 0
        recent_touches = 0  # Last 30 bars
        rejections = 0  # Wicked through but closed inside

        for j in range(max(0, i - lookback), i):
            at_level = False
            if is_support:
                if abs(lows[j] - level_price) < touch_zone:
                    at_level = True
                    touches += 1
                    if j > i - 30:
                        recent_touches += 1
                    # Rejection: wicked below but closed above
                    if lows[j] < level_price and closes[j] > level_price:
                        rejections += 1
            else:
                if abs(highs[j] - level_price) < touch_zone:
                    at_level = True
                    touches += 1
                    if j > i - 30:
                        recent_touches += 1
                    if highs[j] > level_price and closes[j] < level_price:
                        rejections += 1

        # Score
        score = 0.0
        notes = []

        if touches >= 4:
            score = 0.18
            notes.append(f"Strong level: {touches} touches")
        elif touches >= p["sr_min_touches"]:
            score = 0.12
            notes.append(f"Valid level: {touches} touches")
        elif touches >= 1:
            score = 0.06
            notes.append(f"Weak level: only {touches} touch(es)")
        else:
            return {"score": 0.0, "touches": 0, "notes": ["No touches found"]}

        # Recency bonus
        if recent_touches >= 2:
            score += 0.04
            notes.append(f"{recent_touches} recent touches (last 30 bars)")

        # Rejection bonus (level held despite being tested)
        if rejections >= 2:
            score += 0.03
            notes.append(f"{rejections} wick rejections — level well-defended")

        return {
            "score": round(min(0.25, score), 4),
            "touches": touches,
            "recent_touches": recent_touches,
            "rejections": rejections,
            "notes": notes,
        }

    def _find_fib_confluence(self, highs: List[float], lows: List[float],
                              level_price: float, closes: List[float],
                              i: int) -> Dict[str, Any]:
        """
        Check if the S/R level aligns with any Fibonacci retracement level
        from recent swing pairs.
        """
        p = self._parameters
        fib_lookback = p["fib_swing_lookback"]
        tolerance = p["fib_confluence_pct"]
        fib_levels = p["fib_levels_checked"]

        sh = ind.swing_highs(highs, lookback=p["swing_lookback"])
        sl_pts = ind.swing_lows(lows, lookback=p["swing_lookback"])

        scan_start = max(0, i - fib_lookback)
        recent_h = [(j, sh[j]) for j in range(scan_start, i) if sh[j] is not None]
        recent_l = [(j, sl_pts[j]) for j in range(scan_start, i) if sl_pts[j] is not None]

        result = {"confluence": False, "fib_level": "none", "fib_price": 0.0,
                  "score": 0.0, "notes": []}

        if not recent_h or not recent_l:
            result["notes"].append("Insufficient swings for Fibonacci analysis")
            return result

        # Try multiple swing pairs (most recent, largest range, etc.)
        swing_pairs = []

        # Most recent swing high + low
        top_h = max(recent_h, key=lambda x: x[1])
        bot_l = min(recent_l, key=lambda x: x[1])
        if top_h[1] > bot_l[1]:
            swing_pairs.append((top_h[1], bot_l[1], "main"))

        # If we have at least 2 swing highs and lows, try second pair too
        if len(recent_h) >= 2:
            sorted_h = sorted(recent_h, key=lambda x: x[1], reverse=True)
            if sorted_h[1][1] > bot_l[1]:
                swing_pairs.append((sorted_h[1][1], bot_l[1], "alt_high"))
        if len(recent_l) >= 2:
            sorted_l = sorted(recent_l, key=lambda x: x[1])
            if top_h[1] > sorted_l[1][1]:
                swing_pairs.append((top_h[1], sorted_l[1][1], "alt_low"))

        best_match = None
        for swing_h, swing_l, label in swing_pairs:
            fibs = ind.fibonacci_levels(swing_h, swing_l)
            for fl in fib_levels:
                fl_key = str(fl)
                if fl_key in fibs:
                    fib_price = fibs[fl_key]
                    distance_pct = abs(level_price - fib_price) / level_price if level_price > 0 else 999
                    if distance_pct < tolerance:
                        if best_match is None or distance_pct < best_match["distance"]:
                            best_match = {
                                "fib_level": f"{fl*100:.1f}%",
                                "fib_price": fib_price,
                                "distance": distance_pct,
                                "label": label,
                            }

        if best_match:
            result["confluence"] = True
            result["fib_level"] = best_match["fib_level"]
            result["fib_price"] = best_match["fib_price"]
            result["score"] = 0.12

            # Golden ratio bonus (38.2% and 61.8%)
            if best_match["fib_level"] in ("38.2%", "61.8%"):
                result["score"] += p["fib_golden_bonus"]
                result["notes"].append(
                    f"Golden ratio {best_match['fib_level']} confluence at {best_match['fib_price']:.5f}"
                )
            else:
                result["notes"].append(
                    f"Fib {best_match['fib_level']} confluence at {best_match['fib_price']:.5f}"
                )

            # Multi-swing pair confirmation
            matching_pairs = sum(1 for sh, sl, _ in swing_pairs
                                 for fl in fib_levels
                                 if str(fl) in ind.fibonacci_levels(sh, sl) and
                                 abs(level_price - ind.fibonacci_levels(sh, sl)[str(fl)]) / level_price < tolerance * 2)
            if matching_pairs >= 2:
                result["score"] += 0.03
                result["notes"].append(f"Fib confluence from {matching_pairs} swing pairs")
        else:
            result["score"] = 0.03
            result["notes"].append("No Fibonacci confluence found")

        result["score"] = round(min(0.20, result["score"]), 4)
        return result

    def _score_reaction_candle(self, opens: List[float], closes: List[float],
                                highs: List[float], lows: List[float],
                                level_dir: str, i: int) -> Dict[str, Any]:
        """Score the reaction candle at the S/R level."""
        p = self._parameters
        result = {"score": 0.0, "type": "none", "notes": []}

        engulf = ind.is_engulfing(opens, closes, highs, lows, i)
        pin = ind.is_pin_bar(opens, closes, highs, lows, i, wick_ratio=p["reaction_wick_ratio"])
        doji = ind.is_doji(opens, closes, highs, lows, i, threshold=p["reaction_doji_threshold"])
        body_pct = ind.candle_body_pct(opens, closes, highs, lows, i)

        expected = "bullish" if level_dir == "bullish" else "bearish"

        # Engulfing (strongest reaction)
        if engulf in (expected, f"{expected}_engulfing"):
            if body_pct >= p["reaction_min_body_pct"]:
                result["score"] = 0.18
                result["type"] = f"{expected}_engulfing"
                result["notes"].append(
                    f"{expected.title()} engulfing with {body_pct*100:.0f}% body — strong rejection"
                )
            else:
                result["score"] = 0.10
                result["type"] = f"weak_{expected}_engulfing"
                result["notes"].append(f"Engulfing but body only {body_pct*100:.0f}%")

        # Pin bar
        if result["score"] < 0.14 and pin == expected:
            if expected == "bullish":
                wick = ind.lower_wick_pct(opens, closes, highs, lows, i)
            else:
                wick = ind.upper_wick_pct(opens, closes, highs, lows, i)
            result["score"] = 0.15
            result["type"] = f"{expected}_pin_bar"
            result["notes"].append(
                f"{expected.title()} pin bar with {wick*100:.0f}% rejection wick"
            )

        # Doji at level (indecision, potential reversal)
        if result["score"] < 0.08 and doji:
            result["score"] = 0.08
            result["type"] = "doji"
            result["notes"].append("Doji at level — indecision, wait for next bar ideally")

        # Simple directional close
        if result["score"] == 0:
            bullish_close = closes[i] > opens[i] and expected == "bullish"
            bearish_close = closes[i] < opens[i] and expected == "bearish"
            if (bullish_close or bearish_close) and body_pct >= p["reaction_min_body_pct"]:
                result["score"] = 0.06
                result["type"] = f"{expected}_close"
                result["notes"].append(f"Directional close ({body_pct*100:.0f}% body)")
            else:
                return result  # No valid reaction

        result["score"] = round(min(0.20, result["score"]), 4)
        return result

    def _get_level_reliability(self, level_price: float, pair: str) -> Dict[str, Any]:
        """Check historical reliability of this price level."""
        bucket = f"{pair}_{round(level_price, 4)}"
        hist = self._level_history.get(bucket)
        if not hist or hist.get("total", 0) < 3:
            return {"score": 0.05, "notes": ["Insufficient level history"]}

        total = hist["total"]
        bounces = hist.get("bounces", 0)
        reliability = bounces / total if total > 0 else 0.5

        score = 0.0
        notes = []
        if reliability >= 0.7:
            score = 0.10
            notes.append(f"Level reliability: {bounces}/{total} bounces ({reliability*100:.0f}%)")
        elif reliability >= 0.5:
            score = 0.06
            notes.append(f"Level reliability: {bounces}/{total} bounces ({reliability*100:.0f}%)")
        else:
            score = 0.02
            notes.append(f"Low reliability: only {bounces}/{total} bounces ({reliability*100:.0f}%)")

        return {"score": round(min(0.12, score), 4), "notes": notes}

    def _get_pair_hit_rate_adj(self, pair: str) -> float:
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
        pair = data.pair
        n = data.bar_count
        if n < 80:
            return None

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
        rsi_vals = ind.rsi(closes, p["rsi_period"])
        stoch_k, stoch_d = ind.stochastic(highs, lows, closes, p["stoch_k"], p["stoch_d"])
        macd_line, macd_sig, macd_hist = ind.macd(closes, 12, 26, 9)
        obv_vals = ind.obv(closes, volumes)
        vol_sma = ind.sma(volumes, p["volume_sma_period"])
        bb_upper, bb_mid, bb_lower = ind.bollinger(closes, 20, 2.0)
        vwap_vals = ind.vwap(highs, lows, closes, volumes)
        sups, ress = ind.support_resistance(
            highs, lows, closes, lookback=p["sr_lookback"], merge_pct=p["sr_merge_pct"]
        )

        cur_atr = self._safe(atr_vals[i], closes[i] * 0.005)
        cur_rsi = self._safe(rsi_vals[i], 50)
        cur_stoch_k = self._safe(stoch_k[i], 50)
        cur_stoch_d = self._safe(stoch_d[i], 50)
        cur_macd_h = self._safe(macd_hist[i])
        cur_vol_sma = self._safe(vol_sma[i], 1)

        if cur_atr <= 0:
            return None

        # ═════════════════════════════════════════════════════
        # LAYER 1: S/R LEVEL DETECTION + STRENGTH SCORING
        # ═════════════════════════════════════════════════════

        proximity = p["sr_proximity_pct"]
        nearest_sup = max(
            [s for s in sups if s < closes[i] and abs(closes[i] - s) / closes[i] < proximity * 3],
            default=0
        )
        nearest_res = min(
            [r for r in ress if r > closes[i] and abs(r - closes[i]) / closes[i] < proximity * 3],
            default=0
        )

        # Determine if price is AT a level
        level_dir: Optional[str] = None
        level_price: float = 0.0
        at_support = nearest_sup > 0 and abs(closes[i] - nearest_sup) / closes[i] < proximity
        at_resistance = nearest_res > 0 and abs(nearest_res - closes[i]) / closes[i] < proximity

        if at_support:
            level_dir = "bullish"
            level_price = nearest_sup
        elif at_resistance:
            level_dir = "bearish"
            level_price = nearest_res

        if level_dir is None:
            return None

        # Score level strength
        level_info = self._score_level_strength(
            level_price, highs, lows, closes, is_support=(level_dir == "bullish"), i=i
        )
        l1_score = level_info["score"]
        l1_notes = level_info["notes"]

        if l1_score < 0.06:
            return None

        # ═════════════════════════════════════════════════════
        # LAYER 2: FIBONACCI CONFLUENCE
        # ═════════════════════════════════════════════════════

        fib_info = self._find_fib_confluence(highs, lows, level_price, closes, i)
        l2_score = fib_info["score"]
        l2_notes = fib_info["notes"]

        # ═════════════════════════════════════════════════════
        # LAYER 3: PRICE REACTION CANDLE
        # ═════════════════════════════════════════════════════

        reaction_info = self._score_reaction_candle(opens, closes, highs, lows, level_dir, i)
        l3_score = reaction_info["score"]
        l3_notes = reaction_info["notes"]

        if l3_score < 0.04:
            return None  # No valid reaction candle

        # ═════════════════════════════════════════════════════
        # LAYER 4: VOLUME AT LEVEL
        # ═════════════════════════════════════════════════════

        l4_score = 0.0
        l4_notes = []

        vol_ratio = volumes[i] / cur_vol_sma if cur_vol_sma > 0 else 1.0

        if vol_ratio > p["volume_increase_pct"] * 1.5:
            l4_score = 0.12
            l4_notes.append(f"Strong volume at level: {vol_ratio:.1f}x average")
        elif vol_ratio > p["volume_increase_pct"]:
            l4_score = 0.08
            l4_notes.append(f"Elevated volume at level: {vol_ratio:.1f}x average")
        elif vol_ratio > 1.0:
            l4_score = 0.04
            l4_notes.append(f"Normal volume: {vol_ratio:.1f}x average")
        else:
            l4_score = 0.01
            l4_notes.append(f"Low volume: {vol_ratio:.1f}x — weak reaction")

        # OBV alignment
        if p["obv_enabled"] and i >= 5:
            obv_slope = obv_vals[i] - obv_vals[i - 5]
            obv_aligned = (level_dir == "bullish" and obv_slope > 0) or \
                          (level_dir == "bearish" and obv_slope < 0)
            if obv_aligned:
                l4_score += 0.03
                l4_notes.append("OBV confirms reaction direction")
            else:
                l4_notes.append("OBV not aligned with reaction")

        # Volume climax check (very high volume at level = potential reversal power)
        if vol_ratio > 3.0:
            l4_score += 0.02
            l4_notes.append("Volume climax at level — strong institutional interest")

        l4_score = round(min(0.18, l4_score), 4)

        # ═════════════════════════════════════════════════════
        # LAYER 5: MULTI-TF ALIGNMENT
        # ═════════════════════════════════════════════════════

        l5_score = 0.0
        l5_notes = []

        # Check if level is visible on wider lookback
        sups_wide, ress_wide = ind.support_resistance(
            highs, lows, closes,
            lookback=min(n - 1, p["sr_lookback_wide"]),
            merge_pct=p["sr_merge_pct"] * 2
        )
        wide_levels = sups_wide + ress_wide
        level_on_htf = any(
            abs(wl - level_price) / closes[i] < p["sr_merge_pct"] * 2
            for wl in wide_levels
        )

        if level_on_htf:
            l5_score = 0.10
            l5_notes.append(
                f"Level {level_price:.5f} visible on {p['sr_lookback_wide']}-bar lookback"
            )
        else:
            l5_score = 0.03
            l5_notes.append("Level only visible on primary timeframe")

        # HTF trend context from data.extra
        htf_trend = data.extra.get("htf_trend", "")
        if htf_trend:
            if (level_dir == "bullish" and htf_trend == "bullish") or \
               (level_dir == "bearish" and htf_trend == "bearish"):
                l5_score += 0.03
                l5_notes.append("HTF trend aligned with level reaction")
            elif htf_trend:
                l5_notes.append(f"HTF trend: {htf_trend} (counter to reaction)")

        # BB position at level
        bb_u = self._safe(bb_upper[i])
        bb_l = self._safe(bb_lower[i])
        if bb_u > bb_l > 0:
            if level_dir == "bullish" and abs(closes[i] - bb_l) / closes[i] < 0.005:
                l5_score += 0.02
                l5_notes.append("At lower Bollinger Band — BB supports bounce")
            elif level_dir == "bearish" and abs(bb_u - closes[i]) / closes[i] < 0.005:
                l5_score += 0.02
                l5_notes.append("At upper Bollinger Band — BB supports rejection")

        l5_score = round(min(0.15, l5_score), 4)

        # ═════════════════════════════════════════════════════
        # LAYER 6: MOMENTUM CONFIRMATION
        # ═════════════════════════════════════════════════════

        l6_score = 0.0
        l6_notes = []

        # RSI at appropriate zone
        if level_dir == "bullish":
            if cur_rsi <= p["rsi_os_zone"]:
                l6_score += 0.06
                l6_notes.append(f"RSI {cur_rsi:.1f} in oversold zone — bounce setup")
            elif cur_rsi <= 50:
                l6_score += 0.03
                l6_notes.append(f"RSI {cur_rsi:.1f} below 50 — room to bounce")
            else:
                l6_notes.append(f"RSI {cur_rsi:.1f} — not oversold for bounce")
        else:
            if cur_rsi >= p["rsi_ob_zone"]:
                l6_score += 0.06
                l6_notes.append(f"RSI {cur_rsi:.1f} in overbought zone — rejection setup")
            elif cur_rsi >= 50:
                l6_score += 0.03
                l6_notes.append(f"RSI {cur_rsi:.1f} above 50 — room to fall")
            else:
                l6_notes.append(f"RSI {cur_rsi:.1f} — not overbought for rejection")

        # Stochastic at level
        if level_dir == "bullish" and cur_stoch_k < 30:
            l6_score += 0.03
            l6_notes.append(f"Stochastic oversold: %K {cur_stoch_k:.1f}")
            if i >= 1 and ind.crossover(stoch_k, stoch_d, i):
                l6_score += 0.02
                l6_notes.append("Stochastic bullish crossover at support")
        elif level_dir == "bearish" and cur_stoch_k > 70:
            l6_score += 0.03
            l6_notes.append(f"Stochastic overbought: %K {cur_stoch_k:.1f}")
            if i >= 1 and ind.crossunder(stoch_k, stoch_d, i):
                l6_score += 0.02
                l6_notes.append("Stochastic bearish crossover at resistance")

        # MACD histogram direction
        if i >= 1:
            prev_hist = self._safe(macd_hist[i - 1])
            if level_dir == "bullish" and cur_macd_h > prev_hist:
                l6_score += 0.02
                l6_notes.append("MACD histogram turning up")
            elif level_dir == "bearish" and cur_macd_h < prev_hist:
                l6_score += 0.02
                l6_notes.append("MACD histogram turning down")

        l6_score = round(min(0.15, l6_score), 4)

        # ═════════════════════════════════════════════════════
        # LAYER 7: LEVEL RELIABILITY HISTORY
        # ═════════════════════════════════════════════════════

        reliability_info = self._get_level_reliability(level_price, pair)
        l7_score = reliability_info["score"]
        l7_notes = reliability_info["notes"]

        # ═════════════════════════════════════════════════════
        # LAYER 8: SESSION + REGIME + CONTEXT
        # ═════════════════════════════════════════════════════

        l8_score = 0.0
        l8_notes = []

        session_name = "off_hours"
        if data.timestamps:
            ts = data.timestamps[-1] if isinstance(data.timestamps[-1], datetime) else datetime.now(timezone.utc)
            if ind.is_session_overlap(ts):
                l8_score += 0.04
                session_name = "london_ny_overlap"
            elif ind.is_london_session(ts):
                l8_score += 0.03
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

        regime_name = str(data.extra.get("regime", "UNKNOWN"))
        if hasattr(data.extra.get("regime"), "value"):
            regime_name = data.extra["regime"].value

        if regime_name == "RANGING":
            l8_score += 0.06
            l8_notes.append("Regime RANGING — ideal for S/R bounces")
        elif regime_name in ("TRENDING_UP", "TRENDING_DOWN"):
            trend_aligned = (level_dir == "bullish" and regime_name == "TRENDING_UP") or \
                            (level_dir == "bearish" and regime_name == "TRENDING_DOWN")
            if trend_aligned:
                l8_score += 0.04
                l8_notes.append(f"Regime {regime_name} — pullback to support in trend")
            else:
                l8_score += 0.01
                l8_notes.append(f"Regime {regime_name} — counter-trend level test")
        elif regime_name == "VOLATILE":
            l8_score += 0.02
            l8_notes.append("Regime VOLATILE — levels may break, use tight stops")
        else:
            l8_notes.append(f"Regime: {regime_name}")

        # VWAP alignment
        cur_vwap = self._safe(vwap_vals[i])
        if cur_vwap > 0:
            vwap_confluent = abs(cur_vwap - level_price) / closes[i] < 0.003
            if vwap_confluent:
                l8_score += 0.02
                l8_notes.append("VWAP confluent with S/R level — extra strength")

        l8_score = round(min(0.12, l8_score), 4)

        # ═════════════════════════════════════════════════════
        # CONFIDENCE AGGREGATION
        # ═════════════════════════════════════════════════════

        pair_adj = self._get_pair_hit_rate_adj(pair)

        cc = {
            "level_strength": l1_score,
            "fib_confluence": l2_score,
            "reaction_candle": l3_score,
            "volume_at_level": l4_score,
            "multi_tf_alignment": l5_score,
            "momentum": l6_score,
            "level_reliability": l7_score,
            "session_regime": l8_score,
        }

        if pair_adj != 0:
            cc["pair_history_adj"] = pair_adj

        confidence = min(1.0, max(0.0, sum(cc.values()) + pair_adj))

        threshold = p["loss_adj_confidence"] if self._consecutive_losses >= 2 else p["min_confidence"]
        if confidence < threshold:
            return None

        # ═════════════════════════════════════════════════════
        # ENTRY / EXIT
        # ═════════════════════════════════════════════════════

        direction = Direction.LONG if level_dir == "bullish" else Direction.SHORT
        entry = closes[i]

        if direction == Direction.LONG:
            sl = level_price - cur_atr * p["sl_atr_buffer"]
        else:
            sl = level_price + cur_atr * p["sl_atr_buffer"]

        sl_dist = abs(entry - sl)
        if sl_dist <= 0:
            return None

        # TP1: target next level or R-multiple
        if p["tp1_to_next"]:
            if direction == Direction.LONG and nearest_res > 0:
                tp1 = nearest_res
            elif direction == Direction.SHORT and nearest_sup > 0:
                tp1 = nearest_sup
            else:
                tp1 = entry + sl_dist * p["tp1_r_fallback"] if direction == Direction.LONG \
                    else entry - sl_dist * p["tp1_r_fallback"]
        else:
            tp1 = entry + sl_dist * p["tp1_r_fallback"] if direction == Direction.LONG \
                else entry - sl_dist * p["tp1_r_fallback"]

        tp2 = entry + sl_dist * p["tp2_r"] if direction == Direction.LONG \
            else entry - sl_dist * p["tp2_r"]
        tp = tp1

        # R:R sanity
        tp1_dist = abs(tp1 - entry)
        if tp1_dist / sl_dist < 0.8:
            tp = entry + sl_dist * p["tp1_r_fallback"] if direction == Direction.LONG \
                else entry - sl_dist * p["tp1_r_fallback"]

        # ═════════════════════════════════════════════════════
        # REASONING
        # ═════════════════════════════════════════════════════

        primary = f"{'Bullish bounce off support' if level_dir == 'bullish' else 'Bearish rejection at resistance'} @ {level_price:.5f}"
        if fib_info["confluence"]:
            primary += f" (Fib {fib_info['fib_level']} confluence)"

        reasoning = {
            "primary_trigger": primary,
            "L1_level": "; ".join(l1_notes) if l1_notes else "Level data unavailable",
            "L2_fibonacci": "; ".join(l2_notes) if l2_notes else "No Fib analysis",
            "L3_reaction": "; ".join(l3_notes) if l3_notes else reaction_info["type"],
            "L4_volume": "; ".join(l4_notes) if l4_notes else "No volume data",
            "L5_multi_tf": "; ".join(l5_notes) if l5_notes else "No multi-TF data",
            "L6_momentum": "; ".join(l6_notes) if l6_notes else "No momentum data",
            "L7_reliability": "; ".join(l7_notes) if l7_notes else "No level history",
            "L8_context": "; ".join(l8_notes) if l8_notes else session_name,
            "exit_plan": (
                f"SL at {sl:.5f} (beyond level + {p['sl_atr_buffer']}x ATR). "
                f"TP1 at {tp1:.5f} ({'next level' if p['tp1_to_next'] else str(p['tp1_r_fallback']) + 'R'}, "
                f"close {p['tp1_close_pct']*100:.0f}%). "
                f"TP2 at {tp2:.5f} ({p['tp2_r']}R, close {p['tp2_close_pct']*100:.0f}%). "
                f"Trail at {p['trailing_atr_mult']}x ATR."
            ),
            "confidence_breakdown": cc,
        }

        self._last_signal_bar[pair] = bar_idx
        self._daily_count[pair] = self._daily_count.get(pair, 0) + 1

        return self._make_signal(
            direction=direction, pair=pair, entry=entry, sl=sl, tp=tp,
            confidence=confidence,
            regime=Regime(regime_name) if regime_name in [r.value for r in Regime] else Regime.UNKNOWN,
            reasoning=reasoning, market=data.market, broker=data.broker,
        )

    # ─────────────────────────────────────────────────────────
    # PARAMETER SPACE (25+ tunable)
    # ─────────────────────────────────────────────────────────

    def get_parameter_space(self) -> Dict[str, ParameterRange]:
        p = self._parameters
        return {k: ParameterRange(k, *v) for k, v in {
            "sr_lookback": (50, 200, 10, p["sr_lookback"], "int", "S/R scan lookback"),
            "sr_merge_pct": (0.001, 0.008, 0.001, p["sr_merge_pct"], "float", "S/R merge %"),
            "sr_min_touches": (1, 5, 1, p["sr_min_touches"], "int", "Min S/R touches"),
            "sr_proximity_pct": (0.002, 0.010, 0.001, p["sr_proximity_pct"], "float", "S/R proximity %"),
            "fib_confluence_pct": (0.001, 0.005, 0.0005, p["fib_confluence_pct"], "float", "Fib confluence tolerance"),
            "fib_golden_bonus": (0.01, 0.06, 0.01, p["fib_golden_bonus"], "float", "Golden ratio bonus"),
            "reaction_wick_ratio": (1.5, 3.0, 0.25, p["reaction_wick_ratio"], "float", "Pin bar wick ratio"),
            "reaction_min_body_pct": (0.25, 0.50, 0.05, p["reaction_min_body_pct"], "float", "Min reaction body %"),
            "volume_increase_pct": (1.1, 2.0, 0.1, p["volume_increase_pct"], "float", "Volume increase threshold"),
            "rsi_period": (10, 20, 2, p["rsi_period"], "int", "RSI period"),
            "rsi_ob_zone": (60, 80, 5, p["rsi_ob_zone"], "int", "RSI overbought zone"),
            "rsi_os_zone": (20, 40, 5, p["rsi_os_zone"], "int", "RSI oversold zone"),
            "sl_atr_buffer": (0.2, 1.5, 0.1, p["sl_atr_buffer"], "float", "SL ATR buffer"),
            "atr_period": (10, 20, 1, p["atr_period"], "int", "ATR period"),
            "tp1_r_fallback": (1.0, 2.5, 0.25, p["tp1_r_fallback"], "float", "TP1 R fallback"),
            "tp2_r": (1.5, 4.0, 0.25, p["tp2_r"], "float", "TP2 R-multiple"),
            "trailing_atr_mult": (1.0, 3.0, 0.25, p["trailing_atr_mult"], "float", "Trail ATR mult"),
            "min_confidence": (0.40, 0.70, 0.05, p["min_confidence"], "float", "Min confidence"),
            "loss_adj_confidence": (0.55, 0.80, 0.05, p["loss_adj_confidence"], "float", "After-loss confidence"),
            "cooldown_bars": (4, 20, 2, p["cooldown_bars"], "int", "Cooldown bars"),
            "max_daily_signals": (1, 5, 1, p["max_daily_signals"], "int", "Max daily signals"),
            "swing_lookback": (5, 15, 1, p["swing_lookback"], "int", "Swing lookback"),
            "sr_lookback_wide": (100, 300, 25, p["sr_lookback_wide"], "int", "Wide S/R lookback"),
            "auto_pause_losses": (2, 6, 1, p["auto_pause_losses"], "int", "Losses for pause"),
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
            "pair_history": {
                pair: {"total": h["total"], "wins": h["wins"],
                       "hit_rate": round(h["wins"] / max(1, h["total"]), 3)}
                for pair, h in self._pair_history.items()
            },
        }

    def get_supported_regimes(self) -> List[Regime]:
        return [Regime.RANGING, Regime.TRENDING_UP, Regime.TRENDING_DOWN]

    def on_trade_closed(self, result: Dict[str, Any]) -> None:
        is_win = result.get("is_win", False)
        self._consecutive_losses = 0 if is_win else self._consecutive_losses + 1

        if self._consecutive_losses >= self._parameters["auto_pause_losses"]:
            self._auto_paused = True
            from datetime import timedelta
            pause_until = datetime.now(timezone.utc) + timedelta(hours=24)
            self._auto_pause_until = pause_until.strftime("%Y-%m-%d")
            logger.warning(f"[SRFibo] Auto-paused after {self._consecutive_losses} losses")

        pair = result.get("pair", "unknown")
        if pair not in self._pair_history:
            self._pair_history[pair] = {"total": 0, "wins": 0, "total_r": 0.0}
        hist = self._pair_history[pair]
        hist["total"] += 1
        if is_win:
            hist["wins"] += 1
        hist["total_r"] += result.get("r_multiple", 0)

        # Update level reliability
        level = result.get("level_price", result.get("entry", 0))
        if level:
            bucket = f"{pair}_{round(level, 4)}"
            if bucket not in self._level_history:
                self._level_history[bucket] = {"total": 0, "bounces": 0}
            self._level_history[bucket]["total"] += 1
            if is_win:
                self._level_history[bucket]["bounces"] += 1

    def reset(self) -> None:
        self._last_signal_bar.clear()
        self._daily_count.clear()
        self._consecutive_losses = 0
        self._bar_count.clear()
        self._auto_paused = False
        self._auto_pause_until = ""
        self._pair_history.clear()
        self._level_history.clear()

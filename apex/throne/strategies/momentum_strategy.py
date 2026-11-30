"""
Throne OS -- Momentum Strategy (cluster1.momentum).

PRODUCTION DEPTH -- 8 confirmation layers, multi-period ROC analysis,
RSI divergence detection, momentum ignition scoring, MACD confirmation,
volume profile, trend alignment, historical tracking, auto-pause.

Catches acceleration in price movement and rides the wave until exhaustion.
The aggressive strategy in the cluster1 family. Multi-period momentum
measurement + RSI sweet-spot entry + divergence protection + volume
confirmation + ignition detection from compression.

Confirmation Layers:
  1. ROC acceleration + multi-period momentum alignment (5/14/21 bar ROC)
  2. RSI sweet spot + RSI slope + RSI momentum zone
  3. RSI divergence filter (bullish/bearish + hidden divergence)
  4. Volume profile (surge, OBV direction, acceleration, climax warning)
  5. Momentum ignition (explosive break from flat, compression release)
  6. MACD + Stochastic confirmation (histogram expanding, stoch hook)
  7. Trend alignment (EMA stack, ADX, higher TF bias)
  8. Session + regime + Bollinger/VWAP context

Entry/Exit:
  - Entry at close of momentum bar
  - SL below recent swing + ATR buffer
  - TP1 at 1.5R (close 40%), TP2 at 2.5R (close 30%), Trail (30%)
  - Breakeven after TP1

25+ tunable parameters via get_parameter_space().
Historical performance tracking with pair-specific confidence adjustment.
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
    """Require a same-side O2 cascade to confirm momentum continuation."""
    return _apply_throne_overlay(
        "momentum", cascade_confirmation=True, vpin_limit=Decimal("0.80"), **inputs,
    )

NaN = float("nan")


class MomentumStrategy(BaseStrategy):
    """
    Production-depth momentum strategy with 8 confirmation layers.

    Measures multi-period rate-of-change acceleration, validates with RSI
    sweet-spot and divergence filter, confirms with volume surge and MACD
    expansion, detects ignition from compression, and aligns with trend.
    Historical outcome tracking adjusts confidence per pair. Auto-pauses
    after consecutive losses.
    """

    # ─────────────────────────────────────────────────────────
    # INIT
    # ─────────────────────────────────────────────────────────

    def __init__(self) -> None:
        super().__init__(
            strategy_id="cluster1.momentum",
            name="Momentum",
            cluster="cluster1",
            description="Catches acceleration in price movement, exits on exhaustion",
        )
        self._parameters: Dict[str, Any] = {
            # ── ROC momentum ──
            "roc_fast": 5,                     # Fast ROC period (short-term burst)
            "roc_medium": 14,                  # Medium ROC period (primary)
            "roc_slow": 21,                    # Slow ROC period (trend momentum)
            "roc_threshold": 1.5,              # Min ROC to consider momentum
            "roc_accel_threshold": 0.3,        # Min ROC acceleration (current - previous)
            "roc_alignment_bonus": 0.04,       # Bonus when all 3 ROC periods align
            # ── RSI ──
            "rsi_period": 14,                  # RSI period
            "rsi_sweet_low": 45,               # Sweet spot lower bound (bullish)
            "rsi_sweet_high": 70,              # Sweet spot upper bound (bullish)
            "rsi_extreme": 75,                 # Overbought rejection threshold
            "rsi_slope_bars": 3,               # Bars to measure RSI slope
            "rsi_slope_min": 2.0,              # Min RSI slope (points per bar)
            # ── Divergence ──
            "div_lookback": 30,                # Bars to scan for divergence
            "div_swing_lookback": 8,           # Swing detection lookback for divergence
            "div_hidden_enabled": True,        # Check hidden divergence
            # ── Volume ──
            "volume_sma_period": 20,           # Volume baseline period
            "volume_surge_mult": 1.8,          # Volume > this x SMA = surge
            "volume_accel_bars": 3,            # Bars to measure volume acceleration
            "obv_enabled": True,               # OBV direction check
            # ── Ignition ──
            "ignition_bars": 5,                # Bars to check pre-ignition flatness
            "ignition_roc_threshold": 2.0,     # ROC must exceed this for ignition
            "ignition_flat_max": 0.5,          # Pre-ignition ROC must be below this
            "ignition_bb_squeeze": True,       # Check BB squeeze before ignition
            # ── MACD + Stochastic ──
            "macd_fast": 12,                   # MACD fast
            "macd_slow": 26,                   # MACD slow
            "macd_signal": 9,                  # MACD signal
            "stoch_k": 14,                     # Stochastic %K
            "stoch_d": 3,                      # Stochastic %D
            # ── Trend alignment ──
            "ema_fast": 21,                    # Fast EMA
            "ema_slow": 55,                    # Slow EMA
            "adx_period": 14,                  # ADX period
            "adx_threshold": 20.0,             # ADX trending threshold
            # ── Entry / Exit ──
            "sl_atr_mult": 1.5,                # SL = swing + ATR x this
            "atr_period": 14,                  # ATR period
            "tp1_r": 1.5,                      # TP1 R-multiple
            "tp2_r": 2.5,                      # TP2 R-multiple
            "tp1_close_pct": 0.40,             # Close 40% at TP1
            "tp2_close_pct": 0.30,             # Close 30% at TP2
            "trailing_atr_mult": 1.5,          # Trail remaining at this x ATR
            # ── Confidence ──
            "min_confidence": 0.45,            # Min confidence to fire
            "loss_adj_confidence": 0.55,       # After 2+ losses
            # ── Rate limits ──
            "cooldown_bars": 8,                # Bars between signals
            "max_daily_signals": 3,            # Per pair per day
            "swing_lookback": 8,               # Swing detection for SL
            # ── Auto-pause ──
            "auto_pause_losses": 4,            # Consecutive losses for pause
            "hit_rate_adj_min_trades": 15,     # Min trades for pair adjustment
            "hit_rate_adj_weight": 0.08,       # Pair adjustment weight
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

        # ── Momentum tracking ──
        self._roc_history: Dict[str, List[float]] = {}

    # ─────────────────────────────────────────────────────────
    # HELPERS
    # ─────────────────────────────────────────────────────────

    def _safe(self, val: float, fallback: float = 0.0) -> float:
        if math.isnan(val) or math.isinf(val):
            return fallback
        return val

    def _check_rsi_divergence(self, closes: List[float], highs: List[float],
                               lows: List[float], rsi_vals: List[float],
                               direction: str, i: int) -> Dict[str, Any]:
        """
        Detect RSI divergence (regular and hidden).

        Regular bearish: price making higher highs, RSI making lower highs (weakening).
        Regular bullish: price making lower lows, RSI making higher lows (strengthening).
        Hidden bullish: price making higher lows, RSI making lower lows (trend continuation).
        Hidden bearish: price making lower highs, RSI making higher highs (trend continuation).
        """
        p = self._parameters
        result = {
            "regular_divergence": False,
            "hidden_divergence": False,
            "divergence_type": "none",
            "penalty": 0.0,
            "notes": [],
        }

        lookback = p["div_lookback"]
        sw_lb = p["div_swing_lookback"]

        # Price swings
        sh = ind.swing_highs(highs, lookback=sw_lb)
        sl_pts = ind.swing_lows(lows, lookback=sw_lb)

        # RSI swings
        rsi_sh = ind.swing_highs(rsi_vals, lookback=sw_lb)
        rsi_sl = ind.swing_lows(rsi_vals, lookback=sw_lb)

        scan_start = max(0, i - lookback)

        if direction == "bullish":
            # Check bearish divergence (warns against long entry)
            price_highs = [(j, sh[j]) for j in range(scan_start, i) if sh[j] is not None]
            rsi_highs = [(j, rsi_sh[j]) for j in range(scan_start, i) if rsi_sh[j] is not None]

            if len(price_highs) >= 2 and len(rsi_highs) >= 2:
                ph1, ph2 = price_highs[-2], price_highs[-1]
                rh1, rh2 = rsi_highs[-2], rsi_highs[-1]
                # Regular bearish: higher high price, lower high RSI
                if ph2[1] > ph1[1] and rh2[1] < rh1[1]:
                    result["regular_divergence"] = True
                    result["divergence_type"] = "bearish_regular"
                    result["penalty"] = -0.15  # Strong warning
                    result["notes"].append(
                        f"Bearish divergence: price HH ({ph1[1]:.4f}→{ph2[1]:.4f}) "
                        f"but RSI LH ({rh1[1]:.1f}→{rh2[1]:.1f})"
                    )

            # Check hidden bullish divergence (supports long continuation)
            price_lows = [(j, sl_pts[j]) for j in range(scan_start, i) if sl_pts[j] is not None]
            rsi_lows = [(j, rsi_sl[j]) for j in range(scan_start, i) if rsi_sl[j] is not None]

            if p["div_hidden_enabled"] and len(price_lows) >= 2 and len(rsi_lows) >= 2:
                pl1, pl2 = price_lows[-2], price_lows[-1]
                rl1, rl2 = rsi_lows[-2], rsi_lows[-1]
                # Hidden bullish: higher low price, lower low RSI
                if pl2[1] > pl1[1] and rl2[1] < rl1[1]:
                    result["hidden_divergence"] = True
                    result["divergence_type"] = "bullish_hidden"
                    result["notes"].append(
                        f"Hidden bullish divergence: price HL, RSI LL — supports continuation"
                    )

        else:  # bearish momentum
            # Check bullish divergence (warns against short entry)
            price_lows = [(j, sl_pts[j]) for j in range(scan_start, i) if sl_pts[j] is not None]
            rsi_lows = [(j, rsi_sl[j]) for j in range(scan_start, i) if rsi_sl[j] is not None]

            if len(price_lows) >= 2 and len(rsi_lows) >= 2:
                pl1, pl2 = price_lows[-2], price_lows[-1]
                rl1, rl2 = rsi_lows[-2], rsi_lows[-1]
                # Regular bullish: lower low price, higher low RSI
                if pl2[1] < pl1[1] and rl2[1] > rl1[1]:
                    result["regular_divergence"] = True
                    result["divergence_type"] = "bullish_regular"
                    result["penalty"] = -0.15
                    result["notes"].append(
                        f"Bullish divergence: price LL ({pl1[1]:.4f}→{pl2[1]:.4f}) "
                        f"but RSI HL ({rl1[1]:.1f}→{rl2[1]:.1f})"
                    )

            # Check hidden bearish divergence (supports short continuation)
            price_highs = [(j, sh[j]) for j in range(scan_start, i) if sh[j] is not None]
            rsi_highs = [(j, rsi_sh[j]) for j in range(scan_start, i) if rsi_sh[j] is not None]

            if p["div_hidden_enabled"] and len(price_highs) >= 2 and len(rsi_highs) >= 2:
                ph1, ph2 = price_highs[-2], price_highs[-1]
                rh1, rh2 = rsi_highs[-2], rsi_highs[-1]
                # Hidden bearish: lower high price, higher high RSI
                if ph2[1] < ph1[1] and rh2[1] > rh1[1]:
                    result["hidden_divergence"] = True
                    result["divergence_type"] = "bearish_hidden"
                    result["notes"].append(
                        f"Hidden bearish divergence: price LH, RSI HH — supports continuation"
                    )

        if not result["regular_divergence"] and not result["hidden_divergence"]:
            result["notes"].append("No divergence detected — clean momentum")

        return result

    def _score_ignition(self, roc_vals: List[float], closes: List[float],
                        bw_vals: List[float], direction: str, i: int) -> Dict[str, Any]:
        """
        Detect momentum ignition: explosive price acceleration from a flat base.

        Criteria:
          - Pre-ignition: ROC was flat (below ignition_flat_max) for N bars
          - Ignition: ROC now exceeds ignition_roc_threshold
          - Optional: BB squeeze was active before ignition
        """
        p = self._parameters
        result = {"score": 0.0, "is_ignition": False, "notes": []}

        if i < p["ignition_bars"] + 2:
            return result

        cur_roc = self._safe(roc_vals[i])
        if abs(cur_roc) < p["ignition_roc_threshold"]:
            return result

        # Check pre-ignition flatness
        pre_rocs = []
        for j in range(i - p["ignition_bars"], i):
            r = self._safe(roc_vals[j])
            pre_rocs.append(r)

        if not pre_rocs:
            return result

        max_pre_roc = max(abs(r) for r in pre_rocs)
        was_flat = max_pre_roc < p["ignition_flat_max"]

        if not was_flat:
            return result

        # Direction check
        correct_dir = (direction == "bullish" and cur_roc > 0) or \
                      (direction == "bearish" and cur_roc < 0)
        if not correct_dir:
            return result

        result["is_ignition"] = True
        result["score"] = 0.10

        # BB squeeze bonus
        if p["ignition_bb_squeeze"]:
            recent_bw = [bw_vals[j] for j in range(max(0, i - 20), i) if not math.isnan(bw_vals[j])]
            if recent_bw:
                cur_bw = self._safe(bw_vals[i], 999)
                bw_pctile = sum(1 for w in recent_bw if w <= cur_bw) / len(recent_bw)
                if bw_pctile < 0.30:
                    result["score"] += 0.06
                    result["notes"].append(
                        f"BB squeeze release: width percentile {bw_pctile*100:.0f}%"
                    )

        # Magnitude bonus
        roc_excess = abs(cur_roc) - p["ignition_roc_threshold"]
        if roc_excess > 1.0:
            result["score"] += 0.04
            result["notes"].append(f"Strong ignition: ROC {abs(cur_roc):.2f}%")
        elif roc_excess > 0.5:
            result["score"] += 0.02

        result["notes"].insert(0,
            f"Momentum ignition from flat (pre-ROC max {max_pre_roc:.2f}%, "
            f"current {cur_roc:.2f}%)"
        )
        result["score"] = round(min(0.20, result["score"]), 4)
        return result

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
        """
        Main signal generation with 8 confirmation layers.
        """
        pair = data.pair
        n = data.bar_count
        if n < 80:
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
                logger.info(f"[Momentum] Auto-pause expired for {pair}")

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
        roc_fast = ind.roc(closes, p["roc_fast"])
        roc_med = ind.roc(closes, p["roc_medium"])
        roc_slow = ind.roc(closes, p["roc_slow"])
        rsi_vals = ind.rsi(closes, p["rsi_period"])
        macd_line, macd_sig, macd_hist = ind.macd(closes, p["macd_fast"], p["macd_slow"], p["macd_signal"])
        stoch_k, stoch_d = ind.stochastic(highs, lows, closes, p["stoch_k"], p["stoch_d"])
        adx_vals, plus_di, minus_di = ind.adx(highs, lows, closes, p["adx_period"])
        ema_f = ind.ema(closes, p["ema_fast"])
        ema_s = ind.ema(closes, p["ema_slow"])
        obv_vals = ind.obv(closes, volumes)
        vol_spikes = ind.volume_spike(volumes, p["volume_sma_period"], p["volume_surge_mult"])
        vol_sma = ind.sma(volumes, p["volume_sma_period"])
        bw_vals = ind.bb_width(closes, 20, 2.0)
        bb_upper, bb_mid, bb_lower = ind.bollinger(closes, 20, 2.0)
        vwap_vals = ind.vwap(highs, lows, closes, volumes)

        cur_atr = self._safe(atr_vals[i], closes[i] * 0.005)
        cur_roc_fast = self._safe(roc_fast[i])
        cur_roc_med = self._safe(roc_med[i])
        cur_roc_slow = self._safe(roc_slow[i])
        cur_rsi = self._safe(rsi_vals[i], 50)
        cur_adx = self._safe(adx_vals[i])
        cur_macd_h = self._safe(macd_hist[i])
        cur_stoch_k = self._safe(stoch_k[i], 50)
        cur_stoch_d = self._safe(stoch_d[i], 50)
        cur_vol_sma = self._safe(vol_sma[i], 1)
        prev_roc_med = self._safe(roc_med[i - 1]) if i >= 1 else 0

        if cur_atr <= 0:
            return None

        # ═════════════════════════════════════════════════════
        # LAYER 1: ROC ACCELERATION + MULTI-PERIOD MOMENTUM
        # ═════════════════════════════════════════════════════

        roc_accel = cur_roc_med - prev_roc_med
        mom_dir: Optional[str] = None

        # Primary direction from medium ROC
        if cur_roc_med > p["roc_threshold"] and roc_accel > 0:
            mom_dir = "bullish"
        elif cur_roc_med < -p["roc_threshold"] and roc_accel < 0:
            mom_dir = "bearish"

        if mom_dir is None:
            return None

        l1_score = 0.0
        l1_notes = []

        # Base score from ROC magnitude and acceleration
        roc_mag = abs(cur_roc_med) / (p["roc_threshold"] * 3)
        accel_mag = abs(roc_accel) / p["roc_accel_threshold"]
        l1_score = min(0.18, 0.08 + min(1, roc_mag) * 0.06 + min(1, accel_mag) * 0.04)
        l1_notes.append(
            f"ROC({p['roc_medium']}) = {cur_roc_med:.2f}%, accel = {roc_accel:.2f}%"
        )

        # Multi-period alignment: all 3 ROC periods in same direction
        fast_aligned = (cur_roc_fast > 0 and mom_dir == "bullish") or \
                       (cur_roc_fast < 0 and mom_dir == "bearish")
        slow_aligned = (cur_roc_slow > 0 and mom_dir == "bullish") or \
                       (cur_roc_slow < 0 and mom_dir == "bearish")

        if fast_aligned and slow_aligned:
            l1_score += p["roc_alignment_bonus"]
            l1_notes.append(
                f"All ROC periods aligned: fast({p['roc_fast']})={cur_roc_fast:.2f}%, "
                f"med({p['roc_medium']})={cur_roc_med:.2f}%, "
                f"slow({p['roc_slow']})={cur_roc_slow:.2f}%"
            )
        elif fast_aligned or slow_aligned:
            l1_score += 0.02
            l1_notes.append("Partial ROC alignment")
        else:
            l1_notes.append("ROC periods not aligned — weakened conviction")

        # ROC acceleration trend (last 3 bars increasing)
        if i >= 3:
            accel_trend = all(
                self._safe(roc_med[i - j]) < self._safe(roc_med[i - j + 1])
                for j in range(1, 3)
            ) if mom_dir == "bullish" else all(
                self._safe(roc_med[i - j]) > self._safe(roc_med[i - j + 1])
                for j in range(1, 3)
            )
            if accel_trend:
                l1_score += 0.03
                l1_notes.append("ROC accelerating for 3+ bars")

        l1_score = round(min(0.28, l1_score), 4)

        # ═════════════════════════════════════════════════════
        # LAYER 2: RSI SWEET SPOT + RSI SLOPE
        # ═════════════════════════════════════════════════════

        l2_score = 0.0
        l2_notes = []

        # For bullish: RSI should be in 45-70 (not overbought, not weak)
        # For bearish: mirror — "target RSI" = 100 - RSI for bearish
        target_rsi = cur_rsi if mom_dir == "bullish" else 100 - cur_rsi

        if p["rsi_sweet_low"] <= target_rsi <= p["rsi_sweet_high"]:
            l2_score = 0.12
            l2_notes.append(
                f"RSI {cur_rsi:.1f} in sweet spot "
                f"({p['rsi_sweet_low']}-{p['rsi_sweet_high']} for {mom_dir})"
            )
        elif target_rsi > p["rsi_extreme"]:
            # Overbought/oversold — reject
            return None
        elif target_rsi < p["rsi_sweet_low"]:
            l2_score = 0.04
            l2_notes.append(f"RSI {cur_rsi:.1f} below sweet spot — weak momentum")
        else:
            l2_score = 0.06
            l2_notes.append(f"RSI {cur_rsi:.1f} above sweet spot but not extreme")

        # RSI slope (momentum of momentum)
        if i >= p["rsi_slope_bars"]:
            prev_rsi = self._safe(rsi_vals[i - p["rsi_slope_bars"]], 50)
            rsi_slope = (cur_rsi - prev_rsi) / p["rsi_slope_bars"]

            if mom_dir == "bullish" and rsi_slope >= p["rsi_slope_min"]:
                l2_score += 0.04
                l2_notes.append(f"RSI slope: +{rsi_slope:.1f} pts/bar — accelerating")
            elif mom_dir == "bearish" and rsi_slope <= -p["rsi_slope_min"]:
                l2_score += 0.04
                l2_notes.append(f"RSI slope: {rsi_slope:.1f} pts/bar — accelerating")
            elif (mom_dir == "bullish" and rsi_slope > 0) or \
                 (mom_dir == "bearish" and rsi_slope < 0):
                l2_score += 0.02
                l2_notes.append(f"RSI slope: {rsi_slope:+.1f} pts/bar — positive but mild")
            else:
                l2_notes.append(f"RSI slope: {rsi_slope:+.1f} pts/bar — adverse direction")

        # RSI compared to its own moving average (momentum quality)
        if i >= 10:
            rsi_ma = sum(self._safe(rsi_vals[j], 50) for j in range(i - 9, i + 1)) / 10
            rsi_vs_ma = cur_rsi - rsi_ma
            if (mom_dir == "bullish" and rsi_vs_ma > 3) or \
               (mom_dir == "bearish" and rsi_vs_ma < -3):
                l2_score += 0.02
                l2_notes.append(f"RSI above its 10-bar MA by {abs(rsi_vs_ma):.1f}")

        l2_score = round(min(0.20, l2_score), 4)

        # ═════════════════════════════════════════════════════
        # LAYER 3: RSI DIVERGENCE FILTER
        # ═════════════════════════════════════════════════════

        div_info = self._check_rsi_divergence(
            closes, highs, lows, rsi_vals, mom_dir, i
        )

        l3_score = 0.0
        l3_notes = div_info["notes"]

        if div_info["regular_divergence"]:
            # Regular divergence warns against entry
            l3_score = div_info["penalty"]  # Negative score
            l3_notes.append("Regular divergence — momentum weakening, high risk entry")
        elif div_info["hidden_divergence"]:
            # Hidden divergence supports continuation
            l3_score = 0.10
            l3_notes.append("Hidden divergence supports momentum continuation")
        else:
            l3_score = 0.12  # No divergence = clean
            l3_notes.append("Clean momentum — no divergence")

        l3_score = round(max(-0.15, min(0.15, l3_score)), 4)

        # Hard gate: strong regular divergence kills signal
        if div_info["regular_divergence"] and l3_score <= -0.10:
            return None

        # ═════════════════════════════════════════════════════
        # LAYER 4: VOLUME PROFILE
        # ═════════════════════════════════════════════════════

        l4_score = 0.0
        l4_notes = []

        vol_ratio = volumes[i] / cur_vol_sma if cur_vol_sma > 0 else 1.0

        # Volume surge on momentum bar
        if vol_spikes[i]:
            l4_score = 0.10
            l4_notes.append(
                f"Volume surge: {vol_ratio:.1f}x average "
                f"(threshold {p['volume_surge_mult']}x)"
            )
            if vol_ratio > p["volume_surge_mult"] * 1.5:
                l4_score += 0.04
                l4_notes.append(f"Extreme volume: {vol_ratio:.1f}x — institutional flow")
        elif vol_ratio > 1.3:
            l4_score = 0.05
            l4_notes.append(f"Elevated volume: {vol_ratio:.1f}x average")
        else:
            l4_notes.append(f"Low volume: {vol_ratio:.1f}x — momentum suspect without volume")

        # Volume acceleration (rising over last N bars)
        if i >= p["volume_accel_bars"] + 1:
            vol_accel = True
            for j in range(1, p["volume_accel_bars"] + 1):
                if volumes[i - j + 1] < volumes[i - j] * 0.9:
                    vol_accel = False
                    break
            if vol_accel:
                l4_score += 0.03
                l4_notes.append(
                    f"Volume accelerating for {p['volume_accel_bars']} bars"
                )

        # OBV direction
        if p["obv_enabled"] and i >= 5:
            obv_slope = obv_vals[i] - obv_vals[i - 5]
            obv_aligned = (mom_dir == "bullish" and obv_slope > 0) or \
                          (mom_dir == "bearish" and obv_slope < 0)
            if obv_aligned:
                l4_score += 0.03
                l4_notes.append("OBV confirms momentum direction")
            else:
                l4_score -= 0.02
                l4_notes.append("OBV diverging from momentum — warning")

        # Volume climax check (extremely high volume may signal exhaustion)
        if vol_ratio > 4.0:
            l4_score -= 0.04
            l4_notes.append(
                f"Volume climax warning: {vol_ratio:.1f}x — potential exhaustion"
            )

        l4_score = round(max(-0.04, min(0.20, l4_score)), 4)

        # ═════════════════════════════════════════════════════
        # LAYER 5: MOMENTUM IGNITION DETECTION
        # ═════════════════════════════════════════════════════

        ign_info = self._score_ignition(roc_med, closes, bw_vals, mom_dir, i)

        l5_score = ign_info["score"]
        l5_notes = ign_info["notes"]

        if not ign_info["is_ignition"]:
            # No ignition — check for gradual momentum build
            if i >= 5:
                build_count = 0
                for j in range(1, 6):
                    r = self._safe(roc_med[i - j])
                    if (mom_dir == "bullish" and r > 0) or (mom_dir == "bearish" and r < 0):
                        build_count += 1
                if build_count >= 4:
                    l5_score = 0.06
                    l5_notes.append(
                        f"Gradual momentum build: {build_count}/5 bars in direction"
                    )
                elif build_count >= 3:
                    l5_score = 0.03
                    l5_notes.append(f"Partial build: {build_count}/5 bars")

        l5_score = round(min(0.20, l5_score), 4)

        # ═════════════════════════════════════════════════════
        # LAYER 6: MACD + STOCHASTIC CONFIRMATION
        # ═════════════════════════════════════════════════════

        l6_score = 0.0
        l6_notes = []

        # MACD histogram expanding in momentum direction
        if i >= 2:
            prev_hist = self._safe(macd_hist[i - 1])
            prev_hist2 = self._safe(macd_hist[i - 2])

            if mom_dir == "bullish":
                macd_expanding = cur_macd_h > prev_hist and cur_macd_h > 0
                macd_accel = cur_macd_h > prev_hist > prev_hist2
            else:
                macd_expanding = cur_macd_h < prev_hist and cur_macd_h < 0
                macd_accel = cur_macd_h < prev_hist < prev_hist2

            if macd_accel:
                l6_score += 0.08
                l6_notes.append(
                    f"MACD histogram accelerating: "
                    f"{prev_hist2:.4f} → {prev_hist:.4f} → {cur_macd_h:.4f}"
                )
            elif macd_expanding:
                l6_score += 0.05
                l6_notes.append(
                    f"MACD histogram expanding: {prev_hist:.4f} → {cur_macd_h:.4f}"
                )
            else:
                l6_notes.append(f"MACD histogram: {cur_macd_h:.4f} (not expanding)")

        # MACD line vs signal line
        macd_l = self._safe(macd_line[i])
        macd_s = self._safe(macd_sig[i])
        if (mom_dir == "bullish" and macd_l > macd_s) or \
           (mom_dir == "bearish" and macd_l < macd_s):
            l6_score += 0.03
            l6_notes.append("MACD line on correct side of signal")

        # Stochastic confirmation
        if mom_dir == "bullish" and cur_stoch_k > cur_stoch_d and cur_stoch_k > 50:
            l6_score += 0.03
            l6_notes.append(f"Stochastic bullish: %K {cur_stoch_k:.1f} > %D {cur_stoch_d:.1f}")
        elif mom_dir == "bearish" and cur_stoch_k < cur_stoch_d and cur_stoch_k < 50:
            l6_score += 0.03
            l6_notes.append(f"Stochastic bearish: %K {cur_stoch_k:.1f} < %D {cur_stoch_d:.1f}")
        else:
            l6_notes.append(f"Stochastic: %K {cur_stoch_k:.1f} / %D {cur_stoch_d:.1f}")

        # Stochastic crossing in momentum direction
        if i >= 1:
            if (mom_dir == "bullish" and ind.crossover(stoch_k, stoch_d, i)):
                l6_score += 0.02
                l6_notes.append("Stochastic bullish crossover")
            elif (mom_dir == "bearish" and ind.crossunder(stoch_k, stoch_d, i)):
                l6_score += 0.02
                l6_notes.append("Stochastic bearish crossover")

        l6_score = round(max(0.0, min(0.18, l6_score)), 4)

        # ═════════════════════════════════════════════════════
        # LAYER 7: TREND ALIGNMENT
        # ═════════════════════════════════════════════════════

        l7_score = 0.0
        l7_notes = []

        ef = self._safe(ema_f[i])
        es = self._safe(ema_s[i])

        if ef > 0 and es > 0:
            ema_bullish = ef > es
            ema_bearish = ef < es
            ema_aligned = (mom_dir == "bullish" and ema_bullish) or \
                          (mom_dir == "bearish" and ema_bearish)

            if ema_aligned:
                l7_score += 0.06
                l7_notes.append(
                    f"EMA {p['ema_fast']}/{p['ema_slow']} aligned with momentum "
                    f"({'bullish' if ema_bullish else 'bearish'})"
                )
            else:
                l7_score += 0.01
                l7_notes.append("EMA stack against momentum — counter-trend trade")

            # Price vs EMAs
            if mom_dir == "bullish" and closes[i] > ef > es:
                l7_score += 0.02
                l7_notes.append("Price above both EMAs — bullish structure")
            elif mom_dir == "bearish" and closes[i] < ef < es:
                l7_score += 0.02
                l7_notes.append("Price below both EMAs — bearish structure")

        # ADX trend strength
        if cur_adx >= p["adx_threshold"]:
            l7_score += 0.04
            l7_notes.append(f"ADX {cur_adx:.1f} — trending market")
            # DI alignment
            cur_pdi = self._safe(plus_di[i])
            cur_mdi = self._safe(minus_di[i])
            di_aligned = (mom_dir == "bullish" and cur_pdi > cur_mdi) or \
                         (mom_dir == "bearish" and cur_mdi > cur_pdi)
            if di_aligned:
                l7_score += 0.02
                l7_notes.append(f"+DI {cur_pdi:.1f} / -DI {cur_mdi:.1f} — aligned")
        elif cur_adx > 15:
            l7_score += 0.02
            l7_notes.append(f"ADX {cur_adx:.1f} — mild trend")

        # HTF from data.extra
        htf_trend = data.extra.get("htf_trend", "")
        if htf_trend == mom_dir:
            l7_score += 0.02
            l7_notes.append("HTF trend aligned")

        l7_score = round(min(0.16, l7_score), 4)

        # ═════════════════════════════════════════════════════
        # LAYER 8: SESSION + REGIME + CONTEXT
        # ═════════════════════════════════════════════════════

        l8_score = 0.0
        l8_notes = []

        # Session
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
                l8_score += 0.01
                session_name = "asia"
            else:
                l8_score += 0.01
            l8_notes.append(f"Session: {session_name.replace('_', ' ').title()}")

        # Regime
        regime_name = str(data.extra.get("regime", "UNKNOWN"))
        if hasattr(data.extra.get("regime"), "value"):
            regime_name = data.extra["regime"].value

        if (mom_dir == "bullish" and regime_name == "TRENDING_UP") or \
           (mom_dir == "bearish" and regime_name == "TRENDING_DOWN"):
            l8_score += 0.06
            l8_notes.append(f"Regime {regime_name} — perfectly aligned")
        elif regime_name in ("TRENDING_UP", "TRENDING_DOWN"):
            l8_score += 0.03
            l8_notes.append(f"Regime {regime_name} — trending but different direction")
        elif regime_name == "VOLATILE":
            l8_score += 0.04
            l8_notes.append("Regime VOLATILE — momentum can thrive here")
        elif regime_name == "RANGING":
            l8_score += 0.01
            l8_notes.append("Regime RANGING — momentum constrained")
        else:
            l8_notes.append(f"Regime: {regime_name}")

        # BB position context
        bb_pos_val = self._safe(bb_upper[i]) - self._safe(bb_lower[i])
        if bb_pos_val > 0:
            bp = (closes[i] - self._safe(bb_lower[i])) / bb_pos_val
            if mom_dir == "bullish" and bp > 0.7:
                l8_notes.append(f"Near upper BB ({bp:.2f}) — momentum reaching extension")
            elif mom_dir == "bearish" and bp < 0.3:
                l8_notes.append(f"Near lower BB ({bp:.2f}) — momentum reaching extension")

        # VWAP
        cur_vwap = self._safe(vwap_vals[i])
        if cur_vwap > 0:
            vwap_ok = (mom_dir == "bullish" and closes[i] > cur_vwap) or \
                      (mom_dir == "bearish" and closes[i] < cur_vwap)
            if vwap_ok:
                l8_score += 0.01
                l8_notes.append("Price on correct side of VWAP")

        l8_score = round(max(0.0, min(0.12, l8_score)), 4)

        # ═════════════════════════════════════════════════════
        # CONFIDENCE AGGREGATION
        # ═════════════════════════════════════════════════════

        pair_adj = self._get_pair_hit_rate_adj(pair)

        cc = {
            "momentum_strength": l1_score,
            "rsi_position": l2_score,
            "divergence_filter": l3_score,
            "volume_confirmation": l4_score,
            "ignition_quality": l5_score,
            "macd_stochastic": l6_score,
            "trend_alignment": l7_score,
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
        # ENTRY / EXIT
        # ═════════════════════════════════════════════════════

        direction = Direction.LONG if mom_dir == "bullish" else Direction.SHORT
        entry = closes[i]

        if direction == Direction.LONG:
            sw_lows = lows[max(0, i - p["swing_lookback"]):i + 1]
            if not sw_lows:
                return None
            sl = min(sw_lows) - cur_atr * p["sl_atr_mult"]
        else:
            sw_highs = highs[max(0, i - p["swing_lookback"]):i + 1]
            if not sw_highs:
                return None
            sl = max(sw_highs) + cur_atr * p["sl_atr_mult"]

        sl_dist = abs(entry - sl)
        if sl_dist <= 0:
            return None

        # Sanity: SL too far
        if sl_dist > cur_atr * 5:
            sl = entry - cur_atr * 2 if direction == Direction.LONG else entry + cur_atr * 2
            sl_dist = abs(entry - sl)
            if sl_dist <= 0:
                return None

        tp1 = entry + sl_dist * p["tp1_r"] if direction == Direction.LONG else entry - sl_dist * p["tp1_r"]
        tp2 = entry + sl_dist * p["tp2_r"] if direction == Direction.LONG else entry - sl_dist * p["tp2_r"]
        tp = tp1

        # ═════════════════════════════════════════════════════
        # REASONING
        # ═════════════════════════════════════════════════════

        primary_parts = [
            f"{'Bullish' if mom_dir == 'bullish' else 'Bearish'} momentum",
            f"ROC {cur_roc_med:.2f}%",
            f"accel {roc_accel:.2f}%",
        ]
        if ign_info["is_ignition"]:
            primary_parts.append("— IGNITION from flat base")
        if vol_spikes[i]:
            primary_parts.append(f"with {vol_ratio:.1f}x volume")

        reasoning = {
            "primary_trigger": " ".join(primary_parts),
            "L1_momentum": "; ".join(l1_notes) if l1_notes else "No momentum data",
            "L2_rsi": "; ".join(l2_notes) if l2_notes else "No RSI data",
            "L3_divergence": "; ".join(l3_notes) if l3_notes else "No divergence check",
            "L4_volume": "; ".join(l4_notes) if l4_notes else "No volume data",
            "L5_ignition": "; ".join(l5_notes) if l5_notes else "No ignition",
            "L6_macd": "; ".join(l6_notes) if l6_notes else "No MACD data",
            "L7_trend": "; ".join(l7_notes) if l7_notes else "No trend data",
            "L8_context": "; ".join(l8_notes) if l8_notes else session_name,
            "exit_plan": (
                f"SL at {sl:.5f} ({sl_dist/cur_atr:.1f} ATR). "
                f"TP1 at {tp1:.5f} ({p['tp1_r']}R, close {p['tp1_close_pct']*100:.0f}%). "
                f"TP2 at {tp2:.5f} ({p['tp2_r']}R, close {p['tp2_close_pct']*100:.0f}%). "
                f"Trail remaining at {p['trailing_atr_mult']}x ATR."
            ),
            "confidence_breakdown": cc,
        }

        if pair_adj != 0:
            hist = self._pair_history.get(pair, {})
            reasoning["pair_history"] = (
                f"Pair adjustment: {pair_adj:+.4f} based on "
                f"{hist.get('wins', 0)}/{hist.get('total', 0)} wins"
            )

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
            # ROC
            "roc_fast": (3, 8, 1, p["roc_fast"], "int", "Fast ROC period"),
            "roc_medium": (8, 20, 1, p["roc_medium"], "int", "Medium ROC period"),
            "roc_slow": (15, 30, 1, p["roc_slow"], "int", "Slow ROC period"),
            "roc_threshold": (0.5, 4.0, 0.25, p["roc_threshold"], "float", "ROC threshold"),
            "roc_accel_threshold": (0.1, 0.8, 0.1, p["roc_accel_threshold"], "float", "ROC accel threshold"),
            # RSI
            "rsi_period": (10, 20, 1, p["rsi_period"], "int", "RSI period"),
            "rsi_sweet_low": (35, 55, 5, p["rsi_sweet_low"], "int", "RSI sweet spot low"),
            "rsi_sweet_high": (60, 80, 5, p["rsi_sweet_high"], "int", "RSI sweet spot high"),
            "rsi_extreme": (75, 90, 5, p["rsi_extreme"], "int", "RSI extreme rejection"),
            "rsi_slope_min": (1.0, 4.0, 0.5, p["rsi_slope_min"], "float", "Min RSI slope"),
            # Volume
            "volume_surge_mult": (1.3, 3.0, 0.25, p["volume_surge_mult"], "float", "Volume surge multiplier"),
            "volume_accel_bars": (2, 6, 1, p["volume_accel_bars"], "int", "Volume acceleration bars"),
            # Ignition
            "ignition_bars": (3, 10, 1, p["ignition_bars"], "int", "Pre-ignition flat bars"),
            "ignition_roc_threshold": (1.0, 4.0, 0.5, p["ignition_roc_threshold"], "float", "Ignition ROC threshold"),
            "ignition_flat_max": (0.2, 1.0, 0.1, p["ignition_flat_max"], "float", "Max pre-ignition ROC"),
            # MACD
            "macd_fast": (8, 16, 2, p["macd_fast"], "int", "MACD fast"),
            "macd_slow": (20, 30, 2, p["macd_slow"], "int", "MACD slow"),
            # Trend
            "ema_fast": (15, 30, 5, p["ema_fast"], "int", "Fast EMA"),
            "ema_slow": (40, 80, 5, p["ema_slow"], "int", "Slow EMA"),
            "adx_threshold": (15.0, 30.0, 5.0, p["adx_threshold"], "float", "ADX trend threshold"),
            # Entry / exit
            "sl_atr_mult": (1.0, 3.0, 0.25, p["sl_atr_mult"], "float", "SL ATR multiplier"),
            "atr_period": (10, 20, 1, p["atr_period"], "int", "ATR period"),
            "tp1_r": (1.0, 3.0, 0.25, p["tp1_r"], "float", "TP1 R-multiple"),
            "tp2_r": (2.0, 4.0, 0.25, p["tp2_r"], "float", "TP2 R-multiple"),
            "trailing_atr_mult": (1.0, 3.0, 0.25, p["trailing_atr_mult"], "float", "Trail ATR mult"),
            # Confidence
            "min_confidence": (0.40, 0.70, 0.05, p["min_confidence"], "float", "Min confidence"),
            "loss_adj_confidence": (0.55, 0.80, 0.05, p["loss_adj_confidence"], "float", "Confidence after losses"),
            # Rate limits
            "cooldown_bars": (4, 20, 2, p["cooldown_bars"], "int", "Cooldown bars"),
            "max_daily_signals": (1, 5, 1, p["max_daily_signals"], "int", "Max daily signals"),
            "swing_lookback": (5, 15, 1, p["swing_lookback"], "int", "Swing lookback for SL"),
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
        }

    def get_supported_regimes(self) -> List[Regime]:
        return [Regime.TRENDING_UP, Regime.TRENDING_DOWN, Regime.VOLATILE]

    def on_trade_closed(self, result: Dict[str, Any]) -> None:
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
                f"[Momentum] Auto-paused after {self._consecutive_losses} losses. "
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
        self._last_signal_bar.clear()
        self._daily_count.clear()
        self._consecutive_losses = 0
        self._bar_count.clear()
        self._auto_paused = False
        self._auto_pause_until = ""
        self._pair_history.clear()
        self._roc_history.clear()

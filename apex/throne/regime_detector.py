"""
Throne OS — Market Regime Detector.

Shared regime detection service. Each strategy can also override.

Regimes: TRENDING_UP, TRENDING_DOWN, RANGING, VOLATILE, LOW_LIQUIDITY

Detection methods:
  - ADX for trend strength
  - Bollinger Band width for volatility
  - ATR percentile for volatility regime
  - Volume profile for liquidity assessment
"""
from __future__ import annotations

import logging
import math
from typing import Any, Dict, List, Optional, Tuple

from apex.throne.types import MarketData, Regime
RegimeHistoryRepository = object  # APEX: database layer not vendored; history persistence is off when regime_repo is None

logger = logging.getLogger(__name__)


class RegimeDetector:
    """
    Detects market regime from price data.

    Returns current regime + confidence + component breakdown.
    Strategies can use the shared detector or override with their own logic.
    """

    def __init__(
        self,
        adx_trend_threshold: float = 25.0,
        adx_strong_threshold: float = 40.0,
        bb_squeeze_threshold: float = 0.02,
        bb_expansion_threshold: float = 0.06,
        atr_high_percentile: float = 80.0,
        volume_low_percentile: float = 20.0,
        lookback: int = 50,
        regime_repo: Optional[RegimeHistoryRepository] = None,
        hysteresis_bars: int = 3,
    ):
        self.adx_trend_threshold = adx_trend_threshold
        self.adx_strong_threshold = adx_strong_threshold
        self.bb_squeeze_threshold = bb_squeeze_threshold
        self.bb_expansion_threshold = bb_expansion_threshold
        self.atr_high_percentile = atr_high_percentile
        self.volume_low_percentile = volume_low_percentile
        self.lookback = lookback
        self._regime_repo = regime_repo
        self._hysteresis_bars = hysteresis_bars
        # Hysteresis state per pair: {pair: (current_regime, pending_regime, pending_count)}
        self._confirmed_regime: Dict[str, Regime] = {}
        self._pending_regime: Dict[str, Regime] = {}
        self._pending_count: Dict[str, int] = {}

    def detect(self, data: MarketData) -> Tuple[Regime, float, Dict[str, Any]]:
        """
        Detect current market regime with hysteresis smoothing.

        Requires N consecutive bars confirming a new regime before switching.
        Records transitions to DB when they occur.

        Returns:
            (regime, confidence 0-1, component_breakdown)
        """
        if data.bar_count < self.lookback:
            return Regime.UNKNOWN, 0.0, {"reason": "insufficient_data"}

        closes = data.closes[-self.lookback:]
        highs = data.highs[-self.lookback:]
        lows = data.lows[-self.lookback:]
        volumes = data.volumes[-self.lookback:] if data.volumes else []

        # Compute indicators
        adx, plus_di, minus_di = self._compute_adx(highs, lows, closes, period=14)
        bb_width = self._compute_bb_width(closes, period=20)
        atr_pct = self._compute_atr_percentile(highs, lows, closes, period=14)
        vol_pct = self._compute_volume_percentile(volumes) if volumes else 50.0
        ema_slope = self._compute_ema_slope(closes, period=20)

        components = {
            "adx": round(adx, 2),
            "plus_di": round(plus_di, 2),
            "minus_di": round(minus_di, 2),
            "bb_width": round(bb_width, 4),
            "atr_percentile": round(atr_pct, 1),
            "volume_percentile": round(vol_pct, 1),
            "ema_slope": round(ema_slope, 6),
        }

        # ── Decision tree (raw detection) ──
        # MT5 crypto CFDs use tick volume (not real exchange volume) — skip
        # volume-based regime detection for crypto pairs entirely
        is_crypto = data.pair.upper() in ("BTCUSD", "ETHUSD", "BTC/USDT", "ETH/USDT", "SOL/USDT")

        if not is_crypto and vol_pct < self.volume_low_percentile:
            raw_regime = Regime.LOW_LIQUIDITY
            raw_confidence = 0.7
            components["reason"] = "low_volume"
        elif atr_pct > self.atr_high_percentile and adx < self.adx_trend_threshold:
            raw_regime = Regime.VOLATILE
            raw_confidence = 0.75
            components["reason"] = "high_atr_no_trend"
        elif bb_width < self.bb_squeeze_threshold and adx < self.adx_trend_threshold:
            raw_regime = Regime.RANGING
            raw_confidence = 0.8
            components["reason"] = "bb_squeeze"
        elif adx >= self.adx_trend_threshold:
            raw_confidence = min(1.0, adx / 60.0)
            if plus_di > minus_di:
                raw_regime = Regime.TRENDING_UP
                components["reason"] = "adx_trend_up"
            else:
                raw_regime = Regime.TRENDING_DOWN
                components["reason"] = "adx_trend_down"
        elif abs(ema_slope) > 0.001:
            raw_regime = Regime.TRENDING_UP if ema_slope > 0 else Regime.TRENDING_DOWN
            raw_confidence = 0.5
            components["reason"] = "ema_slope_weak_trend"
        else:
            raw_regime = Regime.RANGING
            raw_confidence = 0.5
            components["reason"] = "no_strong_signal"

        # ── Hysteresis smoothing ──
        pair = data.pair
        confirmed = self._confirmed_regime.get(pair, Regime.UNKNOWN)

        if raw_regime == confirmed:
            # Same regime — reset any pending transition
            self._pending_regime.pop(pair, None)
            self._pending_count.pop(pair, None)
            return confirmed, raw_confidence, components

        # Different from confirmed — track consecutive confirmations
        if self._pending_regime.get(pair) == raw_regime:
            self._pending_count[pair] = self._pending_count.get(pair, 0) + 1
        else:
            self._pending_regime[pair] = raw_regime
            self._pending_count[pair] = 1

        if self._pending_count.get(pair, 0) >= self._hysteresis_bars:
            # Transition confirmed
            old_regime = confirmed
            self._confirmed_regime[pair] = raw_regime
            self._pending_regime.pop(pair, None)
            self._pending_count.pop(pair, None)
            components["transition_from"] = old_regime.value
            components["hysteresis_bars"] = self._hysteresis_bars
            logger.info(
                f"[RegimeDetector] {pair}: {old_regime.value} → {raw_regime.value} "
                f"(confirmed after {self._hysteresis_bars} bars)"
            )
            # Record transition to DB
            if self._regime_repo:
                try:
                    self._regime_repo.record_transition(
                        pair=pair,
                        timeframe=getattr(data, "timeframe", "15m"),
                        regime=raw_regime.value,
                        confidence=raw_confidence,
                        indicators=components,
                    )
                except Exception as e:
                    logger.warning(f"[RegimeDetector] DB transition write failed: {e}")
            return raw_regime, raw_confidence, components

        # Not yet confirmed — return the old confirmed regime
        components["pending_regime"] = raw_regime.value
        components["pending_bars"] = self._pending_count.get(pair, 0)
        components["hysteresis_required"] = self._hysteresis_bars
        # If no confirmed regime yet (first run), accept immediately
        if confirmed == Regime.UNKNOWN:
            self._confirmed_regime[pair] = raw_regime
            if self._regime_repo:
                try:
                    self._regime_repo.record_transition(
                        pair=pair,
                        timeframe=getattr(data, "timeframe", "15m"),
                        regime=raw_regime.value,
                        confidence=raw_confidence,
                        indicators=components,
                    )
                except Exception as e:
                    logger.warning(f"[RegimeDetector] DB initial regime write failed: {e}")
            return raw_regime, raw_confidence, components

        return confirmed, raw_confidence, components

    def get_regime_history(self, pair: str, limit: int = 20) -> List[Dict[str, Any]]:
        """Get recent regime transitions for a pair from DB."""
        if not self._regime_repo:
            return []
        try:
            rows = self._regime_repo.get_history(pair=pair, limit=limit)
            return [
                {
                    "regime": r.regime,
                    "confidence": r.confidence,
                    "started_at": r.started_at.isoformat() if r.started_at else None,
                    "ended_at": r.ended_at.isoformat() if r.ended_at else None,
                    "indicators": r.indicators,
                }
                for r in rows
            ]
        except Exception as e:
            logger.warning(f"[RegimeDetector] DB history read failed: {e}")
            return []

    # ──────────────────────────────────────────────
    # Indicator computations
    # ──────────────────────────────────────────────

    @staticmethod
    def _compute_adx(
        highs: List[float], lows: List[float], closes: List[float], period: int = 14
    ) -> Tuple[float, float, float]:
        """Compute ADX, +DI, -DI from price data."""
        n = len(closes)
        if n < period + 1:
            return 0.0, 0.0, 0.0

        tr_list = []
        plus_dm_list = []
        minus_dm_list = []

        for i in range(1, n):
            h = highs[i]
            l = lows[i]
            pc = closes[i - 1]
            tr = max(h - l, abs(h - pc), abs(l - pc))
            plus_dm = max(0, h - highs[i - 1]) if (h - highs[i - 1]) > (lows[i - 1] - l) else 0
            minus_dm = max(0, lows[i - 1] - l) if (lows[i - 1] - l) > (h - highs[i - 1]) else 0
            tr_list.append(tr)
            plus_dm_list.append(plus_dm)
            minus_dm_list.append(minus_dm)

        # Wilder smoothing
        atr = sum(tr_list[:period]) / period
        smooth_plus = sum(plus_dm_list[:period]) / period
        smooth_minus = sum(minus_dm_list[:period]) / period

        dx_list = []
        for i in range(period, len(tr_list)):
            atr = atr - atr / period + tr_list[i]
            smooth_plus = smooth_plus - smooth_plus / period + plus_dm_list[i]
            smooth_minus = smooth_minus - smooth_minus / period + minus_dm_list[i]
            plus_di = (smooth_plus / atr * 100) if atr > 0 else 0
            minus_di = (smooth_minus / atr * 100) if atr > 0 else 0
            di_sum = plus_di + minus_di
            dx = abs(plus_di - minus_di) / di_sum * 100 if di_sum > 0 else 0
            dx_list.append(dx)

        if not dx_list:
            return 0.0, 0.0, 0.0

        # ADX is smoothed DX
        adx = sum(dx_list[:period]) / period if len(dx_list) >= period else sum(dx_list) / len(dx_list)
        for i in range(period, len(dx_list)):
            adx = (adx * (period - 1) + dx_list[i]) / period

        plus_di_final = (smooth_plus / atr * 100) if atr > 0 else 0
        minus_di_final = (smooth_minus / atr * 100) if atr > 0 else 0
        return adx, plus_di_final, minus_di_final

    @staticmethod
    def _compute_bb_width(closes: List[float], period: int = 20, std_dev: float = 2.0) -> float:
        """Compute Bollinger Band width as fraction of price."""
        if len(closes) < period:
            return 0.05
        window = closes[-period:]
        mean = sum(window) / period
        if mean <= 0:
            return 0.05
        std = math.sqrt(sum((c - mean) ** 2 for c in window) / period)
        width = (2 * std_dev * std) / mean
        return width

    @staticmethod
    def _compute_atr_percentile(
        highs: List[float], lows: List[float], closes: List[float], period: int = 14
    ) -> float:
        """ATR as percentile of recent ATR values."""
        n = len(closes)
        if n < period + 1:
            return 50.0

        trs = []
        for i in range(1, n):
            h, l, pc = highs[i], lows[i], closes[i - 1]
            trs.append(max(h - l, abs(h - pc), abs(l - pc)))

        atrs = []
        if len(trs) >= period:
            atr = sum(trs[:period]) / period
            atrs.append(atr)
            for i in range(period, len(trs)):
                atr = (atr * (period - 1) + trs[i]) / period
                atrs.append(atr)

        if not atrs:
            return 50.0

        current_atr = atrs[-1]
        sorted_atrs = sorted(atrs)
        rank = sorted_atrs.index(current_atr) if current_atr in sorted_atrs else len(sorted_atrs) // 2
        return rank / len(sorted_atrs) * 100

    @staticmethod
    def _compute_volume_percentile(volumes: List[float]) -> float:
        """Current volume as percentile of recent volumes."""
        if not volumes or len(volumes) < 5:
            return 50.0
        current = volumes[-1]
        sorted_vols = sorted(volumes)
        rank = 0
        for v in sorted_vols:
            if v <= current:
                rank += 1
        return rank / len(sorted_vols) * 100

    @staticmethod
    def _compute_ema_slope(closes: List[float], period: int = 20) -> float:
        """Compute EMA slope (rate of change of EMA)."""
        if len(closes) < period + 5:
            return 0.0
        multiplier = 2 / (period + 1)
        ema = sum(closes[:period]) / period
        ema_values = [ema]
        for c in closes[period:]:
            ema = (c - ema) * multiplier + ema
            ema_values.append(ema)
        if len(ema_values) < 5:
            return 0.0
        # Slope of last 5 EMA values
        recent = ema_values[-5:]
        n = len(recent)
        x_mean = (n - 1) / 2.0
        y_mean = sum(recent) / n
        num = sum((i - x_mean) * (v - y_mean) for i, v in enumerate(recent))
        den = sum((i - x_mean) ** 2 for i in range(n))
        slope = num / den if den > 0 else 0.0
        # Normalize by price
        return slope / closes[-1] if closes[-1] > 0 else 0.0

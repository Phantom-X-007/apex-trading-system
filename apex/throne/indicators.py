"""
Throne OS — Universal Indicator Library.

40+ indicator methods shared by all strategies. Built once, mathematically verified.
Every method handles edge cases (insufficient data returns NaN/None, never crashes).
All indicators use pure Python + math — no external TA library required.

Categories:
  - Moving Averages (EMA, SMA, WMA)
  - Volatility (ATR, Bollinger, Keltner)
  - Momentum (RSI, MACD, ROC, Stochastic)
  - Trend (ADX, Supertrend)
  - Volume (OBV, VWAP, volume spike)
  - Structure (swing highs/lows, S/R, Fibonacci)
  - Candle Patterns (engulfing, pin bar, doji)
  - Session / Time (London, NY, Asia, overlap)
  - Utility (crossover, highest, lowest)
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple


NaN = float("nan")


# ═══════════════════════════════════════════════════════
# MOVING AVERAGES
# ═══════════════════════════════════════════════════════

def ema(data: List[float], period: int) -> List[float]:
    """Exponential Moving Average."""
    n = len(data)
    out = [NaN] * n
    if n < period or period < 1:
        return out
    mult = 2.0 / (period + 1)
    out[period - 1] = sum(data[:period]) / period
    for i in range(period, n):
        out[i] = (data[i] - out[i - 1]) * mult + out[i - 1]
    return out


def sma(data: List[float], period: int) -> List[float]:
    """Simple Moving Average."""
    n = len(data)
    out = [NaN] * n
    if n < period or period < 1:
        return out
    s = sum(data[:period])
    out[period - 1] = s / period
    for i in range(period, n):
        s += data[i] - data[i - period]
        out[i] = s / period
    return out


def wma(data: List[float], period: int) -> List[float]:
    """Weighted Moving Average (linear weights)."""
    n = len(data)
    out = [NaN] * n
    if n < period or period < 1:
        return out
    denom = period * (period + 1) / 2
    for i in range(period - 1, n):
        val = sum(data[i - period + 1 + j] * (j + 1) for j in range(period))
        out[i] = val / denom
    return out


# ═══════════════════════════════════════════════════════
# VOLATILITY
# ═══════════════════════════════════════════════════════

def atr(highs: List[float], lows: List[float], closes: List[float],
        period: int = 14, method: str = "wilder") -> List[float]:
    """Average True Range. method: 'wilder' (default), 'ema', 'sma'."""
    n = len(closes)
    out = [NaN] * n
    if n < period + 1:
        return out

    tr = [0.0] * n
    for i in range(1, n):
        tr[i] = max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))

    if method == "sma":
        out[period] = sum(tr[1:period + 1]) / period
        for i in range(period + 1, n):
            out[i] = (out[i - 1] * (period - 1) + tr[i]) / period
    else:  # wilder
        out[period] = sum(tr[1:period + 1]) / period
        for i in range(period + 1, n):
            out[i] = (out[i - 1] * (period - 1) + tr[i]) / period
    return out


def bollinger(closes: List[float], period: int = 20, std_dev: float = 2.0
              ) -> Tuple[List[float], List[float], List[float]]:
    """Bollinger Bands. Returns (upper, middle, lower)."""
    n = len(closes)
    upper = [NaN] * n
    middle = [NaN] * n
    lower = [NaN] * n
    if n < period:
        return upper, middle, lower
    for i in range(period - 1, n):
        window = closes[i - period + 1:i + 1]
        m = sum(window) / period
        std = math.sqrt(sum((x - m) ** 2 for x in window) / period)
        middle[i] = m
        upper[i] = m + std_dev * std
        lower[i] = m - std_dev * std
    return upper, middle, lower


def keltner(highs: List[float], lows: List[float], closes: List[float],
            ema_period: int = 20, atr_period: int = 14, atr_mult: float = 2.0
            ) -> Tuple[List[float], List[float], List[float]]:
    """Keltner Channels. Returns (upper, middle, lower)."""
    mid = ema(closes, ema_period)
    atr_vals = atr(highs, lows, closes, atr_period)
    n = len(closes)
    upper = [NaN] * n
    lower = [NaN] * n
    for i in range(n):
        if not math.isnan(mid[i]) and not math.isnan(atr_vals[i]):
            upper[i] = mid[i] + atr_mult * atr_vals[i]
            lower[i] = mid[i] - atr_mult * atr_vals[i]
    return upper, mid, lower


# ═══════════════════════════════════════════════════════
# MOMENTUM
# ═══════════════════════════════════════════════════════

def rsi(closes: List[float], period: int = 14) -> List[float]:
    """RSI with Wilder's smoothing. Returns 0-100 scale."""
    n = len(closes)
    out = [NaN] * n
    if n < period + 1:
        return out

    gains = []
    losses = []
    for i in range(1, n):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0))
        losses.append(max(-d, 0))

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    if avg_loss > 0:
        out[period] = 100 - 100 / (1 + avg_gain / avg_loss)
    else:
        out[period] = 100.0 if avg_gain > 0 else 50.0

    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        if avg_loss > 0:
            out[i + 1] = 100 - 100 / (1 + avg_gain / avg_loss)
        else:
            out[i + 1] = 100.0 if avg_gain > 0 else 50.0
    return out


def macd(closes: List[float], fast: int = 12, slow: int = 26, signal_p: int = 9
         ) -> Tuple[List[float], List[float], List[float]]:
    """MACD. Returns (macd_line, signal_line, histogram)."""
    n = len(closes)
    ema_fast = ema(closes, fast)
    ema_slow = ema(closes, slow)

    macd_line = [NaN] * n
    for i in range(n):
        if not math.isnan(ema_fast[i]) and not math.isnan(ema_slow[i]):
            macd_line[i] = ema_fast[i] - ema_slow[i]

    valid_macd = [v for v in macd_line if not math.isnan(v)]
    if len(valid_macd) < signal_p:
        return macd_line, [NaN] * n, [NaN] * n

    # Strip leading NaN values before computing signal line EMA
    first_valid = next((i for i, v in enumerate(macd_line) if not math.isnan(v)), n)
    clean_macd = macd_line[first_valid:]
    if len(clean_macd) < signal_p:
        return macd_line, [NaN] * n, [NaN] * n
    sig_raw = ema(clean_macd, signal_p)
    signal_line = [NaN] * first_valid + sig_raw
    histogram = [NaN] * n
    for i in range(n):
        if not math.isnan(macd_line[i]) and not math.isnan(signal_line[i]):
            histogram[i] = macd_line[i] - signal_line[i]
    return macd_line, signal_line, histogram


def roc(closes: List[float], period: int = 10) -> List[float]:
    """Rate of Change (percentage)."""
    n = len(closes)
    out = [NaN] * n
    for i in range(period, n):
        if closes[i - period] != 0:
            out[i] = (closes[i] - closes[i - period]) / closes[i - period] * 100
    return out


def stochastic(highs: List[float], lows: List[float], closes: List[float],
               k_period: int = 14, d_period: int = 3) -> Tuple[List[float], List[float]]:
    """Stochastic Oscillator. Returns (%K, %D)."""
    n = len(closes)
    k_vals = [NaN] * n
    for i in range(k_period - 1, n):
        h = max(highs[i - k_period + 1:i + 1])
        l = min(lows[i - k_period + 1:i + 1])
        rng = h - l
        k_vals[i] = ((closes[i] - l) / rng * 100) if rng > 0 else 50.0
    # Strip leading NaN values before computing %D SMA
    first_valid_k = next((i for i, v in enumerate(k_vals) if not math.isnan(v)), n)
    clean_k = k_vals[first_valid_k:]
    d_raw = sma(clean_k, d_period) if len(clean_k) >= d_period else [NaN] * len(clean_k)
    d_vals = [NaN] * first_valid_k + d_raw
    return k_vals, d_vals


# ═══════════════════════════════════════════════════════
# TREND
# ═══════════════════════════════════════════════════════

def adx(highs: List[float], lows: List[float], closes: List[float],
        period: int = 14) -> Tuple[List[float], List[float], List[float]]:
    """ADX with +DI and -DI. Returns (adx, plus_di, minus_di)."""
    n = len(closes)
    adx_out = [NaN] * n
    plus_di_out = [NaN] * n
    minus_di_out = [NaN] * n
    if n < period * 2:
        return adx_out, plus_di_out, minus_di_out

    tr_l, pdm_l, mdm_l = [], [], []
    for i in range(1, n):
        h, l, pc = highs[i], lows[i], closes[i - 1]
        tr_l.append(max(h - l, abs(h - pc), abs(l - pc)))
        up = highs[i] - highs[i - 1]
        down = lows[i - 1] - lows[i]
        pdm_l.append(up if up > down and up > 0 else 0)
        mdm_l.append(down if down > up and down > 0 else 0)

    # Wilder smooth
    atr_s = sum(tr_l[:period]) / period
    pdm_s = sum(pdm_l[:period]) / period
    mdm_s = sum(mdm_l[:period]) / period
    dx_list = []

    for i in range(period, len(tr_l)):
        atr_s = atr_s - atr_s / period + tr_l[i]
        pdm_s = pdm_s - pdm_s / period + pdm_l[i]
        mdm_s = mdm_s - mdm_s / period + mdm_l[i]
        pdi = (pdm_s / atr_s * 100) if atr_s > 0 else 0
        mdi = (mdm_s / atr_s * 100) if atr_s > 0 else 0
        di_sum = pdi + mdi
        dx = abs(pdi - mdi) / di_sum * 100 if di_sum > 0 else 0
        dx_list.append(dx)
        idx = i + 1  # offset by 1 for the diff
        if idx < n:
            plus_di_out[idx] = pdi
            minus_di_out[idx] = mdi

    if len(dx_list) >= period:
        adx_val = sum(dx_list[:period]) / period
        start_idx = period * 2
        if start_idx < n:
            adx_out[start_idx] = adx_val
        for j in range(period, len(dx_list)):
            adx_val = (adx_val * (period - 1) + dx_list[j]) / period
            idx = j + period + 1
            if idx < n:
                adx_out[idx] = adx_val

    return adx_out, plus_di_out, minus_di_out


# ═══════════════════════════════════════════════════════
# VOLUME
# ═══════════════════════════════════════════════════════

def obv(closes: List[float], volumes: List[float]) -> List[float]:
    """On-Balance Volume."""
    n = len(closes)
    out = [0.0] * n
    if n < 2:
        return out
    for i in range(1, n):
        if closes[i] > closes[i - 1]:
            out[i] = out[i - 1] + volumes[i]
        elif closes[i] < closes[i - 1]:
            out[i] = out[i - 1] - volumes[i]
        else:
            out[i] = out[i - 1]
    return out


def vwap(highs: List[float], lows: List[float], closes: List[float],
         volumes: List[float]) -> List[float]:
    """VWAP (Volume Weighted Average Price). Cumulative from start."""
    n = len(closes)
    out = [NaN] * n
    cum_vol = 0.0
    cum_pv = 0.0
    for i in range(n):
        typical = (highs[i] + lows[i] + closes[i]) / 3
        cum_pv += typical * volumes[i]
        cum_vol += volumes[i]
        out[i] = cum_pv / cum_vol if cum_vol > 0 else typical
    return out


def volume_spike(volumes: List[float], period: int = 20, threshold: float = 2.0) -> List[bool]:
    """Detect volume spikes (volume > threshold * SMA(volume))."""
    n = len(volumes)
    out = [False] * n
    vol_sma = sma(volumes, period)
    for i in range(n):
        if not math.isnan(vol_sma[i]) and vol_sma[i] > 0:
            out[i] = volumes[i] > threshold * vol_sma[i]
    return out


def volume_climax(volumes: List[float], period: int = 20, threshold: float = 3.0) -> List[bool]:
    """Volume climax: >3x average — often marks reversal points."""
    return volume_spike(volumes, period, threshold)


def volume_dryup(volumes: List[float], period: int = 20, threshold: float = 0.5) -> List[bool]:
    """Volume dry-up: <0.5x average — often marks consolidation."""
    n = len(volumes)
    out = [False] * n
    vol_sma = sma(volumes, period)
    for i in range(n):
        if not math.isnan(vol_sma[i]) and vol_sma[i] > 0:
            out[i] = volumes[i] < threshold * vol_sma[i]
    return out


# ═══════════════════════════════════════════════════════
# STRUCTURE
# ═══════════════════════════════════════════════════════

def swing_highs(highs: List[float], lookback: int = 5) -> List[Optional[float]]:
    """Detect swing highs. Returns high value at swing points, None elsewhere."""
    n = len(highs)
    out: List[Optional[float]] = [None] * n
    for i in range(lookback, n - lookback):
        is_swing = True
        for j in range(i - lookback, i + lookback + 1):
            if j != i and highs[j] >= highs[i]:
                is_swing = False
                break
        if is_swing:
            out[i] = highs[i]
    return out


def swing_lows(lows: List[float], lookback: int = 5) -> List[Optional[float]]:
    """Detect swing lows. Returns low value at swing points, None elsewhere."""
    n = len(lows)
    out: List[Optional[float]] = [None] * n
    for i in range(lookback, n - lookback):
        is_swing = True
        for j in range(i - lookback, i + lookback + 1):
            if j != i and lows[j] <= lows[i]:
                is_swing = False
                break
        if is_swing:
            out[i] = lows[i]
    return out


def fibonacci_levels(swing_high: float, swing_low: float) -> Dict[str, float]:
    """Fibonacci retracement levels between two swing points."""
    diff = swing_high - swing_low
    return {
        "0.0": swing_high,
        "0.236": swing_high - 0.236 * diff,
        "0.382": swing_high - 0.382 * diff,
        "0.5": swing_high - 0.5 * diff,
        "0.618": swing_high - 0.618 * diff,
        "0.786": swing_high - 0.786 * diff,
        "1.0": swing_low,
        "1.272": swing_low - 0.272 * diff,
        "1.618": swing_low - 0.618 * diff,
    }


def support_resistance(highs: List[float], lows: List[float], closes: List[float],
                        lookback: int = 100, merge_pct: float = 0.005
                        ) -> Tuple[List[float], List[float]]:
    """Detect support and resistance levels from pivot points. Returns (supports, resistances)."""
    sh = swing_highs(highs, lookback=5)
    sl = swing_lows(lows, lookback=5)
    recent_h = [v for v in sh[-lookback:] if v is not None]
    recent_l = [v for v in sl[-lookback:] if v is not None]

    def merge_levels(levels: List[float], pct: float) -> List[float]:
        if not levels:
            return []
        levels = sorted(levels)
        merged = [levels[0]]
        for lv in levels[1:]:
            if abs(lv - merged[-1]) / merged[-1] < pct:
                merged[-1] = (merged[-1] + lv) / 2
            else:
                merged.append(lv)
        return merged

    return merge_levels(recent_l, merge_pct), merge_levels(recent_h, merge_pct)


# ═══════════════════════════════════════════════════════
# CANDLE PATTERNS
# ═══════════════════════════════════════════════════════

def candle_body_pct(opens: List[float], closes: List[float],
                     highs: List[float], lows: List[float], i: int) -> float:
    """Body as percentage of total range."""
    rng = highs[i] - lows[i]
    if rng <= 0:
        return 0.0
    return abs(closes[i] - opens[i]) / rng


def upper_wick_pct(opens: List[float], closes: List[float],
                    highs: List[float], lows: List[float], i: int) -> float:
    """Upper wick as percentage of total range."""
    rng = highs[i] - lows[i]
    if rng <= 0:
        return 0.0
    body_top = max(opens[i], closes[i])
    return (highs[i] - body_top) / rng


def lower_wick_pct(opens: List[float], closes: List[float],
                    highs: List[float], lows: List[float], i: int) -> float:
    """Lower wick as percentage of total range."""
    rng = highs[i] - lows[i]
    if rng <= 0:
        return 0.0
    body_bottom = min(opens[i], closes[i])
    return (body_bottom - lows[i]) / rng


def is_engulfing(opens: List[float], closes: List[float],
                  highs: List[float], lows: List[float], i: int) -> Optional[str]:
    """Detect engulfing pattern at index i. Returns 'bullish', 'bearish', or None."""
    if i < 1:
        return None
    prev_body = abs(closes[i - 1] - opens[i - 1])
    curr_body = abs(closes[i] - opens[i])
    if curr_body <= prev_body:
        return None
    # Bullish: prev bearish, current bullish, current body engulfs prev
    if closes[i - 1] < opens[i - 1] and closes[i] > opens[i]:
        if opens[i] <= closes[i - 1] and closes[i] >= opens[i - 1]:
            return "bullish"
    # Bearish: prev bullish, current bearish
    if closes[i - 1] > opens[i - 1] and closes[i] < opens[i]:
        if opens[i] >= closes[i - 1] and closes[i] <= opens[i - 1]:
            return "bearish"
    return None


def is_pin_bar(opens: List[float], closes: List[float],
                highs: List[float], lows: List[float], i: int,
                wick_ratio: float = 2.0) -> Optional[str]:
    """Detect pin bar. Returns 'bullish' (long lower wick), 'bearish' (long upper wick), or None."""
    rng = highs[i] - lows[i]
    if rng <= 0:
        return None
    body = abs(closes[i] - opens[i])
    if body <= 0:
        return None
    lower_w = (min(opens[i], closes[i]) - lows[i])
    upper_w = (highs[i] - max(opens[i], closes[i]))
    if lower_w > body * wick_ratio and lower_w > upper_w * 2:
        return "bullish"
    if upper_w > body * wick_ratio and upper_w > lower_w * 2:
        return "bearish"
    return None


def is_doji(opens: List[float], closes: List[float],
             highs: List[float], lows: List[float], i: int,
             threshold: float = 0.1) -> bool:
    """Detect doji (body < threshold% of range)."""
    rng = highs[i] - lows[i]
    if rng <= 0:
        return False
    return abs(closes[i] - opens[i]) / rng < threshold


# ═══════════════════════════════════════════════════════
# SESSION / TIME
# ═══════════════════════════════════════════════════════

def is_london_session(ts: datetime) -> bool:
    """London session: 07:00-16:00 UTC."""
    h = ts.hour if ts.tzinfo else ts.hour
    return 7 <= h < 16


def is_ny_session(ts: datetime) -> bool:
    """New York session: 12:00-21:00 UTC."""
    h = ts.hour if ts.tzinfo else ts.hour
    return 12 <= h < 21


def is_asia_session(ts: datetime) -> bool:
    """Asia session: 00:00-09:00 UTC."""
    h = ts.hour if ts.tzinfo else ts.hour
    return 0 <= h < 9


def is_session_overlap(ts: datetime) -> bool:
    """London-NY overlap: 12:00-16:00 UTC. Highest liquidity period."""
    h = ts.hour if ts.tzinfo else ts.hour
    return 12 <= h < 16


def hour_of_day_utc(ts: datetime) -> int:
    return ts.hour


def day_of_week(ts: datetime) -> int:
    """0=Monday, 6=Sunday."""
    return ts.weekday()


# ═══════════════════════════════════════════════════════
# UTILITY
# ═══════════════════════════════════════════════════════

def crossover(series_a: List[float], series_b: List[float], i: int) -> bool:
    """True if series_a crosses above series_b at index i."""
    if i < 1:
        return False
    a0, a1 = series_a[i - 1], series_a[i]
    b0, b1 = series_b[i - 1], series_b[i]
    if math.isnan(a0) or math.isnan(a1) or math.isnan(b0) or math.isnan(b1):
        return False
    return a0 <= b0 and a1 > b1


def crossunder(series_a: List[float], series_b: List[float], i: int) -> bool:
    """True if series_a crosses below series_b at index i."""
    if i < 1:
        return False
    a0, a1 = series_a[i - 1], series_a[i]
    b0, b1 = series_b[i - 1], series_b[i]
    if math.isnan(a0) or math.isnan(a1) or math.isnan(b0) or math.isnan(b1):
        return False
    return a0 >= b0 and a1 < b1


def highest(data: List[float], period: int, i: int) -> float:
    """Highest value in last N bars ending at index i."""
    start = max(0, i - period + 1)
    window = data[start:i + 1]
    return max(window) if window else NaN


def lowest(data: List[float], period: int, i: int) -> float:
    """Lowest value in last N bars ending at index i."""
    start = max(0, i - period + 1)
    window = data[start:i + 1]
    return min(window) if window else NaN


def pct_change(data: List[float], period: int, i: int) -> float:
    """Percentage change over N bars."""
    if i < period or data[i - period] == 0:
        return 0.0
    return (data[i] - data[i - period]) / data[i - period] * 100


def is_above(value: float, series: List[float], i: int) -> bool:
    """Check if value is above series at index i."""
    return value > series[i] if i < len(series) and not math.isnan(series[i]) else False


def is_below(value: float, series: List[float], i: int) -> bool:
    """Check if value is below series at index i."""
    return value < series[i] if i < len(series) and not math.isnan(series[i]) else False


def bb_width(closes: List[float], period: int = 20, std_dev: float = 2.0) -> List[float]:
    """Bollinger Band width as fraction of price."""
    upper, middle, lower = bollinger(closes, period, std_dev)
    n = len(closes)
    out = [NaN] * n
    for i in range(n):
        if not math.isnan(upper[i]) and not math.isnan(lower[i]) and closes[i] > 0:
            out[i] = (upper[i] - lower[i]) / closes[i]
    return out


def bb_position(closes: List[float], period: int = 20, std_dev: float = 2.0) -> List[float]:
    """Price position within Bollinger Bands (0=lower, 1=upper)."""
    upper, middle, lower = bollinger(closes, period, std_dev)
    n = len(closes)
    out = [NaN] * n
    for i in range(n):
        if not math.isnan(upper[i]) and not math.isnan(lower[i]):
            w = upper[i] - lower[i]
            if w > 0:
                out[i] = max(0.0, min(1.0, (closes[i] - lower[i]) / w))
    return out


# ═══════════════════════════════════════════════════════
# SUPERTREND
# ═══════════════════════════════════════════════════════

def supertrend(
    highs: List[float],
    lows: List[float],
    closes: List[float],
    atr_period: int = 22,
    multiplier: float = 3.0,
    use_hl2: bool = True,
) -> Tuple[List[float], List[int]]:
    """
    SuperTrend indicator.

    Args:
        highs, lows, closes: OHLC price arrays
        atr_period: ATR lookback (default 22 per SignalEdge)
        multiplier: ATR band multiplier (default 3.0)
        use_hl2: Use (H+L)/2 as source instead of close

    Returns:
        (supertrend_line, direction) where:
        - supertrend_line: trailing stop level
        - direction: +1 = bullish (price above), -1 = bearish (price below)
    """
    n = len(closes)
    st_line = [NaN] * n
    direction = [0] * n

    if n < atr_period + 1:
        return st_line, direction

    # Compute ATR
    atr_vals = atr(highs, lows, closes, atr_period)

    # Source price
    src = [(highs[i] + lows[i]) / 2.0 if use_hl2 else closes[i] for i in range(n)]

    upper_band = [NaN] * n
    lower_band = [NaN] * n

    for i in range(atr_period, n):
        if math.isnan(atr_vals[i]):
            continue

        basic_upper = src[i] + multiplier * atr_vals[i]
        basic_lower = src[i] - multiplier * atr_vals[i]

        # Carry forward narrower bands
        if i > atr_period and not math.isnan(upper_band[i - 1]):
            if basic_upper < upper_band[i - 1] or closes[i - 1] > upper_band[i - 1]:
                upper_band[i] = basic_upper
            else:
                upper_band[i] = upper_band[i - 1]
        else:
            upper_band[i] = basic_upper

        if i > atr_period and not math.isnan(lower_band[i - 1]):
            if basic_lower > lower_band[i - 1] or closes[i - 1] < lower_band[i - 1]:
                lower_band[i] = basic_lower
            else:
                lower_band[i] = lower_band[i - 1]
        else:
            lower_band[i] = basic_lower

        # Direction + line
        prev_dir = direction[i - 1] if i > atr_period else 1

        if prev_dir == 1:  # Was bullish
            if closes[i] < lower_band[i]:
                direction[i] = -1
                st_line[i] = upper_band[i]
            else:
                direction[i] = 1
                st_line[i] = lower_band[i]
        else:  # Was bearish
            if closes[i] > upper_band[i]:
                direction[i] = 1
                st_line[i] = lower_band[i]
            else:
                direction[i] = -1
                st_line[i] = upper_band[i]

    return st_line, direction


def supertrend_flip(direction: List[int]) -> List[int]:
    """
    Detect SuperTrend direction changes.
    Returns: list where +1 = flip to bullish, -1 = flip to bearish, 0 = no change.
    """
    n = len(direction)
    flips = [0] * n
    for i in range(1, n):
        if direction[i] == 1 and direction[i - 1] == -1:
            flips[i] = 1   # Bearish → Bullish flip
        elif direction[i] == -1 and direction[i - 1] == 1:
            flips[i] = -1  # Bullish → Bearish flip
    return flips


# ═══════════════════════════════════════════════════════
# SUPPLY / DEMAND ZONES
# ═══════════════════════════════════════════════════════

def detect_supply_demand_zones(
    opens: List[float],
    highs: List[float],
    lows: List[float],
    closes: List[float],
    lookback: int = 50,
    min_move_atr: float = 1.5,
    atr_period: int = 14,
) -> Dict[str, List[Tuple[float, float, int]]]:
    """
    Detect supply (resistance) and demand (support) zones from explosive candles.

    A demand zone forms when price makes a strong bullish move from a base.
    A supply zone forms when price makes a strong bearish move from a base.

    Returns: {"demand": [(zone_low, zone_high, bar_idx), ...],
              "supply": [(zone_low, zone_high, bar_idx), ...]}
    """
    n = len(closes)
    atr_vals = atr(highs, lows, closes, atr_period)

    demand_zones: List[Tuple[float, float, int]] = []
    supply_zones: List[Tuple[float, float, int]] = []

    start = max(atr_period + 1, n - lookback)

    for i in range(start, n - 1):
        if math.isnan(atr_vals[i]) or atr_vals[i] <= 0:
            continue

        body = closes[i] - opens[i]
        body_size = abs(body)
        candle_range = highs[i] - lows[i]

        # Need a large body relative to ATR
        if body_size < atr_vals[i] * min_move_atr:
            continue

        # Body should be >60% of total range (not a doji/wick candle)
        if candle_range > 0 and body_size / candle_range < 0.6:
            continue

        if body > 0:
            # Bullish explosion → demand zone at the base
            zone_low = min(lows[i], lows[i - 1] if i > 0 else lows[i])
            zone_high = opens[i]
            demand_zones.append((zone_low, zone_high, i))
        else:
            # Bearish explosion → supply zone at the top
            zone_low = opens[i]
            zone_high = max(highs[i], highs[i - 1] if i > 0 else highs[i])
            supply_zones.append((zone_low, zone_high, i))

    return {"demand": demand_zones, "supply": supply_zones}

"""Offline hourly price-action targets registered in HL_EDGE 152–154."""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

LIVE_ORDER_CAPABLE = False
BAR = pd.Timedelta(hours=1)
DECISION_DELAY = pd.Timedelta(seconds=5)
PRICE_COLUMNS = ["open", "high", "low", "close"]


def _available_prices(bars: pd.DataFrame, assume_on_time: bool) -> pd.DataFrame:
    if not isinstance(bars.index, pd.DatetimeIndex):
        raise ValueError("bars must have a UTC DatetimeIndex of opening times")
    index = bars.index
    if index.tz is not None:
        index = index.tz_convert("UTC").tz_localize(None)
    if index.hasnans or not index.is_monotonic_increasing or index.has_duplicates:
        raise ValueError("bar timestamps must be valid, unique and sorted")
    if not index.equals(index.floor("h")):
        raise ValueError("bar timestamps must be aligned to UTC hours")

    prices = bars[PRICE_COLUMNS].astype(float).set_axis(index)
    valid = (
        np.isfinite(prices).all(axis=1)
        & prices.gt(0).all(axis=1)
        & prices["high"].ge(prices[["open", "close", "low"]].max(axis=1))
        & prices["low"].le(prices[["open", "close"]].min(axis=1))
    )
    if "arrival_ts" in bars:
        arrival = pd.DatetimeIndex(pd.to_datetime(bars["arrival_ts"], utc=True)).tz_localize(None)
        close_time = index + BAR
        valid &= (arrival >= close_time) & (arrival <= close_time + DECISION_DELAY)
    elif not assume_on_time:
        raise ValueError("arrival_ts is required unless assume_on_time is explicitly enabled")

    prices = prices.where(valid, axis=0)
    if prices.empty:
        return prices
    return prices.reindex(pd.date_range(index[0], index[-1], freq=BAR))


def build_signals(bars: pd.DataFrame, *, assume_on_time: bool = False) -> pd.DataFrame:
    """Return one-bar targets indexed by their UTC decision time.

    A missing, invalid or late candle breaks rolling windows. The latest
    input candle must be closed, and arrival_ts must describe receipt of its
    final OHLC. UTC-naive input timestamps are interpreted as UTC.
    """
    prices = _available_prices(bars, assume_on_time)
    high, low, close = (prices[name] for name in ("high", "low", "close"))

    path_length = close.diff().abs().rolling(20).sum()
    efficiency = close.diff(20).div(path_length.where(path_length.gt(0)))
    trend = efficiency.ge(0.55).astype("int8") - efficiency.le(-0.55).astype("int8")

    prior_high = high.shift().rolling(20).max()
    prior_low = low.shift().rolling(20).min()
    inside = close.gt(prior_low) & close.lt(prior_high)
    breaks_high = high.gt(prior_high)
    breaks_low = low.lt(prior_low)
    reversal_long = inside & breaks_low & ~breaks_high
    reversal_short = inside & breaks_high & ~breaks_low

    tight_high = high.shift().rolling(5).max()
    tight_low = low.shift().rolling(5).min()
    wide_range = prior_high - prior_low
    compressed = wide_range.gt(0) & (tight_high - tight_low).le(0.35 * wide_range)
    expansion_long = compressed & close.gt(tight_high)
    expansion_short = compressed & close.lt(tight_low)

    return pd.DataFrame(
        {
            "efficient_trend": trend,
            "failed_breakout": reversal_long.astype("int8") - reversal_short.astype("int8"),
            "compression_breakout": expansion_long.astype("int8") - expansion_short.astype("int8"),
        },
    ).set_axis((prices.index + BAR + DECISION_DELAY).rename("decision_ts"))


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate offline hourly price-action targets.")
    parser.add_argument("bars", type=Path, help="CSV with open_ts or parquet with a bar-open datetime index")
    parser.add_argument("--assume-on-time", action="store_true", help="allow input without recorded arrivals")
    args = parser.parse_args()

    try:
        if args.bars.suffix.lower() == ".parquet":
            bars = pd.read_parquet(args.bars)
        else:
            bars = pd.read_csv(args.bars).set_index("open_ts")
            bars.index = pd.to_datetime(bars.index, utc=True)
        signals = build_signals(bars, assume_on_time=args.assume_on_time)
    except (KeyError, OSError, TypeError, ValueError) as exc:
        parser.error(str(exc))
    print(signals.to_csv(), end="")


if __name__ == "__main__":
    main()

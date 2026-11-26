"""Strict fill model shared by the production re-score (pure functions, no I/O).

Rules (docs/research/production/RESCORE.md section 1), carried over from the stop-grid and gold-SAR
lessons, where a 0 ms fill at the triggering tick created an edge that a 10-50 ms delay removed:

* A decision made at venue time t with reaction latency L may only fill on a book state whose venue
  time is >= t + L **and** that is strictly newer than the state that triggered the decision
  ("no fill at the trigger tick").
* Worst of burst: the fill takes the worst price, for our side, over every state of the venue that
  falls in [t_fill, t_fill + burst_ms]. On Hyperliquid this covers the block-cutoff uncertainty and
  the in-block rule that cancels and post-only orders execute before IOC/GTC orders.

Floats are used for research statistics only (GROUND_TRUTH section 0); no venue order sizes are
produced here.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

import numpy as np

LATENCIES_MS: tuple[int, ...] = (1, 5, 10, 25, 50, 100)


def fill_index(times: np.ndarray, t_dec: np.ndarray, latency_ms: float, trigger_idx: np.ndarray) -> np.ndarray:
    """First state index with time >= t_dec + latency and index > trigger_idx (len(times) if none).

    ``times`` must be sorted ascending. ``trigger_idx`` is the index of the state the decision saw
    (-1 if none). The result is always strictly greater than ``trigger_idx``.
    """
    times = np.asarray(times, dtype=float)
    j = np.searchsorted(times, np.asarray(t_dec, dtype=float) + float(latency_ms), side="left")
    return np.maximum(j, np.asarray(trigger_idx) + 1)


def burst_end(times: np.ndarray, j0: np.ndarray, burst_ms: float) -> np.ndarray:
    """Last index whose time is <= times[j0] + burst_ms (j0 itself at least; len-1 capped)."""
    times = np.asarray(times, dtype=float)
    n = len(times)
    j0c = np.minimum(j0, n - 1)
    j1 = np.searchsorted(times, times[j0c] + float(burst_ms), side="right") - 1
    return np.maximum(j1, j0c)


def worst_over_window(values: np.ndarray, j0: np.ndarray, j1: np.ndarray, side: str, max_span: int = 16) -> np.ndarray:
    """Worst value over values[j0..j1] inclusive. side='sell' -> min (we receive it), 'buy' -> max.

    Indices >= len(values) give NaN (no fill possible inside the data). ``max_span`` bounds the
    window length so the vectorised loop stays cheap; windows longer than that are truncated, which
    only makes the result less pessimistic and is reported by the callers' burst settings.
    """
    values = np.asarray(values, dtype=float)
    n = len(values)
    j0 = np.asarray(j0)
    j1 = np.asarray(j1)
    out = np.full(j0.shape, np.nan)
    ok = j0 < n
    if not ok.any():
        return out
    best = np.where(ok, values[np.minimum(j0, n - 1)], np.nan)
    for k in range(1, max_span):
        jk = j0 + k
        m = ok & (jk <= j1) & (jk < n)
        if not m.any():
            break
        v = values[np.minimum(jk, n - 1)]
        if side == "sell":
            best = np.where(m, np.fmin(best, v), best)
        else:
            best = np.where(m, np.fmax(best, v), best)
    out[ok] = best[ok]
    return out


def run_starts(mask: np.ndarray) -> np.ndarray:
    """Indices where a run of True values starts (one trade per run, the cooldown rule)."""
    m = np.asarray(mask, dtype=bool)
    if not len(m):
        return np.zeros(0, dtype=int)
    prev = np.concatenate([[False], m[:-1]])
    return np.where(m & ~prev)[0]


@dataclass(frozen=True)
class FeeTier:
    """One reachable fee tier, in basis points per fill, with how it is reached."""

    venue: str
    product: str
    tier: str
    maker_bp: float
    taker_bp: float
    requirement: str
    source: str


# Official schedules as read on 2026-11-26 (docs/research/mev/D section 1 and E section 2, plus
# docs/research/production/ARCHITECTURE.md section 6). Staking/BNB discounts are multiplicative.
FEE_TIERS: tuple[FeeTier, ...] = (
    FeeTier("hyperliquid", "perp", "T0", 1.5, 4.5, "< $5M 14d weighted volume", "hyperliquid.gitbook.io trading/fees"),
    FeeTier("hyperliquid", "perp", "T1+Silver", 1.2 * 0.85, 4.0 * 0.85, "> $5M 14d weighted vol + 1,000 HYPE staked", "same"),
    FeeTier("hyperliquid", "perp", "T2+Silver", 0.8 * 0.85, 3.5 * 0.85, "> $25M 14d weighted vol + 1,000 HYPE staked", "same"),
    FeeTier("hyperliquid", "perp", "T3+Silver", 0.4 * 0.85, 3.0 * 0.85, "> $100M 14d weighted vol + 1,000 HYPE staked", "same"),
    FeeTier("hyperliquid", "spot", "T0", 4.0, 7.0, "< $5M 14d weighted volume", "same"),
    FeeTier("hyperliquid", "spot", "T1+Silver", 3.0 * 0.85, 6.0 * 0.85, "> $5M 14d weighted vol + 1,000 HYPE staked", "same"),
    FeeTier("hyperliquid", "spot", "T3+Silver", 1.0 * 0.85, 4.0 * 0.85, "> $100M 14d weighted vol + 1,000 HYPE staked", "same"),
    FeeTier("binance", "spot", "VIP0+BNB", 7.5, 7.5, "BNB fee deduction on", "binance.com/en/fee/trading"),
    FeeTier("binance", "spot", "VIP1+BNB", 6.75, 7.5, ">= $1M 30d spot vol (or holder rule) + BNB", "binance.com/en/fee/schedule"),
    FeeTier("binance", "usdm", "VIP0+BNB", 1.8, 4.5, "BNB fee deduction on", "binance.com/en/support/faq/360033544231"),
    FeeTier("binance", "usdm", "VIP1+BNB", 1.62, 4.5, ">= $5M 30d futures vol + BNB", "binance.com/en/fee/schedule (D section 1.2)"),
    FeeTier("bybit", "linear", "VIP0", 2.0, 5.5, "API bots do not get the MNT discount", "bybit.com Trading-Fee-Structure (D section 1.2)"),
    FeeTier("bybit", "linear", "VIP1", 1.8, 4.0, ">= $100k assets or >= $10M 30d deriv vol", "same"),
    FeeTier("okx", "swap", "Lv1", 2.0, 5.0, "base; OKB gives no discount", "okx.com/fees (D section 1.2; page blocked here)"),
    FeeTier("okx", "swap", "VIP1", 1.6, 4.5, ">= $100k assets or >= $5M 30d fut vol", "same"),
)


def tier(venue: str, product: str, name: str) -> FeeTier:
    for t in FEE_TIERS:
        if (t.venue, t.product, t.tier) == (venue, product, name):
            return t
    raise KeyError((venue, product, name))


def crossing_cost_bp(legs: Sequence[tuple[str, str, str, str]]) -> float:
    """Sum of per-fill fees for legs given as (venue, product, tier, 'maker'|'taker')."""
    total = 0.0
    for venue, product, name, role in legs:
        t = tier(venue, product, name)
        total += t.maker_bp if role == "maker" else t.taker_bp
    return total

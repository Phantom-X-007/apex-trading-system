"""Venue fee and carry models, kept apart from the fill model (registration, "Fill model and costs").

A fill of `qty` units at price `px` costs fee_mult x (per_unit_side x qty + taker_bp x 1e-4 x px x qty). Every fill of this rule is a taker fill (stops,
SLs, market closes), so only the taker rate is used. Funding is not charged on the perp venues (holding times are minutes and the book alternates long
and short; the report shows the share of time held across settlements). IC Markets swap is charged per night held through the 17:00 New York rollover by
`swap_cost`, from the symbol's own swap figures when the terminal gives them.

Sources (checked 2026-11-26, see the registration's cost table): HL core 4.5 bp (HL docs, tier 0); HIP-3 standard 9.0 bp and growth mode 0.9 bp
(docs.trade.xyz, tier 0); xyz:GOLD is excluded from growth mode (trade.xyz; the PC's HL universe file shows growthMode empty for it); Binance spot 10 bp
(fee schedule, regular user); Binance USD-M 5.0 bp (venue_profiles.py, unverified: the fee page's table did not render); IC Markets $3.50 a lot (100 oz)
a side for metals (the brief's figure; venue_profiles.py verifies the rate for FX only).
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Dict, Optional

import numpy as np


@dataclass(frozen=True)
class VenueCost:
    name: str
    taker_bp: float = 0.0            # proportional fee a side, bp of notional
    per_unit_side: float = 0.0       # fixed fee a side per unit (USD an ounce for the ECN)
    fee_mult: float = 1.0            # 2.0 in the double-cost test
    source: str = ""
    verified: bool = False

    def doubled(self) -> "VenueCost":
        return replace(self, fee_mult=2.0 * self.fee_mult)

    def zero(self) -> "VenueCost":
        return replace(self, taker_bp=0.0, per_unit_side=0.0, name=self.name + "_gross")

    def per_side(self, px: float, qty: float) -> float:
        return self.fee_mult * (self.per_unit_side * qty + self.taker_bp * 1e-4 * px * qty)


VENUES: Dict[str, VenueCost] = {
    "icm_raw": VenueCost("icm_raw", per_unit_side=3.50 / 100.0, source="brief: $3.50 per lot (100 oz) per side; metals unverified", verified=False),
    "binance_um": VenueCost("binance_um", taker_bp=5.0, source="venue_profiles.py binance_usdm 5.0/2.0, unverified", verified=False),
    "binance_spot": VenueCost("binance_spot", taker_bp=10.0, source="binance.com/en/fee/schedule regular user 0.100%", verified=True),
    "hl_core": VenueCost("hl_core", taker_bp=4.5, source="hyperliquid docs trading/fees tier 0 0.045%", verified=True),
    "hl_hip3_growth": VenueCost("hl_hip3_growth", taker_bp=0.9, source="docs.trade.xyz fees, growth mode tier 0 0.0090%", verified=True),
    "hl_hip3_standard": VenueCost("hl_hip3_standard", taker_bp=9.0, source="docs.trade.xyz fees, standard tier 0 0.090% (xyz:GOLD is not in growth mode)",
                                  verified=True),
    "gross": VenueCost("gross", source="no fee: the mechanism before costs"),
}


def rollover_times_ms(t0_ms: int, t1_ms: int) -> np.ndarray:
    """Every 17:00 New York instant (in UTC ms) in [t0, t1), Monday to Friday sessions (Saturday and Sunday rollovers skipped)."""
    import pandas as pd
    a = pd.Timestamp(t0_ms, unit="ms", tz="UTC").tz_convert("America/New_York").normalize() - pd.Timedelta(days=1)
    b = pd.Timestamp(t1_ms, unit="ms", tz="UTC").tz_convert("America/New_York").normalize() + pd.Timedelta(days=1)
    days = pd.date_range(a, b, freq="D")
    roll = [(d + pd.Timedelta(hours=17)) for d in days if d.weekday() < 5]
    ms = np.array([int(r.tz_convert("UTC").value // 10 ** 6) for r in roll], dtype=np.int64)
    return ms[(ms >= t0_ms) & (ms < t1_ms)]


def swap_cost(trades, swap_long_per_unit: float, swap_short_per_unit: float, triple_weekday: int = 2) -> np.ndarray:
    """Swap paid per trade (positive = cost). A position open across a 17:00 New York rollover pays one night; the rollover on `triple_weekday`
    (0 = Monday, IC Markets: Wednesday) pays three. swap_* are the broker's figures per unit per night with the broker's sign (negative = you pay)."""
    import pandas as pd
    out = np.zeros(len(trades))
    if not len(trades):
        return out
    rolls = rollover_times_ms(int(trades["t0"].min()), int(trades["t1"].max()) + 1)
    if not len(rolls):
        return out
    wd = pd.to_datetime(rolls, unit="ms", utc=True).tz_convert("America/New_York").weekday.to_numpy()
    mult = np.where(wd == triple_weekday, 3.0, 1.0)
    cm = np.concatenate([[0.0], np.cumsum(mult)])
    i0 = np.searchsorted(rolls, trades["t0"].to_numpy(np.int64), side="right")
    i1 = np.searchsorted(rolls, trades["t1"].to_numpy(np.int64), side="right")
    nights = cm[i1] - cm[i0]
    rate = np.where(trades["side"].to_numpy() > 0, swap_long_per_unit, swap_short_per_unit)
    return -(nights * rate * trades["qty"].to_numpy())


def venue_for_cell(cell: str, override: Optional[str] = None) -> VenueCost:
    if override:
        return VENUES[override]
    if cell.startswith("mt5_icm"):
        return VENUES["icm_raw"]
    if cell.startswith("bnspot"):
        return VENUES["binance_spot"]
    if cell.startswith("bnum"):
        return VENUES["binance_um"]
    if cell.startswith("hl_xyz:GOLD") or cell == "hl_xyz_GOLD":
        return VENUES["hl_hip3_standard"]
    if cell.startswith("hl_xyz"):
        return VENUES["hl_hip3_growth"]
    if cell.startswith("hl_"):
        return VENUES["hl_core"]
    raise KeyError(cell)

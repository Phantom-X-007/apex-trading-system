"""Track D production re-score: cross-venue funding and carry with the legs production can reach.

Pure functions only (no network, no files): the fetchers live in scripts/production_rescore_funding.py.
Data measured from this PC with reachable, read-only public sources only:
* Hyperliquid ``fundingHistory`` (hourly) and ``predictedFundings`` (live HL, Binance and Bybit
  predicted rates) on api.hyperliquid.xyz;
* Binance USDⓈ-M settled funding from data.binance.vision monthly ``fundingRate`` archives
  (sha256-checked against the published .CHECKSUM).
Bybit history and all of OKX are not reachable here; they are marked ``needs_server``.

The strategy rule is fixed before looking at the result (no parameter search):
  every Binance settlement window, for each coin, the signal is the trailing 72 h mean of
  (HL funding accrued in the window - Binance settled funding) in bp; the position for the *next*
  window (never the window that produced the signal) is short the richer venue / long the cheaper
  one when |signal| x 21 windows (7 days) exceeds the round-trip cost; it is closed when the signal
  changes sign or drops below half that hurdle. Each open or close pays one crossing on both venues
  plus a basis allowance. P&L is per $1 of notional on each leg.
Floats: research statistics only.
"""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass

import numpy as np



def hl_to_binance(coin: str) -> str:
    """HL perp name -> Binance USDⓈ-M symbol (k-prefixed HL coins are 1000x contracts)."""
    if coin.startswith("k") and len(coin) > 1 and coin[1:].isupper():
        return f"1000{coin[1:]}USDT"
    return f"{coin}USDT"


def parse_binance_funding_csv(raw: bytes) -> list[tuple[int, float, int]]:
    """Parse data.binance.vision fundingRate CSV (calc_time, funding_interval_hours, last_funding_rate)."""
    out = []
    for row in csv.reader(io.StringIO(raw.decode())):
        if not row or not row[0].strip().isdigit():
            continue  # header
        out.append((int(row[0]), float(row[2]), int(row[1])))
    return sorted(out)


@dataclass(frozen=True)
class Costs:
    """Round-trip assumptions for one leg pair, in bp of notional per side."""

    crossing_bp: float      # one fill on each venue (entry or exit)
    basis_allow_bp: float   # entry+exit perp-perp basis slippage allowance per round trip

    @property
    def round_trip_bp(self) -> float:
        return 2 * self.crossing_bp + self.basis_allow_bp


def window_spreads(hl: list[tuple[int, float]], bn: list[tuple[int, float, int]]) -> tuple[np.ndarray, np.ndarray]:
    """Per Binance settlement window: (end_time_ms, HL funding accrued in window - Binance rate) in bp.

    HL pays hourly at the top of the hour; the window (prev_calc, calc] collects the HL payments
    whose time falls in it. Positive = HL richer (short HL / long Binance earns it).
    """
    if len(bn) < 2 or not hl:
        return np.zeros(0), np.zeros(0)
    ht = np.array([x[0] for x in hl], dtype=np.int64)
    hr = np.array([x[1] for x in hl])
    cs = np.concatenate([[0.0], np.cumsum(hr)])
    ends, spr = [], []
    for (t0, _r0, _i0), (t1, r1, _i1) in zip(bn[:-1], bn[1:]):
        # Binance calc_time carries a few ms of jitter after the hour; align to the hour.
        a = np.searchsorted(ht, (t0 // 3_600_000) * 3_600_000, side="right")
        b = np.searchsorted(ht, (t1 // 3_600_000) * 3_600_000, side="right")
        if b <= a:
            continue
        ends.append(t1)
        spr.append((cs[b] - cs[a] - r1) * 1e4)
    return np.array(ends), np.array(spr)


def persistence_strategy(ends: np.ndarray, spr: np.ndarray, costs: Costs, hold_windows: int = 21,
                         lookback_h: float = 72.0) -> dict:
    """Run the fixed rule (module docstring) on one coin's window spreads. Returns P&L in bp of notional."""
    n = len(spr)
    if n < 4:
        return {"windows": int(n), "pnl_bp": 0.0, "trades": 0, "days": 0.0, "exposure": 0.0}
    hurdle = costs.round_trip_bp
    pos = 0
    pnl, trades, exposed = 0.0, 0, 0
    for i in range(1, n):
        # signal from windows that ended at or before i-1: the position applies to window i
        lo = np.searchsorted(ends, ends[i - 1] - lookback_h * 3_600_000, side="right")
        sig = float(np.mean(spr[lo:i]))
        want = pos
        if pos == 0 and abs(sig) * hold_windows > hurdle:
            want = 1 if sig > 0 else -1
        elif pos != 0 and (np.sign(sig) != pos or abs(sig) * hold_windows < hurdle / 2):
            want = 0
        if want != pos:
            # closing and opening each pay half a round trip (one crossing + half the basis allowance)
            legs = abs(want - pos)
            pnl -= legs * (costs.crossing_bp + costs.basis_allow_bp / 2)
            trades += 1
            pos = want
        if pos:
            pnl += pos * spr[i]
            exposed += 1
    if pos:
        pnl -= costs.crossing_bp + costs.basis_allow_bp / 2  # mark the open position closed at the end
    days = (ends[-1] - ends[0]) / 86_400_000
    return {"windows": int(n), "pnl_bp": float(pnl), "trades": int(trades), "days": float(days),
            "exposure": float(exposed / max(n - 1, 1))}


def apr_from_bp(pnl_bp: float, days: float) -> float:
    return pnl_bp / 1e4 * 365 / max(days, 1e-9)

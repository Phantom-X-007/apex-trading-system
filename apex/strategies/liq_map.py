"""Hyperliquid public liquidation map: pure functions (Study 2, H4; docs/pending/inefficiency_liquidation_cascades.md).

Why: Hyperliquid positions are public. Summing open positions by their venue-computed `liquidationPx` gives the price levels where forced
flow is queued. The study asks, forward and out of sample only, whether cascades accelerate through those levels. The map is for
positioning and liquidity provision only; pushing price into a cluster to trigger it is manipulation and out of scope.

Units and conventions
  notional      |szi| x mark, USD (USDC on HL)
  bins          signed distance from the mark in units of `bin_pct` percent of the mark: bin b covers [b, b+1) x bin_pct %
                (b < 0 below the mark). A long is liquidated below the mark, a short above.
  snapshot      what the map knew at `t_ms` (exchange-independent: the time the reads finished). Snapshots are never revised.

No I/O here: scripts/hl_liq_map.py fetches and writes.
"""
from __future__ import annotations

import math
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False

BIN_PCT = 0.25
SPAN_PCT = 15.0
MAP_RADIUS_PCT = 5.0          # the "map level" is the largest cluster within this distance of the mark
HIT_FOLLOW_PCT = 0.5          # a hit: price reaches the level and travels this much further ...
HIT_FOLLOW_MIN = 10           # ... within this many minutes
HORIZON_MIN = 24 * 60


def rank_addresses(trades: pd.DataFrame, top: int = 2000) -> List[str]:
    """Addresses seen as buyer or seller, ranked by traded notional (px x sz), largest first. Columns: px, sz, buyer, seller."""
    if trades is None or not len(trades):
        return []
    ntl = (trades["px"].astype(float) * trades["sz"].astype(float)).to_numpy()
    s = pd.concat([pd.Series(ntl, index=trades["buyer"].astype(str).to_numpy()),
                   pd.Series(ntl, index=trades["seller"].astype(str).to_numpy())])
    s = s[s.index.str.startswith("0x")]
    g = s.groupby(level=0).sum().sort_values(ascending=False, kind="mergesort")
    return list(g.index[:top])


def positions_from_state(state: Mapping) -> List[dict]:
    """Flatten one clearinghouseState into {coin, szi, liq_px, entry_px, lev}. Positions without a liquidation price are kept with
    liq_px None (they cannot be liquidated at any nearby price) so the covered notional is still counted."""
    out = []
    for ap in (state or {}).get("assetPositions") or []:
        p = ap.get("position") or {}
        try:
            szi = float(p.get("szi") or 0.0)
        except (TypeError, ValueError):
            continue
        if szi == 0.0 or not p.get("coin"):
            continue
        lp = p.get("liquidationPx")
        try:
            lp = float(lp) if lp is not None else None
        except (TypeError, ValueError):
            lp = None
        if lp is not None and not (math.isfinite(lp) and lp > 0):
            lp = None
        lev = (p.get("leverage") or {}).get("value")
        out.append({"coin": str(p["coin"]), "szi": szi, "liq_px": lp,
                    "entry_px": float(p.get("entryPx") or 0.0), "lev": float(lev) if lev is not None else float("nan")})
    return out


def build_map(positions: Iterable[Mapping], marks: Mapping[str, float], coins: Optional[Sequence[str]] = None,
              bin_pct: float = BIN_PCT, span_pct: float = SPAN_PCT) -> Dict[str, dict]:
    """Per coin: long and short liquidation notional by bin within +/- span_pct of the mark, plus covered totals.

    A long whose liquidation price is above the mark (already past it, e.g. a stale read) or a short below it is counted in
    `inverted` and left out of the bins: it says the account is about to be liquidated now, not where."""
    want = set(coins) if coins else None
    res: Dict[str, dict] = {}
    for p in positions:
        c = p["coin"]
        if want is not None and c not in want:
            continue
        m = marks.get(c)
        if not m or not math.isfinite(m) or m <= 0:
            continue
        r = res.setdefault(c, {"mark": float(m), "long": {}, "short": {}, "long_ntl": 0.0, "short_ntl": 0.0,
                               "long_mapped": 0.0, "short_mapped": 0.0, "inverted": 0.0, "n": 0})
        ntl = abs(p["szi"]) * m
        side = "long" if p["szi"] > 0 else "short"
        r[side + "_ntl"] += ntl
        r["n"] += 1
        lp = p.get("liq_px")
        if lp is None:
            continue
        d_pct = (lp / m - 1.0) * 100.0
        if (side == "long" and d_pct >= 0) or (side == "short" and d_pct <= 0):
            r["inverted"] += ntl
            continue
        if abs(d_pct) > span_pct:
            continue
        b = int(math.floor(d_pct / bin_pct + 1e-9))       # float noise must not push an exact edge into the next bin
        r[side][b] = r[side].get(b, 0.0) + ntl
        r[side + "_mapped"] += ntl
    return res


def map_levels(cmap: Mapping[str, dict], radius_pct: float = MAP_RADIUS_PCT, bin_pct: float = BIN_PCT) -> Dict[str, dict]:
    """The largest cluster within radius_pct of the mark on each side: {coin: {"long": (price, notional), "short": (price, notional)}}.
    Long level = lower edge... a long cluster in bin b (b < 0) is reached when price falls to the bin's upper edge; we use the bin centre."""
    out: Dict[str, dict] = {}
    lim = int(round(radius_pct / bin_pct))
    for c, r in cmap.items():
        m = r["mark"]
        lv = {}
        for side in ("long", "short"):
            bins = {b: v for b, v in r[side].items() if (-lim <= b < 0 if side == "long" else 0 <= b < lim)}
            if not bins:
                continue
            b = max(sorted(bins), key=lambda k: bins[k])
            lv[side] = (m * (1.0 + (b + 0.5) * bin_pct / 100.0), float(bins[b]), int(b))
        out[c] = lv
    return out


def null_levels(cmap: Mapping[str, dict], seed: int, radius_pct: float = MAP_RADIUS_PCT, bin_pct: float = BIN_PCT) -> Dict[str, dict]:
    """Two nulls per coin and side: the mirror of the map level on the other side of the mark, and a random empty bin on the same side
    within the radius (deterministic in `seed`)."""
    rng = np.random.default_rng(seed)
    levels = map_levels(cmap, radius_pct, bin_pct)
    lim = int(round(radius_pct / bin_pct))
    out: Dict[str, dict] = {}
    for c, lv in levels.items():
        m = cmap[c]["mark"]
        o = {}
        for side, (px, _ntl, b) in lv.items():
            mb = -b - 1
            o[side + "_mirror"] = (m * (1.0 + (mb + 0.5) * bin_pct / 100.0), mb)
            cand = [k for k in (range(-lim, 0) if side == "long" else range(0, lim)) if cmap[c][side].get(k, 0.0) <= 0.0]
            if cand:
                rb = int(rng.choice(cand))
                o[side + "_random"] = (m * (1.0 + (rb + 0.5) * bin_pct / 100.0), rb)
        out[c] = o
    return out


def level_hit(bars: pd.DataFrame, level_px: float, side: str, t0_ms: int, horizon_min: int = HORIZON_MIN,
              follow_pct: float = HIT_FOLLOW_PCT, follow_min: int = HIT_FOLLOW_MIN) -> Tuple[bool, bool]:
    """(reached, accelerated) for one level using 1-minute bars (index = bar open, ms; columns h, l) that OPEN at or after t0_ms.

    side "long": the level is below; reached when a bar's low <= level; accelerated when some bar within follow_min minutes of the
    reaching bar (inclusive) trades follow_pct % below the level. Mirror for "short". Bars before t0_ms are never read (causal)."""
    b = bars[(bars.index >= t0_ms) & (bars.index < t0_ms + horizon_min * 60_000)]
    if not len(b):
        return False, False
    lo, hi = b["l"].to_numpy(float), b["h"].to_numpy(float)
    if side == "long":
        idx = np.flatnonzero(lo <= level_px)
        if not len(idx):
            return False, False
        i = int(idx[0])
        return True, bool((lo[i:i + follow_min + 1] <= level_px * (1 - follow_pct / 100)).any())
    idx = np.flatnonzero(hi >= level_px)
    if not len(idx):
        return False, False
    i = int(idx[0])
    return True, bool((hi[i:i + follow_min + 1] >= level_px * (1 + follow_pct / 100)).any())

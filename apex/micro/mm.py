"""Market-making core: Avellaneda-Stoikov quoting, kill switches, and a conservative simulator.

Quoting (Avellaneda & Stoikov 2008, with the perp funding term of arXiv 2605.06405):
  reservation r = s − q·γ·σ²·τ − q·f·τ_f      (q inventory, f funding rate per unit time held)
  half-spread δ = ½·γ·σ²·τ + (1/γ)·ln(1 + γ/κ)
  bid = r − δ, ask = r + δ, both floored to at least `min_half_spread_bps` and the tick.

Kill switches (ported from PLUG X INTA `execution-mm`): admin kill, realised-vol breach,
inventory outside owner bands (quote only the reducing side), toxicity breach (recent markouts
against our fills beyond a threshold → widen or stop).

Simulator: a resting quote fills only when a trade prints THROUGH it (strictly beyond our price),
never on touch, which ignores queue position and is therefore still optimistic for the touch but
conservative for size; fees/rebates applied per fill; inventory marked to mid. Validate on
recorded data before risking anything, and compare against simple fixed-spread quoting.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

from .features import mid


@dataclass
class ASParams:
    gamma: float = 0.1             # risk aversion
    kappa: float = 1.5             # order-arrival decay (fit from data: λ(δ) = A·e^(−κδ), δ in bps)
    horizon_s: float = 60.0        # τ: inventory horizon
    funding_per_s: float = 0.0     # signed funding rate per second (perps); long pays when > 0
    min_half_spread_bps: float = 1.0
    order_size: float = 0.001
    max_inventory: float = 0.01    # inventory band (absolute)
    max_vol_bps: float = 30.0      # realised vol (per √s, bps) kill threshold
    toxicity_bps: float = 2.0      # mean adverse markout on our recent fills that triggers stop
    maker_fee_bps: float = 0.0     # negative = rebate
    tick: float = 0.1


def as_quotes(mid_px: float, inventory: float, sigma_bps_per_sqrt_s: float, p: ASParams) -> Dict[str, float]:
    """Return {'bid','ask','reservation','half_spread_bps'} in price units. σ in bps per √second."""
    sig = sigma_bps_per_sqrt_s
    tau = p.horizon_s
    q = inventory / max(p.order_size, 1e-12)            # inventory in order units
    res_bps = -q * p.gamma * sig ** 2 * tau - q * p.funding_per_s * 1e4 * tau
    half = 0.5 * p.gamma * sig ** 2 * tau + (1.0 / p.gamma) * math.log(1 + p.gamma / p.kappa)
    half = max(half, p.min_half_spread_bps)
    r = mid_px * (1 + res_bps * 1e-4)
    bid = math.floor(r * (1 - half * 1e-4) / p.tick) * p.tick
    ask = math.ceil(r * (1 + half * 1e-4) / p.tick) * p.tick
    return {"bid": bid, "ask": ask, "reservation": r, "half_spread_bps": half}


def kill_state(inventory: float, sigma_bps_per_sqrt_s: Optional[float], recent_markout_bps: Optional[float],
               p: ASParams, admin_kill: bool = False) -> Dict:
    reasons: List[str] = []
    if admin_kill:
        reasons.append("admin_kill")
    if sigma_bps_per_sqrt_s is None or sigma_bps_per_sqrt_s > p.max_vol_bps:
        reasons.append("volatility_breach")   # missing vol is treated as a breach, never assumed calm
    if recent_markout_bps is not None and recent_markout_bps > p.toxicity_bps:
        reasons.append("toxicity_breach")
    allow_bid = not reasons and inventory < p.max_inventory
    allow_ask = not reasons and inventory > -p.max_inventory
    # outside the band: still allow the reducing side unless a hard kill fired
    hard = {"admin_kill", "volatility_breach", "toxicity_breach"} & set(reasons)
    if not hard:
        if inventory >= p.max_inventory:
            reasons.append("inventory_breach_long")
        if inventory <= -p.max_inventory:
            reasons.append("inventory_breach_short")
    return {"reasons": reasons, "allow_bid": allow_bid, "allow_ask": allow_ask}


@dataclass
class MMResult:
    fills: pd.DataFrame
    pnl: pd.Series
    stats: Dict = field(default_factory=dict)


def simulate(book: pd.DataFrame, trades: pd.DataFrame, p: ASParams, requote_ms: int = 100, vol_window: int = 600,
             markout_ms: int = 5000) -> MMResult:
    """Event-driven AS simulation on recorded data (book snapshots + aggTrades)."""
    m = mid(book)
    ts = book["ts"].to_numpy()
    dt_s = np.median(np.diff(ts)) / 1000 if len(ts) > 1 else 0.1
    r = np.log(m).diff() * 1e4
    sigma = (r.rolling(vol_window, min_periods=vol_window // 4).std() / math.sqrt(max(dt_s, 1e-3))).to_numpy()
    tt, tp, tq = trades["ts"].to_numpy(), trades["price"].to_numpy(), trades["qty"].to_numpy()
    inv, cash = 0.0, 0.0
    fills, eq = [], []
    j = 0
    last_q = -1e18
    quotes = None
    mids = m.to_numpy()
    fill_mid_hist: List[tuple] = []
    for i in range(1, len(ts)):
        now = ts[i]
        # trades between previous and this snapshot can hit the quotes resting from the previous requote
        while j < len(tt) and tt[j] <= now:
            if quotes is not None:
                if quotes["allow_bid"] and tp[j] < quotes["bid"]:
                    q = min(p.order_size, tq[j])
                    inv += q
                    cash -= q * quotes["bid"] * (1 + p.maker_fee_bps * 1e-4)
                    fills.append((tt[j], 1, quotes["bid"], q))
                    fill_mid_hist.append((tt[j], 1, quotes["bid"]))
                elif quotes["allow_ask"] and tp[j] > quotes["ask"]:
                    q = min(p.order_size, tq[j])
                    inv -= q
                    cash += q * quotes["ask"] * (1 - p.maker_fee_bps * 1e-4)
                    fills.append((tt[j], -1, quotes["ask"], q))
                    fill_mid_hist.append((tt[j], -1, quotes["ask"]))
            j += 1
        if now - last_q >= requote_ms and np.isfinite(sigma[i]):
            # toxicity: markout of our own fills that are at least markout_ms old (no look-ahead)
            recent = [(t, s, px) for (t, s, px) in fill_mid_hist[-50:] if now - t >= markout_ms]
            tox = None
            if recent:
                k = np.searchsorted(ts, [t + markout_ms for (t, _, _) in recent], side="right") - 1
                tox = float(np.mean([-s * (mids[kk] / px - 1) * 1e4 for (_, s, px), kk in zip(recent, k)]))
            ks = kill_state(inv, float(sigma[i]), tox, p)
            qt = as_quotes(mids[i], inv, float(sigma[i]), p)
            quotes = {**qt, **ks}
            last_q = now
        eq.append((now, cash + inv * mids[i]))
    f = pd.DataFrame(fills, columns=["ts", "side", "price", "qty"])
    pnl = pd.Series([e for _, e in eq], index=pd.to_datetime([t for t, _ in eq], unit="ms"))
    stats = {"fills": len(f), "final_pnl": float(pnl.iloc[-1]) if len(pnl) else 0.0,
             "max_inventory": float(np.abs(np.cumsum(f["side"] * f["qty"])).max()) if len(f) else 0.0,
             "pnl_min": float(pnl.min()) if len(pnl) else 0.0}
    if len(f):
        mk = np.searchsorted(ts, f["ts"].to_numpy() + markout_ms, side="right") - 1
        mk = np.clip(mk, 0, len(ts) - 1)
        stats["mean_markout_bps"] = float(np.mean(f["side"].to_numpy() * (mids[mk] / f["price"].to_numpy() - 1) * 1e4))
    return MMResult(f, pnl, stats)

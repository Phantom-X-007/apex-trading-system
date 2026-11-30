"""Strategy 3: Hyperliquid Declared-TWAP Metaorder Flow & Post-Completion Reversion (`twap_metaorder`).

Mathematical Specification
--------------------------
Economic Mechanism & Counterparty:
  Hyperliquid exposes on-chain TWAP declarations publicly (recorded by APEX's twap_lifecycle).
  Large mechanical TWAPs execute fixed slices every 30 seconds regardless of price impact:
    - Leg A (Active Flow): when net remaining active TWAP notional on coin `i` at bar close `t`
      satisfies `|Q_rem_{i,t}| / ADV_{i,t} >= active_adv_thresh` (default 0.5%) with remaining
      duration >= `min_rem_minutes` (30 min), align with the forced mechanical flow until completion.
    - Leg B (Post-Completion Grossman-Miller Reversion): when a large TWAP (`Q_total / ADV >= rev_adv_thresh`,
      default 1.0%) completes at `end_ms <= t_close` AND the coin moved in the TWAP's direction during
      execution by at least `impact_z * sigma_{4h}` (default 1.0 sigma), fade the temporary impact
      for `rev_hold_h` hours (default 4 h).

Causality & Arrival Latency:
  - Every TWAP declaration is visible ONLY for bars whose decision time `t_decision >= recv_ms + latency_ms`.
  - A TWAP completion is visible ONLY for bars where `end_ms + latency_ms <= t_decision` (never anticipates
    an early cancel or completion before it happens!).
  - Positions decided at bar `t`'s close earn bar `t + 1`'s return and funding (`w.shift(1)`).

Cost & Risk Model:
  - Perp taker 4.5 bp + slippage 6.0 bp per side (mid-cap liquidity reality), scaled by `cost_mult`.
  - Hourly funding charged on held positions (`-held * funding_rate`).
  - Per-coin cap `max_coin` (0.05 matching mainnet pilot), gross cap `max_gross` (1.0).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Mapping, Dict, List, Optional, Sequence

import numpy as np
import pandas as pd

TAKER_BP = 4.5
SLIP_BP = 6.0


@dataclass(frozen=True)
class TwapEvent:
    coin: str
    side: int                   # +1 buy TWAP, -1 sell TWAP
    total_usd: float
    start_ms: int
    end_ms: int                 # actual or scheduled completion ms (visible only once <= decision_ms)
    recv_ms: int                # receipt time when declaration became publicly observable
    scheduled_end_ms: int       # initial scheduled end known at recv_ms (causal!)


@dataclass(frozen=True)
class TwapConfig:
    active_adv_thresh: float = 0.005     # 0.5% of 24h ADV remaining triggers Leg A
    min_rem_minutes: float = 30.0
    rev_adv_thresh: float = 0.010        # 1.0% of 24h ADV completed triggers Leg B
    impact_z: float = 1.0                # require >= 1.0 sigma impact during TWAP before fading
    rev_hold_h: int = 4                  # fade hold duration in hourly bars
    latency_ms: int = 5_000              # 5 s public feed arrival latency
    max_coin: float = 0.05               # mainnet pilot 5% cap parity
    max_gross: float = 1.0
    enable_active: bool = True
    enable_reversion: bool = True
    cost_mult: float = 1.0


def build_twap_weights(
    closes: pd.DataFrame,
    adv_usd: pd.DataFrame,
    events: Sequence[TwapEvent],
    cfg: TwapConfig = TwapConfig(),
) -> pd.DataFrame:
    """Strictly causal hourly weight matrix driven by public TWAP declarations & completions.

    `closes` and `adv_usd` are hourly bars labelled by bar open `t` (decision at close = `t + 1h`).
    """
    if closes.empty:
        return pd.DataFrame(index=closes.index, columns=closes.columns, dtype=float)
    log_ret = np.log(closes.where(closes > 0)).diff()
    vol_4h = log_ret.rolling(24 * 7, min_periods=24).std() * math.sqrt(4.0)
    bar_ms = 3_600_000

    # Pre-index bar close timestamps (naive UTC -> epoch ms)
    idx_ms = ((closes.index.view("int64") // 10**6) + bar_ms).astype("int64")
    weights = np.zeros((len(closes), len(closes.columns)), dtype=float)
    col_pos = {c: j for j, c in enumerate(closes.columns)}

    for i, decision_ms in enumerate(idx_ms):
        w_bar: Dict[str, float] = {}
        for ev in events:
            if ev.coin not in col_pos:
                continue
            if ev.recv_ms + cfg.latency_ms > decision_ms:
                continue                          # STRICT CAUSALITY: declaration not yet observed!
            j = col_pos[ev.coin]
            adv = float(adv_usd.iloc[i, j]) if i < len(adv_usd) else float("nan")
            px_now = float(closes.iloc[i, j])
            if not (math.isfinite(adv) and adv > 0 and math.isfinite(px_now) and px_now > 0):
                continue

            # Determine strictly causal status at decision_ms
            completed_known = (ev.end_ms + cfg.latency_ms) <= decision_ms
            if not completed_known and cfg.enable_active and ev.start_ms <= decision_ms < ev.scheduled_end_ms:
                dur = max(1, ev.scheduled_end_ms - ev.start_ms)
                rem_ms = ev.scheduled_end_ms - decision_ms
                if rem_ms >= cfg.min_rem_minutes * 60_000:
                    rem_usd = ev.total_usd * (rem_ms / float(dur))
                    ratio = rem_usd / adv
                    if ratio >= cfg.active_adv_thresh:
                        mag = min(cfg.max_coin, cfg.max_coin * min(1.0, ratio / (2.0 * cfg.active_adv_thresh)))
                        w_bar[ev.coin] = w_bar.get(ev.coin, 0.0) + ev.side * mag
            elif completed_known and cfg.enable_reversion:
                since_end_h = (decision_ms - ev.end_ms) / 3_600_000.0
                if 0.0 <= since_end_h < cfg.rev_hold_h:
                    ratio = ev.total_usd / adv
                    if ratio >= cfg.rev_adv_thresh:
                        # Measure causal price impact from start bar to completion bar (both <= i!)
                        start_idx = int(np.searchsorted(idx_ms, ev.start_ms, side="right")) - 1
                        end_idx = int(np.searchsorted(idx_ms, ev.end_ms, side="right")) - 1
                        start_idx = max(0, min(start_idx, i))
                        end_idx = max(0, min(end_idx, i))
                        p_start = float(closes.iloc[start_idx, j])
                        p_end = float(closes.iloc[end_idx, j])
                        sig = float(vol_4h.iloc[end_idx, j])
                        if p_start > 0 and p_end > 0 and math.isfinite(sig) and sig > 0:
                            impact = ev.side * math.log(p_end / p_start)
                            if impact >= cfg.impact_z * sig:
                                mag = min(cfg.max_coin, cfg.max_coin * min(1.0, ratio / (2.0 * cfg.rev_adv_thresh)))
                                w_bar[ev.coin] = w_bar.get(ev.coin, 0.0) - ev.side * mag

        # Enforce per-coin and gross caps
        capped = {c: max(-cfg.max_coin, min(cfg.max_coin, v)) for c, v in w_bar.items() if abs(v) > 1e-12}
        gross = sum(abs(v) for v in capped.values())
        if gross > cfg.max_gross and gross > 0:
            scale = cfg.max_gross / gross
            capped = {c: v * scale for c, v in capped.items()}
        for c, v in capped.items():
            weights[i, col_pos[c]] = v

    return pd.DataFrame(weights, index=closes.index, columns=closes.columns)


def backtest_twap(
    closes: pd.DataFrame,
    adv_usd: pd.DataFrame,
    funding: pd.DataFrame,
    events: Sequence[TwapEvent],
    cfg: TwapConfig = TwapConfig(),
) -> pd.DataFrame:
    """Strictly causal hourly backtest with taker fees, slippage, and hourly funding."""
    w = build_twap_weights(closes, adv_usd, events, cfg)
    held = w.shift(1).fillna(0.0)
    turnover = w.diff().abs().fillna(w.abs())
    ret = closes.pct_change(fill_method=None).fillna(0.0)
    price_pnl = (held * ret).sum(axis=1)
    funding_pnl = (-held * funding.reindex_like(closes).fillna(0.0)).sum(axis=1)
    side_bp = (TAKER_BP + SLIP_BP) * cfg.cost_mult
    cost = (turnover * (side_bp * 1e-4)).sum(axis=1)
    net = price_pnl + funding_pnl - cost
    return pd.DataFrame({
        "price_pnl": price_pnl,
        "funding_pnl": funding_pnl,
        "cost": cost,
        "net": net,
        "gross": held.abs().sum(axis=1),
        "turnover": turnover.sum(axis=1),
    }, index=closes.index)


EXECUTION_MODE = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
WAVE33_INFRA_UPGRADED = True


def apply_wave33_infra_overlay(
    telemetry: Mapping[str, object] | None,
    *,
    now_ms: int,
    max_age_ms: int = 5_000,
    reduce_only: bool = False,
    action: str = "OPEN",
) -> dict[str, object]:
    """Export the C04 opposing-fade veto and allocate the TWAP residual.

    TWAP start and end are from a public declaration available in the
    snapshot. Optional completion_received_ms is the receipt of a public
    early completion. Center Book capacity is for the same instrument.
    Urgency is the fraction of alpha decaying in the remaining horizon.

    Supply a point-in-time snapshot with an observed_at_ms UTC timestamp.
    Numeric prices, rates and ratios are finite Decimal values.
    """
    if reduce_only is True or (type(action) is str and action in ("HALT", "FLATTEN")):
        return {"allowed": True, "reason": "RISK_REDUCTION"}
    if reduce_only is not False or type(action) is not str or action not in ("OPEN", "ADD", "REBALANCE"):
        return {"allowed": False, "reason": "INVALID_INTENT"}
    snapshot = telemetry
    observed = snapshot.get("observed_at_ms") if isinstance(snapshot, Mapping) else None
    if (
        type(observed) is not int or type(now_ms) is not int or type(max_age_ms) is not int
        or observed < 0 or not 0 <= now_ms - observed <= max_age_ms
    ):
        return {"allowed": False, "reason": "STALE_TELEMETRY"}

    def number(key, minimum=None, maximum=None):
        value = snapshot[key]
        if type(value) is not Decimal or not value.is_finite():
            raise ValueError("finite Decimal required")
        if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
            raise ValueError(key)
        return value

    def integer(key, minimum=None, maximum=None):
        value = snapshot[key]
        if type(value) is not int:
            raise ValueError(key)
        if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
            raise ValueError(key)
        return value

    try:
        start = integer("twap_start_ms", 0)
        end = integer("twap_end_ms", 0)
        half_life = integer("alpha_half_life_ms", 1)
        twap_direction = integer("twap_direction", -1, 1)
        fade_direction = integer("fade_direction", -1, 1)
        desired = number("desired_qty")
        opposing = number("opposing_qty", 0)
        completion = snapshot.get("completion_received_ms")
        if twap_direction == 0 or (desired != 0 and twap_direction * desired < 0):
            raise ValueError("TWAP trade must follow declared direction")
        if completion is not None and not start <= integer("completion_received_ms") <= observed:
            raise ValueError("completion receipt must be visible in the snapshot")
        if completion is not None or not start <= now_ms < end:
            return {"allowed": False, "reason": "TWAP_INACTIVE", "fade_veto": False}
        remaining = Decimal(end - now_ms)
        urgency = 1 - Decimal(2) ** (-remaining / half_life)
        cross = min(abs(desired), opposing)
        return {
            "allowed": True, "reason": "PASS", "fade_veto": fade_direction == -twap_direction,
            "urgency": urgency, "cross_qty": cross, "external_qty": desired - cross.copy_sign(desired),
        }
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return {"allowed": False, "reason": "INVALID_TELEMETRY"}

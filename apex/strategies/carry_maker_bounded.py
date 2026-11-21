"""HL_EDGE 149 (Cluster 318): Bounded Passive ALO Execution with Hard Adverse-Drift Abort (`carry_maker_bounded`).

Mathematical Specification
--------------------------
Problem diagnosed in HL_EDGE 145 (`carry_maker24`):
  Passive ALO limit orders saved +5.149 bp on the median real Hyperliquid tape window
  (3.0 bp maker/taker fee edge + spread capture + avoided taker impact), but unbounded
  24x passive chasing over 24 hours created a short-gamma adverse-selection tail that
  pushed mean savings to -0.189 bp (buy mean -2.745 bp).

Bounded Execution Rule (Strictly Causal):
  For a parent order `(coin, side in {+1, -1}, target_qty)` starting at `events[0]` with
  arrival mid `m_0 = 0.5 * (bid_0 + ask_0)`:
    1. Post strict post-only ALO at HL 5-sig-fig touch `p_lim` behind `queue_frac * touch_sz` (50%).
    2. On each strictly causal subsequent tape event `ev` before `t_0 + horizon_s` (4h):
       - Trades strictly through `p_lim` clear queue and fill at `p_lim` (`maker_fee_bp = 1.5`).
       - Trades at `p_lim` on the opposing aggressive side drain `queue_ahead` then fill at `p_lim`.
       - HARD ARRIVAL-ANCHORED ABORT: if `side * (mid / m_0 - 1) * 1e4 >= abort_drift_bp` (15.0 bp),
         immediately cancel resting ALO and sweep `remaining` via IOC taker at current opposing touch
         + `taker_slip_bp` (2.0 bp) + `taker_fee_bp` (4.5 bp). Zero chasing beyond budget!
       - BOUNDED PASSIVE STEP-UP: otherwise, if `side * (mid / p_lim - 1) * 1e4 > reprice_bp` (5.0 bp)
         and `reprices < max_reprices` (2), re-peg passively to the new touch and reset `queue_ahead`.
    3. At `horizon_s` (4h), sweep any unfilled remainder via IOC taker at the last valid opposing touch.
    4. Post-trade analytics (never used causally): 5-minute (`300 s`) volume-weighted maker markout
       and day-clustered bootstrap 95% confidence interval across all windows.
"""
from __future__ import annotations

import bisect
import math
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from apex.strategies.carry_maker24 import (
    MAKER_FEE_BP,
    TAKER_FEE_BP,
    TAKER_SLIP_FALLBACK_BP,
    TapeEvent,
    hl_tick,
    passive_limit_price,
)

ACTION_HOLD = 0
ACTION_POST = 1
ACTION_REPRICE = 2
ACTION_ABORT_TAKER = 3
ACTION_TIMEOUT_TAKER = 4
ACTION_DONE = 5


@dataclass(frozen=True)
class BoundedMakerConfig:
    horizon_s: float = 4 * 3600.0
    queue_frac: float = 0.50
    reprice_bp: float = 5.0
    max_reprices: int = 2
    abort_drift_bp: float = 15.0
    maker_fee_bp: float = MAKER_FEE_BP
    taker_fee_bp: float = TAKER_FEE_BP
    taker_slip_bp: float = TAKER_SLIP_FALLBACK_BP
    markout_s: float = 300.0


@dataclass(frozen=True)
class BoundedExecReport:
    coin: str
    side: int
    target_qty: float
    filled_maker: float
    filled_taker: float
    arrival_mid: float
    avg_exec_px: float
    maker_ratio: float
    reprices: int
    aborted: bool
    timed_out: bool
    passive_is_bp: float
    immediate_taker_is_bp: float
    savings_bp: float
    adverse_markout_bp: float
    exec_time_s: float


def _ioc_sweep_px(side: int, bid: float, ask: float, taker_slip_bp: float) -> float:
    return ask * (1.0 + taker_slip_bp * 1e-4) if side > 0 else bid * (1.0 - taker_slip_bp * 1e-4)


def simulate_bounded_maker(
    coin: str,
    side: int,
    target_qty: float,
    events: Sequence[TapeEvent],
    cfg: BoundedMakerConfig = BoundedMakerConfig(),
) -> BoundedExecReport:
    """Strictly causal event-driven simulation of one bounded ALO parent order over real tape events."""
    if side not in (1, -1):
        raise ValueError("side must be +1 or -1")
    if not math.isfinite(target_qty) or target_qty <= 0 or not events:
        raise ValueError("target_qty must be positive and events non-empty")

    first = events[0]
    if not (math.isfinite(first.bid) and math.isfinite(first.ask) and first.bid > 0 and first.ask > first.bid):
        raise ValueError("invalid arrival BBO")
    arrival_mid = 0.5 * (first.bid + first.ask)

    # Benchmark: immediate IOC taker sweep at arrival opposing touch + taker slip + taker fee
    imm_px = _ioc_sweep_px(side, first.bid, first.ask, cfg.taker_slip_bp)
    imm_is_bp = side * (imm_px / arrival_mid - 1.0) * 1e4 + cfg.taker_fee_bp

    deadline_ms = first.ts_ms + int(round(cfg.horizon_s * 1000.0))
    remaining = float(target_qty)
    filled_maker = 0.0
    filled_taker = 0.0
    notional_cost = 0.0
    maker_fills: List[Tuple[int, float, float]] = []

    p_lim = passive_limit_price(side, first.bid, first.ask)
    queue_ahead = cfg.queue_frac * max(0.0, float(first.bid_sz if side > 0 else first.ask_sz))
    reprices = 0
    aborted = False
    timed_out = False
    last_ev = first
    done_ts_ms = first.ts_ms

    for ev in events:
        if ev.ts_ms < last_ev.ts_ms:
            raise ValueError("events must be in non-decreasing timestamp order")
        if remaining <= 1e-12:
            break
        if ev.ts_ms >= deadline_ms:
            timed_out = True
            done_ts_ms = last_ev.ts_ms
            break
        last_ev = ev

        # 1. Strictly causal fill matching on trade print at ev.ts_ms
        if ev.trade_px is not None and ev.trade_sz > 0 and math.isfinite(ev.trade_px):
            through = (ev.trade_px < p_lim - 1e-12) if side > 0 else (ev.trade_px > p_lim + 1e-12)
            at_touch = abs(ev.trade_px - p_lim) <= 1e-12 and (
                (side > 0 and ev.trade_side <= 0) or (side < 0 and ev.trade_side >= 0)
            )
            take = 0.0
            if through:
                queue_ahead = 0.0
                take = min(remaining, float(ev.trade_sz))
            elif at_touch:
                if ev.trade_sz <= queue_ahead:
                    queue_ahead -= float(ev.trade_sz)
                else:
                    avail = float(ev.trade_sz) - queue_ahead
                    queue_ahead = 0.0
                    take = min(remaining, avail)
            if take > 0.0:
                remaining -= take
                filled_maker += take
                eff_px = p_lim * (1.0 + side * cfg.maker_fee_bp * 1e-4)
                notional_cost += take * eff_px
                maker_fills.append((ev.ts_ms, p_lim, take))
                done_ts_ms = ev.ts_ms

        if remaining <= 1e-12:
            break

        # 2. Strictly causal arrival-anchored abort cap & bounded reprice check
        if math.isfinite(ev.bid) and math.isfinite(ev.ask) and ev.bid > 0 and ev.ask > ev.bid:
            mid = 0.5 * (ev.bid + ev.ask)
            arrival_drift_bp = side * (mid / arrival_mid - 1.0) * 1e4
            if arrival_drift_bp >= cfg.abort_drift_bp:
                sweep_px = _ioc_sweep_px(side, ev.bid, ev.ask, cfg.taker_slip_bp)
                eff_px = sweep_px * (1.0 + side * cfg.taker_fee_bp * 1e-4)
                filled_taker += remaining
                notional_cost += remaining * eff_px
                remaining = 0.0
                aborted = True
                done_ts_ms = ev.ts_ms
                break

            lim_drift_bp = side * (mid / p_lim - 1.0) * 1e4
            if lim_drift_bp > cfg.reprice_bp and reprices < cfg.max_reprices:
                new_lim = passive_limit_price(side, ev.bid, ev.ask)
                if new_lim != p_lim:
                    p_lim = new_lim
                    queue_ahead = cfg.queue_frac * max(0.0, float(ev.bid_sz if side > 0 else ev.ask_sz))
                    reprices += 1

    # 3. Horizon / end-of-stream fallback: sweep any unfilled remainder via IOC taker
    if remaining > 1e-12:
        sweep_px = _ioc_sweep_px(side, last_ev.bid, last_ev.ask, cfg.taker_slip_bp)
        eff_px = sweep_px * (1.0 + side * cfg.taker_fee_bp * 1e-4)
        filled_taker += remaining
        notional_cost += remaining * eff_px
        remaining = 0.0
        timed_out = True
        done_ts_ms = last_ev.ts_ms

    total = filled_maker + filled_taker
    avg_px = notional_cost / total
    passive_is_bp = side * (avg_px / arrival_mid - 1.0) * 1e4

    # 4. Post-trade analytics ONLY: 5-minute post-fill adverse selection markout on maker fills
    adverse_markout_bp = float("nan")
    if maker_fills and cfg.markout_s > 0:
        valid_ts: List[int] = []
        valid_mid: List[float] = []
        for ev in events:
            if math.isfinite(ev.bid) and math.isfinite(ev.ask) and ev.bid > 0 and ev.ask > ev.bid:
                valid_ts.append(ev.ts_ms)
                valid_mid.append(0.5 * (ev.bid + ev.ask))
        if valid_ts:
            markout_ms = int(round(cfg.markout_s * 1000.0))
            w_sum = 0.0
            m_sum = 0.0
            for f_ts, f_px, f_qty in maker_fills:
                idx = bisect.bisect_left(valid_ts, f_ts + markout_ms)
                if idx < len(valid_ts):
                    fut_mid = valid_mid[idx]
                    m_sum += f_qty * (side * (fut_mid / f_px - 1.0) * 1e4)
                    w_sum += f_qty
            if w_sum > 0:
                adverse_markout_bp = round(m_sum / w_sum, 3)

    return BoundedExecReport(
        coin=coin,
        side=side,
        target_qty=float(target_qty),
        filled_maker=round(filled_maker, 8),
        filled_taker=round(filled_taker, 8),
        arrival_mid=arrival_mid,
        avg_exec_px=avg_px,
        maker_ratio=filled_maker / total if total > 0 else 0.0,
        reprices=reprices,
        aborted=aborted,
        timed_out=timed_out,
        passive_is_bp=round(passive_is_bp, 3),
        immediate_taker_is_bp=round(imm_is_bp, 3),
        savings_bp=round(imm_is_bp - passive_is_bp, 3),
        adverse_markout_bp=adverse_markout_bp,
        exec_time_s=round(max(0.0, (done_ts_ms - first.ts_ms) / 1000.0), 2),
    )


def plan_bounded_maker_signals(
    df_bbo: pd.DataFrame,
    side: int,
    cfg: BoundedMakerConfig = BoundedMakerConfig(),
) -> pd.DataFrame:
    """Pure causal step-by-step bounded ALO state machine over a BBO DataFrame (for lookahead invariance tests)."""
    cols = ["limit_px", "action_code", "reprices", "aborted"]
    if df_bbo.empty:
        return pd.DataFrame(columns=cols, index=df_bbo.index, dtype=float)
    if side not in (1, -1):
        raise ValueError("side must be +1 or -1")

    has_ts = "ts_ms" in df_bbo.columns
    arrival_mid: Optional[float] = None
    start_ms: Optional[float] = None
    deadline_ms: Optional[float] = None
    cur_lim: Optional[float] = None
    reprices = 0
    aborted = 0
    done = False

    rows = []
    for idx_pos, (_, row) in enumerate(df_bbo.iterrows()):
        bid, ask = float(row["bid"]), float(row["ask"])
        ts_val = float(row["ts_ms"]) if has_ts else float(idx_pos) * 1000.0

        if done:
            rows.append({"limit_px": cur_lim if cur_lim is not None else float("nan"), "action_code": float(ACTION_DONE), "reprices": float(reprices), "aborted": float(aborted)})
            continue

        if not (math.isfinite(bid) and math.isfinite(ask) and bid > 0 and ask > bid):
            rows.append({"limit_px": cur_lim if cur_lim is not None else float("nan"), "action_code": float(ACTION_HOLD), "reprices": float(reprices), "aborted": float(aborted)})
            continue

        mid = 0.5 * (bid + ask)
        if cur_lim is None:
            arrival_mid = mid
            start_ms = ts_val
            deadline_ms = start_ms + cfg.horizon_s * 1000.0
            cur_lim = passive_limit_price(side, bid, ask)
            rows.append({"limit_px": cur_lim, "action_code": float(ACTION_POST), "reprices": 0.0, "aborted": 0.0})
            continue

        if deadline_ms is not None and ts_val >= deadline_ms:
            done = True
            rows.append({"limit_px": cur_lim, "action_code": float(ACTION_TIMEOUT_TAKER), "reprices": float(reprices), "aborted": 0.0})
            continue

        assert arrival_mid is not None
        arrival_drift_bp = side * (mid / arrival_mid - 1.0) * 1e4
        if arrival_drift_bp >= cfg.abort_drift_bp:
            aborted = 1
            done = True
            rows.append({"limit_px": cur_lim, "action_code": float(ACTION_ABORT_TAKER), "reprices": float(reprices), "aborted": 1.0})
            continue

        action = ACTION_HOLD
        lim_drift_bp = side * (mid / cur_lim - 1.0) * 1e4
        if lim_drift_bp > cfg.reprice_bp and reprices < cfg.max_reprices:
            new_lim = passive_limit_price(side, bid, ask)
            if new_lim != cur_lim:
                cur_lim = new_lim
                reprices += 1
                action = ACTION_REPRICE
        rows.append({"limit_px": cur_lim, "action_code": float(action), "reprices": float(reprices), "aborted": 0.0})

    return pd.DataFrame(rows, index=df_bbo.index, columns=cols)


def tail_cvar_5pct(values: Sequence[float]) -> float:
    """Mean of the worst 5% (lowest tail) observations."""
    arr = np.asarray([float(x) for x in values if x is not None and math.isfinite(float(x))], dtype=float)
    if len(arr) == 0:
        return float("nan")
    arr_s = np.sort(arr)
    k = max(1, int(math.floor(0.05 * len(arr_s))))
    return round(float(np.mean(arr_s[:k])), 3)


def day_clustered_bootstrap_ci(
    df_reports: pd.DataFrame,
    *,
    value_col: str = "savings_bp",
    day_col: str = "day",
    n_boot: int = 2000,
    seed: int = 20261121,
) -> Dict[str, float]:
    """Deterministic day-clustered bootstrap 95% CI respecting intraday cross-coin correlation."""
    if df_reports.empty:
        return {"boot_mean": 0.0, "ci_low_95": 0.0, "ci_high_95": 0.0, "prob_positive": 0.0}
    days = sorted(df_reports[day_col].unique().tolist())
    day_arrays = [df_reports.loc[df_reports[day_col] == d, value_col].to_numpy(dtype=float) for d in days]
    n_days = len(day_arrays)
    rng = np.random.default_rng(seed)
    means = np.empty(n_boot, dtype=float)
    for b in range(n_boot):
        draw_idx = rng.integers(0, n_days, size=n_days)
        tot_sum = 0.0
        tot_cnt = 0
        for j in draw_idx:
            a = day_arrays[int(j)]
            tot_sum += float(np.sum(a))
            tot_cnt += len(a)
        means[b] = tot_sum / tot_cnt if tot_cnt > 0 else 0.0
    return {
        "boot_mean": round(float(np.mean(means)), 3),
        "ci_low_95": round(float(np.quantile(means, 0.025)), 3),
        "ci_high_95": round(float(np.quantile(means, 0.975)), 3),
        "prob_positive": round(float(np.mean(means > 0.0)), 4),
    }


def dedupe_trades_frame(df_trades: pd.DataFrame) -> pd.DataFrame:
    """Drop WebSocket reconnect replay duplicates by `tid` when present (docs/GROUND_TRUTH.md §3)."""
    if df_trades.empty:
        return df_trades
    if "tid" in df_trades.columns:
        return df_trades.drop_duplicates(subset=["coin", "tid"], keep="first")
    return df_trades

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
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

PAPER_SHADOW_ONLY: bool = True
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
WAVE33_INFRA_UPGRADED: bool = True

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


# ---------------------------------------------------------------------------
# Wave 33-D: Native Institutional Infrastructure Overlay
#   Binance Funding Rank + 4x ATR Stop + BTC-MA200/R2 Throttle +
#   HL Cancel-Priority ALO Maker Gate + O4 Manipulation Veto
# ---------------------------------------------------------------------------

_W33_CTX = Context(prec=50, rounding=ROUND_HALF_EVEN)
_W33_D0 = Decimal("0")
_W33_D1 = Decimal("1")
_W33_D2 = Decimal("2")
_W33_Q4 = Decimal("0.0001")
_W33_Q6 = Decimal("0.000001")
_W33_Q8 = Decimal("0.00000001")

_W33_ATR_STOP_MULT_4X = Decimal("4")
_W33_MIN_STOP_PCT = Decimal("0.03")
_W33_MAX_STOP_PCT = Decimal("0.35")
_W33_FALLBACK_STOP_PCT = Decimal("0.20")
_W33_BOX_ELEVATED_BP = Decimal("60")
_W33_BOX_STRESS_BP = Decimal("100")
_W33_BOX_CRISIS_BP = Decimal("130")
_W33_MAX_CANCEL_PRIORITY_RTT_MS = Decimal("40")
_W33_O4_VETO_SCORE = Decimal("0.70")
_W33_RISK_REDUCTION_INTENTS = frozenset({
    "REDUCE_ONLY",
    "HALT",
    "FLATTEN",
    "EMERGENCY_CLOSE",
    "STOP_EXIT",
    "CLOSE",
    "DELEVER",
    "RISK_REDUCTION",
})


def _w33_dec(
    value: Any,
    name: str,
    *,
    allow_negative: bool = False,
    allow_zero: bool = True,
) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite numeric value, got {value!r}")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, (int, np.integer)):
        dec = Decimal(int(value))
    elif isinstance(value, str):
        s = value.strip()
        if not s:
            raise ValueError(f"{name} cannot be empty")
        try:
            dec = Decimal(s)
        except InvalidOperation as exc:
            raise ValueError(f"{name} is not a valid Decimal: {value!r}") from exc
    elif isinstance(value, (float, np.floating)):
        fv = float(value)
        if not math.isfinite(fv):
            raise ValueError(f"{name} must be finite, got {value!r}")
        dec = Decimal(repr(fv))
    else:
        raise ValueError(f"{name} has unsupported numeric type {type(value).__name__}")
    if not dec.is_finite():
        raise ValueError(f"{name} must be finite, got {value!r}")
    if not allow_negative and dec < _W33_D0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    if not allow_zero and dec == _W33_D0:
        raise ValueError(f"{name} must be non-zero, got {value!r}")
    return _W33_D0 if dec == _W33_D0 else dec


def _w33_dec_str(val: Decimal, q: Decimal = _W33_Q6) -> str:
    with localcontext(_W33_CTX):
        qv = val.quantize(q, rounding=ROUND_HALF_EVEN)
    if qv == _W33_D0:
        return "0"
    s = format(qv, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def _w33_check_clock(
    telemetry_ts_ms: Optional[int],
    now_ms: Optional[int],
    max_age_ms: int,
) -> Tuple[bool, Optional[int], str]:
    if isinstance(max_age_ms, bool) or not isinstance(max_age_ms, int) or max_age_ms < 0:
        raise ValueError(f"max_age_ms must be non-negative int, got {max_age_ms!r}")
    if telemetry_ts_ms is None and now_ms is None:
        return True, None, "CLOCK_NOT_SUPPLIED"
    if telemetry_ts_ms is None or now_ms is None:
        return False, None, "INCOMPLETE_TELEMETRY_CLOCK"
    if isinstance(telemetry_ts_ms, bool) or not isinstance(telemetry_ts_ms, int) or telemetry_ts_ms < 0:
        raise ValueError(f"telemetry_ts_ms must be non-negative int, got {telemetry_ts_ms!r}")
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise ValueError(f"now_ms must be non-negative int, got {now_ms!r}")
    age_ms = now_ms - telemetry_ts_ms
    if age_ms < 0:
        return False, age_ms, "FUTURE_TELEMETRY_FAIL_CLOSED"
    if age_ms > max_age_ms:
        return False, age_ms, "STALE_TELEMETRY_FAIL_CLOSED"
    return True, age_ms, "FRESH"


def _w33_compute_binance_rank(coin: str, funding_rates: Mapping[str, Any]) -> Optional[Decimal]:
    cleaned: List[Tuple[str, Decimal]] = []
    for k, v in funding_rates.items():
        sym = str(k or "").strip().upper()
        if not sym:
            continue
        cleaned.append((sym, _w33_dec(v, f"binance_funding_rates[{sym}]", allow_negative=True)))
    if len(cleaned) < 2:
        return None
    sym_target = coin.strip().upper()
    rates_by_sym = dict(cleaned)
    if sym_target not in rates_by_sym:
        return None
    target_rate = rates_by_sym[sym_target]
    n = len(cleaned)
    less = sum(1 for _, r in cleaned if r < target_rate)
    equal = sum(1 for _, r in cleaned if r == target_rate)
    # Positive funding => short receives carry (rank < 0); negative funding => long receives carry (rank > 0)
    with localcontext(_W33_CTX):
        midrank = (Decimal(less) + Decimal("0.5") * Decimal(equal - 1)) / Decimal(n - 1)
        return (_W33_D1 - _W33_D2 * midrank).quantize(_W33_Q6, rounding=ROUND_HALF_EVEN)


def apply_wave33_infra_overlay(
    *,
    coin: str,
    side: int,
    target_qty: Any,
    bid: Any,
    ask: Any,
    btc_close: Any,
    btc_ma200: Any,
    atr20: Optional[Any] = None,
    box_spread_over_tbill_bp: Optional[Any] = Decimal("30"),
    binance_funding_rates: Optional[Mapping[str, Any]] = None,
    binance_rank_score: Optional[Any] = None,
    expected_carry_bp: Any = Decimal("10.0"),
    hl_maker_fee_bp: Any = Decimal("1.5"),
    hl_taker_fee_bp: Any = Decimal("4.5"),
    raw_toxic_adverse_bp: Any = Decimal("3.0"),
    cancel_priority_shield_frac: Any = Decimal("0.75"),
    tokyo_rtt_ms: Any = Decimal("10.0"),
    post_only_alo: bool = True,
    o4_manipulation_veto: bool = False,
    o4_manipulation_score: Any = Decimal("0"),
    telemetry_ts_ms: Optional[int] = None,
    now_ms: Optional[int] = None,
    max_age_ms: int = 3_600_000,
    reduce_only: bool = False,
    order_intent: str = "ENTRY",
    live: bool = False,
) -> Dict[str, Any]:
    """Wave 33-D native infrastructure overlay for `carry_maker_bounded`.

    Combines Binance cross-venue funding rank alignment, 4x ATR(20) stop width,
    BTC-MA200 + R2 box-stress regime throttling, Hyperliquid Cancel-Priority ALO
    maker cost gating, O4 manipulation veto, and unconditional risk-reduction immunity.
    """
    if live is not False:
        raise PermissionError("PAPER_SHADOW_ONLY: carry_maker_bounded refuses live=True")
    if not isinstance(reduce_only, bool) or not isinstance(post_only_alo, bool) or not isinstance(o4_manipulation_veto, bool):
        raise ValueError("reduce_only, post_only_alo, and o4_manipulation_veto must be bool")
    sym = str(coin or "").strip().upper()
    if not sym:
        raise ValueError("coin must be a non-empty string")
    if isinstance(side, bool) or side not in (1, -1):
        raise ValueError(f"side must be +1 or -1, got {side!r}")

    qty_d = _w33_dec(target_qty, "target_qty", allow_negative=False, allow_zero=False)
    bid_d = _w33_dec(bid, "bid", allow_negative=False, allow_zero=False)
    ask_d = _w33_dec(ask, "ask", allow_negative=False, allow_zero=False)
    if bid_d >= ask_d:
        raise ValueError(f"Crossed quote rejected: bid={bid_d} >= ask={ask_d}")
    btc_c = _w33_dec(btc_close, "btc_close", allow_negative=False, allow_zero=False)
    btc_m = _w33_dec(btc_ma200, "btc_ma200", allow_negative=False, allow_zero=False)
    atr_d = None if atr20 is None else _w33_dec(atr20, "atr20", allow_negative=False, allow_zero=False)
    box_bp = None if box_spread_over_tbill_bp is None else _w33_dec(box_spread_over_tbill_bp, "box_spread_over_tbill_bp", allow_negative=True)
    exp_carry = _w33_dec(expected_carry_bp, "expected_carry_bp", allow_negative=True)
    maker_bp = _w33_dec(hl_maker_fee_bp, "hl_maker_fee_bp", allow_negative=False)
    taker_bp = _w33_dec(hl_taker_fee_bp, "hl_taker_fee_bp", allow_negative=False)
    toxic_bp = _w33_dec(raw_toxic_adverse_bp, "raw_toxic_adverse_bp", allow_negative=False)
    shield = _w33_dec(cancel_priority_shield_frac, "cancel_priority_shield_frac", allow_negative=False)
    if shield > Decimal("0.90"):
        raise ValueError(f"cancel_priority_shield_frac must be <= 0.90, got {shield!r}")
    rtt = _w33_dec(tokyo_rtt_ms, "tokyo_rtt_ms", allow_negative=False, allow_zero=False)
    o4_score = _w33_dec(o4_manipulation_score, "o4_manipulation_score", allow_negative=False)
    if o4_score > _W33_D1:
        raise ValueError(f"o4_manipulation_score must be in [0, 1], got {o4_score!r}")

    rank_d: Optional[Decimal] = None
    if binance_rank_score is not None:
        rank_d = _w33_dec(binance_rank_score, "binance_rank_score", allow_negative=True)
        if rank_d < Decimal("-1") or rank_d > _W33_D1:
            raise ValueError(f"binance_rank_score must lie in [-1, 1], got {rank_d!r}")
    elif binance_funding_rates is not None:
        rank_d = _w33_compute_binance_rank(sym, binance_funding_rates)

    is_fresh, age_ms, clock_status = _w33_check_clock(telemetry_ts_ms, now_ms, max_age_ms)
    intent = str(order_intent or "ENTRY").strip().upper()
    risk_red = bool(reduce_only or intent in _W33_RISK_REDUCTION_INTENTS)

    with localcontext(_W33_CTX):
        mid_d = (bid_d + ask_d) / _W33_D2
        if atr_d is None:
            stop_width = _W33_FALLBACK_STOP_PCT
            stop_source = "WARMUP_FALLBACK_20PCT"
        else:
            raw_sw = (_W33_ATR_STOP_MULT_4X * atr_d) / mid_d
            stop_width = max(_W33_MIN_STOP_PCT, min(_W33_MAX_STOP_PCT, raw_sw))
            stop_source = "ATR20_4X"
        stop_px = mid_d * (_W33_D1 - stop_width) if side > 0 else mid_d * (_W33_D1 + stop_width)

        btc_below = btc_c < btc_m
        box_stress_hit = box_bp is not None and box_bp >= _W33_BOX_STRESS_BP
        box_crisis_hit = box_bp is not None and box_bp >= _W33_BOX_CRISIS_BP
        if box_bp is None:
            regime = "MISSING_BOX_STRESS_FAIL_CLOSED"
            regime_mult = Decimal("0.50") if not btc_below else _W33_D0
        elif box_crisis_hit or (btc_below and box_stress_hit):
            regime = "CRISIS"
            regime_mult = Decimal("0.25")
        elif btc_below or box_stress_hit:
            regime = "STRESS"
            regime_mult = Decimal("0.50")
        elif box_bp >= _W33_BOX_ELEVATED_BP:
            regime = "ELEVATED"
            regime_mult = Decimal("0.75")
        else:
            regime = "NORMAL"
            regime_mult = _W33_D1

        cancel_priority_active = bool(post_only_alo and rtt <= _W33_MAX_CANCEL_PRIORITY_RTT_MS)
        eff_shield = shield if cancel_priority_active else _W33_D0
        residual_adverse = toxic_bp * (_W33_D1 - eff_shield)
        maker_rt_bp = _W33_D2 * maker_bp
        taker_rt_bp = _W33_D2 * taker_bp
        net_alo_carry_bp = exp_carry - maker_rt_bp - residual_adverse

    rank_aligned = True if rank_d is None else ((side > 0 and rank_d > _W33_D0) or (side < 0 and rank_d < _W33_D0))
    o4_triggered = bool(o4_manipulation_veto or o4_score >= _W33_O4_VETO_SCORE)

    raw_vetoes: List[str] = []
    if not is_fresh:
        raw_vetoes.append(clock_status)
    if o4_triggered:
        raw_vetoes.append("O4_MANIPULATION_SELF_DEFENCE")
    if regime_mult <= _W33_D0:
        raw_vetoes.append(f"REGIME_BLOCKED:{regime}")
    if not rank_aligned:
        raw_vetoes.append("BINANCE_FUNDING_RANK_DISAGREES")
    if not post_only_alo:
        raw_vetoes.append("HL_ALO_POST_ONLY_REQUIRED")
    if rtt > _W33_MAX_CANCEL_PRIORITY_RTT_MS:
        raw_vetoes.append("CANCEL_PRIORITY_RTT_EXCEEDED")
    if net_alo_carry_bp <= _W33_D0:
        raw_vetoes.append("NET_ALO_CARRY_NON_POSITIVE")

    if risk_red:
        allowed = True
        eff_mult = _W33_D1
        tif = "Ioc"
        eff_post_only = False
        veto_reasons: List[str] = []
        bypassed_vetoes = list(raw_vetoes)
        action = f"ALLOW_{intent}"
    else:
        allowed = len(raw_vetoes) == 0
        eff_mult = regime_mult if allowed else _W33_D0
        tif = "Alo"
        eff_post_only = True
        veto_reasons = list(raw_vetoes)
        bypassed_vetoes = []
        action = "POST_ALO_BOUNDED_MAKER_ENTRY" if allowed else "BLOCKED_ENTRY"

    with localcontext(_W33_CTX):
        eff_qty = qty_d * eff_mult

    return {
        "strategy": "carry_maker_bounded",
        "wave33_infra_upgraded": WAVE33_INFRA_UPGRADED,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "coin": sym,
        "side": int(side),
        "order_intent": intent,
        "reduce_only": risk_red,
        "risk_reduction_bypass": risk_red,
        "allowed": allowed,
        "action": action,
        "tif": tif,
        "post_only": eff_post_only,
        "requested_qty": _w33_dec_str(qty_d, _W33_Q8),
        "effective_qty": _w33_dec_str(eff_qty, _W33_Q8),
        "effective_size_mult": _w33_dec_str(eff_mult, _W33_Q4),
        "arrival_mid": _w33_dec_str(mid_d, _W33_Q6),
        "stop_source": stop_source,
        "stop_width_pct": _w33_dec_str(stop_width, _W33_Q6),
        "stop_px": _w33_dec_str(stop_px, _W33_Q6),
        "btc_below_ma200": bool(btc_below),
        "regime": regime,
        "binance_rank_score": None if rank_d is None else _w33_dec_str(rank_d, _W33_Q6),
        "binance_rank_aligned": bool(rank_aligned),
        "cancel_priority_active": cancel_priority_active,
        "tokyo_rtt_ms": _w33_dec_str(rtt, _W33_Q4),
        "maker_rt_fee_bp": _w33_dec_str(maker_rt_bp, _W33_Q4),
        "taker_rt_fee_bp": _w33_dec_str(taker_rt_bp, _W33_Q4),
        "residual_adverse_bp": _w33_dec_str(residual_adverse, _W33_Q4),
        "net_alo_carry_bp": _w33_dec_str(net_alo_carry_bp, _W33_Q4),
        "o4_veto_active": o4_triggered,
        "telemetry_fresh": is_fresh,
        "telemetry_age_ms": age_ms,
        "clock_status": clock_status,
        "veto_reasons": veto_reasons,
        "bypassed_vetoes": bypassed_vetoes,
    }

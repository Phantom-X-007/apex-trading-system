"""Strategy 1: Funding Information Ratio (FIR) Beta-Neutral Carry (`funding_persistence`).

Mathematical Specification
--------------------------
Clock & Causality:
  - Daily bars labelled by UTC bar open `t` (00:00 UTC); bar closes at `t + 1d`.
  - Decisions made at bar `t`'s close (00:00 UTC of `t + 1d`) using ONLY funding and closes
    through bar `t` (`F.loc[:t]`, `P.loc[:t]`, `V.loc[:t]`). Positions earn bar `t + 1`'s
    return and funding (`w.shift(1)`).
  - Live parity: same-day funding read from Hyperliquid `predictedFundings` (`BinPerp`),
    eliminating the 1-day Binance archive lag that broke `cap_study` (HL_EDGE 119).

Signal (Funding Persistence / FIR):
  For coin `i` at close `t`:
    mu_{i,t}   = mean(F_{i, t-W+1..t})                 [W = 7 days, min_periods = 5]
    sd_{i,t}   = std(F_{i, t-W+1..t}) + eps_f          [eps_f = 5e-5 / day]
    cons_{i,t} = |mean(sign(F_{i, t-W+1..t}))|         in [0, 1] (penalises 1-day squeeze spikes)
    FIR_{i,t}  = (mu_{i,t} / sd_{i,t}) * cons_{i,t}

Universe & Portfolio Construction:
  - Eligible coins at close `t`: top `top_n` (50) by trailing 30-day mean USD volume,
    with 30-day mean volume >= `vol_floor_usd` ($500,000), finite close, and >= 10 days of returns.
  - Cross-sectional selection:
      * Short top third of FIR (highest persistent positive funding -> collect funding + crowding fade).
      * Long bottom third of FIR (lowest/negative funding).
      * Wait: raw direction is `-sign` of FIR! (Positive funding => short collects funding.)
  - Sizing: inverse 30-day realized log-return volatility `1 / dvol_{i,t}`, scaled to
    `target_risk` (default 1.0x gross before leverage), clipped to `max_coin` (default 0.05
    matching mainnet pilot's 5% per-coin cap!).
  - Causal BTC-Beta Neutralization:
      * Estimate rolling 30-day beta `beta_{i,t} = Cov(r_i, r_BTC) / Var(r_BTC)` using ONLY returns <= `t`.
      * Residual portfolio beta `B_t = sum_i w_{i,t} * beta_{i,t}` is neutralized by adjusting
        the BTC leg `-B_t` (bounded by `max_btc_hedge`) and then enforcing net dollar & alt caps
        via `apex.risk_guardrails.enforce_carry_net_caps`.
  - 7-Tranche Weekday Glide:
      * Daily 1/7th tranche smoothing `w_glide = mean_{d=0..6} ffill(w on weekday d)` eliminates
        single-weekday timing luck (HL_EDGE 132 lesson) and cuts turnover.

Cost & Friction Model:
  - Perp taker fee: 4.5 bp per side (`PERP_TAKER_BP`).
  - Slippage: 2.0 bp on top-10 trailing volume coins, 6.0 bp on all others (`SLIP_LARGE_BP`, `SLIP_SMALL_BP`).
  - Funding: hourly-summed daily funding `F`; a long pays positive `F` (`-w_{t-1} * F_t`).
  - Delisting exit: causal exit on first missing price bar with `DELIST_PENALTY_BP = 100 bp`.
  - Stress hooks: `cost_mult=2.0` (double cost) and `signal_lag=1` (1-day-late degradation check).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

PAPER_SHADOW_ONLY: bool = True
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
WAVE33_INFRA_UPGRADED: bool = True

from apex.risk_guardrails import enforce_carry_net_caps

PERP_TAKER_BP = 4.5
SLIP_LARGE_BP = 2.0
SLIP_SMALL_BP = 6.0
DELIST_PENALTY_BP = 100.0


@dataclass(frozen=True)
class FIRConfig:
    lookback_d: int = 7
    min_periods: int = 5
    vol_window_d: int = 30
    vol_min_periods: int = 10
    top_n: int = 50
    vol_floor_usd: float = 5e5
    eps_funding: float = 5e-5
    gross_target: float = 1.0
    max_coin: float = 0.05          # exact mainnet pilot per-coin cap parity
    max_net_dollar: float = 0.25
    max_net_alts: float = 0.25
    beta_neutral: bool = True
    btc_col: str = "BTC"
    max_btc_hedge: float = 0.25
    tranches: int = 7               # 7-weekday rolling tranche glide (eliminates Monday-only luck)
    cost_mult: float = 1.0          # 2.0 for double-cost stress
    signal_lag: int = 0             # 1 for 1-day-late robustness stress


def eligible_universe(V: pd.DataFrame, top_n: int = 50, floor_usd: float = 5e5) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Strictly causal trailing 30-day volume eligibility and top-10 liquidity tier mask."""
    v30 = V.rolling(30, min_periods=5).mean()
    ranks = v30.rank(axis=1, ascending=False, method="first")
    elig = (v30 >= floor_usd) & (ranks <= top_n)
    large = (v30 >= floor_usd) & (ranks <= 10)
    return elig.fillna(False), large.fillna(False)


def fir_scores(F: pd.DataFrame, cfg: FIRConfig = FIRConfig()) -> pd.DataFrame:
    """Compute strictly causal Funding Information Ratio (FIR) score per coin and day."""
    mu = F.rolling(cfg.lookback_d, min_periods=cfg.min_periods).mean()
    sd = F.rolling(cfg.lookback_d, min_periods=cfg.min_periods).std().fillna(0.0) + cfg.eps_funding
    signs = np.sign(F)
    cons = signs.rolling(cfg.lookback_d, min_periods=cfg.min_periods).mean().abs().fillna(0.0)
    return (mu / sd) * cons


def rolling_btc_beta(log_ret: pd.DataFrame, btc_col: str = "BTC", window: int = 30, min_periods: int = 10) -> pd.DataFrame:
    """Strictly causal rolling beta of every coin against BTC using only returns up to bar t."""
    if btc_col not in log_ret.columns:
        return pd.DataFrame(1.0, index=log_ret.index, columns=log_ret.columns)
    btc = log_ret[btc_col]
    var_btc = btc.rolling(window, min_periods=min_periods).var().replace(0.0, np.nan)
    betas = {}
    for col in log_ret.columns:
        if col == btc_col:
            betas[col] = pd.Series(1.0, index=log_ret.index)
        else:
            cov = log_ret[col].rolling(window, min_periods=min_periods).cov(btc)
            betas[col] = (cov / var_btc).clip(-3.0, 3.0).fillna(1.0)
    return pd.DataFrame(betas, index=log_ret.index)


def build_weights(P: pd.DataFrame, V: pd.DataFrame, F: pd.DataFrame, cfg: FIRConfig = FIRConfig()) -> pd.DataFrame:
    """Pure signal-to-weight function shared identically between research backtest and live targets."""
    if P.empty:
        return pd.DataFrame(index=P.index, columns=P.columns, dtype=float)
    elig, _ = eligible_universe(V.reindex_like(P), top_n=cfg.top_n, floor_usd=cfg.vol_floor_usd)
    log_ret = np.log(P.where(P > 0)).diff()
    dvol = log_ret.rolling(cfg.vol_window_d, min_periods=cfg.vol_min_periods).std()
    scores = fir_scores(F.reindex_like(P), cfg)
    if cfg.signal_lag > 0:
        scores = scores.shift(cfg.signal_lag)
    betas = rolling_btc_beta(log_ret, cfg.btc_col, cfg.vol_window_d, cfg.vol_min_periods) if cfg.beta_neutral else None

    raw_rows = []
    for dt_idx in P.index:
        s_row = scores.loc[dt_idx].where(elig.loc[dt_idx] & P.loc[dt_idx].notna() & (P.loc[dt_idx] > 0) & (dvol.loc[dt_idx] > 0))
        valid = s_row.dropna()
        w_day: Dict[str, float] = {}
        n = len(valid)
        k = n // 3
        if k >= 1:
            ordered = valid.sort_values(kind="mergesort")
            longs = ordered.iloc[:k].index.tolist()          # lowest / most negative FIR -> go long
            shorts = ordered.iloc[-k:].index.tolist()        # highest persistent positive FIR -> go short
            v_row = dvol.loc[dt_idx]
            inv_l = {c: 1.0 / float(v_row[c]) for c in longs if float(v_row[c]) > 0}
            inv_s = {c: 1.0 / float(v_row[c]) for c in shorts if float(v_row[c]) > 0}
            sum_l = sum(inv_l.values())
            sum_s = sum(inv_s.values())
            half_gross = 0.5 * cfg.gross_target
            if sum_l > 0 and sum_s > 0:
                for c, iv in inv_l.items():
                    w_day[c] = min(cfg.max_coin, half_gross * iv / sum_l)
                for c, iv in inv_s.items():
                    w_day[c] = -min(cfg.max_coin, half_gross * iv / sum_s)
                if cfg.beta_neutral and betas is not None and cfg.btc_col in P.columns and pd.notna(P.loc[dt_idx, cfg.btc_col]):
                    b_row = betas.loc[dt_idx]
                    port_beta = sum(w * float(b_row.get(c, 1.0)) for c, w in w_day.items())
                    hedge_adj = max(-cfg.max_btc_hedge, min(cfg.max_btc_hedge, -port_beta))
                    w_day[cfg.btc_col] = max(-cfg.max_btc_hedge, min(cfg.max_btc_hedge, w_day.get(cfg.btc_col, 0.0) + hedge_adj))
                w_day, _ = enforce_carry_net_caps(
                    w_day, max_net_dollar=cfg.max_net_dollar, max_net_alts=cfg.max_net_alts
                )
        raw_rows.append(w_day)

    w_raw = pd.DataFrame(raw_rows, index=P.index, columns=P.columns).fillna(0.0)
    if cfg.tranches > 1:
        # 7-weekday tranche glide (causal rolling mean of weekday-pinned schedules)
        parts = []
        for day in range(cfg.tranches):
            mask = pd.Series(w_raw.index.dayofweek == (day % 7), index=w_raw.index)
            parts.append(w_raw.where(mask, np.nan).ffill().fillna(0.0))
        w = sum(parts) / float(cfg.tranches)
    else:
        w = w_raw
    # Causal delisting guard: zero out any coin on a day where its price is missing (no hindsight rewrite of t-1)
    alive = P.notna() & (P > 0)
    return w.where(alive, 0.0)


def live_target_row(P: pd.DataFrame, V: pd.DataFrame, F: pd.DataFrame, cfg: FIRConfig = FIRConfig()) -> Dict[str, float]:
    """Live execution adapter: calls the exact same `build_weights` function and returns the latest closed bar's targets."""
    w = build_weights(P, V, F, cfg)
    if w.empty:
        return {}
    last = w.iloc[-1]
    return {str(c): round(float(v), 6) for c, v in last.items() if abs(float(v)) > 1e-9}


def backtest(P: pd.DataFrame, V: pd.DataFrame, F: pd.DataFrame, cfg: FIRConfig = FIRConfig()) -> pd.DataFrame:
    """Strictly causal daily backtest with realistic taker fees, volume-tiered slippage, funding, and delist penalty."""
    w = build_weights(P, V, F, cfg)
    _, large = eligible_universe(V.reindex_like(P), top_n=cfg.top_n, floor_usd=cfg.vol_floor_usd)
    held = w.shift(1).fillna(0.0)
    turnover = w.diff().abs().fillna(w.abs())

    # Price returns (bar t-1 close -> bar t close)
    ret = P.pct_change(fill_method=None).fillna(0.0)
    price_pnl = (held * ret).sum(axis=1)

    # Funding PnL: long pays positive rate -> -held * F
    f_clean = F.reindex_like(P).fillna(0.0)
    funding_pnl = (-held * f_clean).sum(axis=1)

    # Costs: taker + tiered slippage, scaled by cost_mult (2.0 for double-cost stress)
    side_bp = pd.DataFrame(
        np.where(large.to_numpy(), SLIP_LARGE_BP, SLIP_SMALL_BP) + PERP_TAKER_BP,
        index=P.index, columns=P.columns,
    ) * float(cfg.cost_mult)
    trade_cost = (turnover * side_bp * 1e-4).sum(axis=1)

    # Causal delist penalty: held at t-1, price disappeared at t
    delisted_now = (held.abs() > 0) & (P.isna() | (P <= 0))
    delist_cost = (held.abs().where(delisted_now, 0.0) * (DELIST_PENALTY_BP * cfg.cost_mult * 1e-4)).sum(axis=1)

    net = price_pnl + funding_pnl - trade_cost - delist_cost
    return pd.DataFrame({
        "price_pnl": price_pnl,
        "funding_pnl": funding_pnl,
        "cost": trade_cost + delist_cost,
        "net": net,
        "gross": held.abs().sum(axis=1),
        "net_exposure": held.sum(axis=1),
        "turnover": turnover.sum(axis=1),
    }, index=P.index)


def summarize(bt: pd.DataFrame) -> dict:
    r = bt["net"].dropna()
    if len(r) < 2:
        return {"days": len(r), "sharpe": 0.0, "ann_return": 0.0, "max_dd": 0.0, "avg_gross": 0.0, "ann_turnover": 0.0}
    sd = float(r.std(ddof=1))
    sharpe = float(r.mean()) / sd * math.sqrt(365.0) if sd > 0 else 0.0
    eq = (1.0 + r).cumprod()
    dd = float((1.0 - eq / eq.cummax()).max())
    return {
        "days": int(len(r)),
        "sharpe": round(sharpe, 4),
        "ann_return": round(float(r.mean()) * 365.0, 5),
        "max_dd": round(dd, 5),
        "avg_gross": round(float(bt["gross"].mean()), 4),
        "ann_turnover": round(float(bt["turnover"].mean()) * 365.0, 2),
        "total_funding": round(float(bt["funding_pnl"].sum()), 5),
        "total_cost": round(float(bt["cost"].sum()), 5),
    }


# ---------------------------------------------------------------------------
# Wave 33-D: Native Institutional Infrastructure Overlay
#   BOCPD Persistence-Break Detection + H5/H6 Venue Clock Alignment + O4 Veto
# ---------------------------------------------------------------------------

_W33_CTX = Context(prec=50, rounding=ROUND_HALF_EVEN)
_W33_D0 = Decimal("0")
_W33_D1 = Decimal("1")
_W33_HOURS_PER_YEAR = Decimal("8760")
_W33_Q4 = Decimal("0.0001")
_W33_Q6 = Decimal("0.000001")

_W33_BOCPD_WATCH_PROB = Decimal("0.20")
_W33_BOCPD_BREAK_PROB = Decimal("0.45")
_W33_H5_SETTLEMENT_WINDOW_MIN = 45
_W33_O4_VETO_SCORE = Decimal("0.70")
_W33_VALID_CLOCK_HOURS = (1, 4, 8)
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


def apply_wave33_infra_overlay(
    *,
    coin: str,
    side: int,
    base_notional_usd: Any = Decimal("10000"),
    fir_score: Any = Decimal("1.5"),
    funding_consistency: Any = Decimal("0.85"),
    bocpd_changepoint_prob: Any = Decimal("0.05"),
    bocpd_run_length_bars: Any = Decimal("48"),
    persistence_break_threshold: Any = _W33_BOCPD_BREAK_PROB,
    hl_funding_1h_bps: Any = Decimal("1.5"),
    cex_funding_interval_bps: Any = Decimal("10.0"),
    cex_clock_hours: int = 8,
    minutes_to_cex_settlement: int = 120,
    o4_manipulation_veto: bool = False,
    o4_manipulation_score: Any = Decimal("0"),
    telemetry_ts_ms: Optional[int] = None,
    now_ms: Optional[int] = None,
    max_age_ms: int = 3_600_000,
    reduce_only: bool = False,
    order_intent: str = "ENTRY",
    live: bool = False,
) -> Dict[str, Any]:
    """Wave 33-D native infrastructure overlay for `funding_persistence`.

    Enforces:
      - Online BOCPD funding-persistence break detection & transition throttling
      - H5/H6 exact venue settlement-clock annualization alignment (1h HL vs 4h/8h CEX)
      - O4 manipulation radar veto & unconditional risk-reduction immunity
    """
    if live is not False:
        raise PermissionError("PAPER_SHADOW_ONLY: funding_persistence refuses live=True")
    if not isinstance(reduce_only, bool) or not isinstance(o4_manipulation_veto, bool):
        raise ValueError("reduce_only and o4_manipulation_veto must be bool")
    sym = str(coin or "").strip().upper()
    if not sym:
        raise ValueError("coin must be a non-empty string")
    if isinstance(side, bool) or side not in (1, -1):
        raise ValueError(f"side must be +1 or -1, got {side!r}")
    if isinstance(cex_clock_hours, bool) or cex_clock_hours not in _W33_VALID_CLOCK_HOURS:
        raise ValueError(f"cex_clock_hours must be in {_W33_VALID_CLOCK_HOURS}, got {cex_clock_hours!r}")
    if isinstance(minutes_to_cex_settlement, bool) or not isinstance(minutes_to_cex_settlement, int) or minutes_to_cex_settlement < 0:
        raise ValueError(f"minutes_to_cex_settlement must be non-negative int, got {minutes_to_cex_settlement!r}")

    notional = _w33_dec(base_notional_usd, "base_notional_usd", allow_negative=False)
    fir_d = _w33_dec(fir_score, "fir_score", allow_negative=True)
    cons_d = _w33_dec(funding_consistency, "funding_consistency", allow_negative=False)
    if cons_d > _W33_D1:
        raise ValueError(f"funding_consistency must be in [0, 1], got {cons_d!r}")
    cp_prob = _w33_dec(bocpd_changepoint_prob, "bocpd_changepoint_prob", allow_negative=False)
    if cp_prob > _W33_D1:
        raise ValueError(f"bocpd_changepoint_prob must be in [0, 1], got {cp_prob!r}")
    run_len = _w33_dec(bocpd_run_length_bars, "bocpd_run_length_bars", allow_negative=False)
    break_th = _w33_dec(persistence_break_threshold, "persistence_break_threshold", allow_negative=False, allow_zero=False)
    if break_th > _W33_D1:
        raise ValueError(f"persistence_break_threshold must be in (0, 1], got {break_th!r}")
    hl_1h = _w33_dec(hl_funding_1h_bps, "hl_funding_1h_bps", allow_negative=True)
    cex_int = _w33_dec(cex_funding_interval_bps, "cex_funding_interval_bps", allow_negative=True)
    o4_score = _w33_dec(o4_manipulation_score, "o4_manipulation_score", allow_negative=False)
    if o4_score > _W33_D1:
        raise ValueError(f"o4_manipulation_score must be in [0, 1], got {o4_score!r}")

    is_fresh, age_ms, clock_status = _w33_check_clock(telemetry_ts_ms, now_ms, max_age_ms)
    intent = str(order_intent or "ENTRY").strip().upper()
    risk_red = bool(reduce_only or intent in _W33_RISK_REDUCTION_INTENTS)

    with localcontext(_W33_CTX):
        hl_ann_bps = hl_1h * _W33_HOURS_PER_YEAR
        cex_ann_bps = cex_int * (_W33_HOURS_PER_YEAR / Decimal(cex_clock_hours))
        clock_aligned_spread_ann_bps = hl_ann_bps - cex_ann_bps
        # Signed carry earned by `side` on HL (positive funding => short receives => -side * hl_ann_bps)
        expected_hl_carry_ann_bps = (-Decimal(side)) * hl_ann_bps

        if cp_prob >= break_th:
            bocpd_state = "PERSISTENCE_BREAK"
            bocpd_mult = _W33_D0
        elif cp_prob >= _W33_BOCPD_WATCH_PROB:
            bocpd_state = "TRANSITION_WATCH"
            bocpd_mult = Decimal("0.50")
        else:
            bocpd_state = "STABLE_PERSISTENT"
            bocpd_mult = _W33_D1

    h5_window = bool(minutes_to_cex_settlement <= _W33_H5_SETTLEMENT_WINDOW_MIN)
    h6_mismatch = bool(cex_clock_hours != 1)
    o4_triggered = bool(o4_manipulation_veto or o4_score >= _W33_O4_VETO_SCORE)

    raw_vetoes: List[str] = []
    if not is_fresh:
        raw_vetoes.append(clock_status)
    if o4_triggered:
        raw_vetoes.append("O4_MANIPULATION_SELF_DEFENCE")
    if bocpd_state == "PERSISTENCE_BREAK":
        raw_vetoes.append("BOCPD_FUNDING_PERSISTENCE_BREAK")
    if expected_hl_carry_ann_bps <= _W33_D0 and not h5_window:
        raw_vetoes.append("FUNDING_DIRECTION_MISALIGNED")

    if risk_red:
        allowed = True
        eff_mult = _W33_D1
        veto_reasons: List[str] = []
        bypassed_vetoes = list(raw_vetoes)
        action = f"ALLOW_{intent}"
    else:
        allowed = len(raw_vetoes) == 0
        eff_mult = bocpd_mult if allowed else _W33_D0
        veto_reasons = list(raw_vetoes)
        bypassed_vetoes = []
        action = "ALLOW_PERSISTENT_CARRY_ENTRY" if allowed else "BLOCKED_ENTRY"

    with localcontext(_W33_CTX):
        eff_notional = notional * eff_mult

    return {
        "strategy": "funding_persistence",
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
        "fir_score": _w33_dec_str(fir_d, _W33_Q4),
        "funding_consistency": _w33_dec_str(cons_d, _W33_Q4),
        "bocpd_state": bocpd_state,
        "bocpd_changepoint_prob": _w33_dec_str(cp_prob, _W33_Q4),
        "bocpd_run_length_bars": _w33_dec_str(run_len, _W33_Q4),
        "hl_funding_ann_bps": _w33_dec_str(hl_ann_bps, _W33_Q4),
        "cex_funding_ann_bps": _w33_dec_str(cex_ann_bps, _W33_Q4),
        "clock_aligned_spread_ann_bps": _w33_dec_str(clock_aligned_spread_ann_bps, _W33_Q4),
        "expected_hl_carry_ann_bps": _w33_dec_str(expected_hl_carry_ann_bps, _W33_Q4),
        "cex_clock_hours": int(cex_clock_hours),
        "h5_settlement_window_active": h5_window,
        "h6_schedule_mismatch_active": h6_mismatch,
        "o4_veto_active": o4_triggered,
        "effective_size_mult": _w33_dec_str(eff_mult, _W33_Q4),
        "base_notional_usd": _w33_dec_str(notional, _W33_Q4),
        "effective_notional_usd": _w33_dec_str(eff_notional, _W33_Q4),
        "telemetry_fresh": is_fresh,
        "telemetry_age_ms": age_ms,
        "clock_status": clock_status,
        "veto_reasons": veto_reasons,
        "bypassed_vetoes": bypassed_vetoes,
    }

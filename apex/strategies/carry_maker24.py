"""Strategy 2 (Execution Alpha): 24-Hour Post-Only ALO Execution Engine for Weekly Carry (`carry_maker24`).

Mathematical Specification
--------------------------
Problem:
  Weekly carry turns over 46-65x/year paying 4.5 bp taker + ~6 bp slippage = ~10.5 bp/side (~5-7%/yr drag).
  Resting passive ALO (post-only) limit orders over a 24-hour window after a weekly rebalance captures
  half-spread instead of paying it, with a taker-sweep fallback at t_0 + 24 h so tracking never drifts.

Microstructure & Queue-Position Fill Model (Strictly Causal):
  For a parent order `(coin, side in {+1, -1}, target_qty)` starting at `start_ms` with horizon `horizon_ms`:
    - Tick size (Hyperliquid 5-sig-fig rule): `tick(px) = 10 ** (floor(log10(px)) - 4)`.
    - Passive post-only price:
        * Buy (+1): `round_down(bid, tick)` strictly `< ask` (never crosses touch).
        * Sell (-1): `round_up(ask, tick)` strictly `> bid`.
    - Queue position realism:
        * Upon posting at `p_lim`, our order sits behind `queue_ahead = queue_frac * touch_size` (default 50%).
        * On each subsequent causal tape event `(ts_ms, bid, bid_sz, ask, ask_sz, trade_px, trade_sz, trade_side)`:
            1. If price trades strictly through `p_lim` (`trade_px < p_lim` for buy; `trade_px > p_lim` for sell):
               queue clears and we fill `min(remaining, trade_sz)` at `p_lim` paying `MAKER_FEE_BP` (1.5 bp).
            2. If price trades AT `p_lim` (`trade_px == p_lim`) on the aggressive opposing side:
               `trade_sz` first drains `queue_ahead`, then fills our resting `remaining` at `p_lim`!
            3. Adverse-move re-peg: if mid moves away from `p_lim` by `> reprice_bp` (default 15 bp)
               and `reprices < max_reprices` (default 24), cancel and re-post at the new passive touch
               (resetting `queue_ahead` to the new touch depth!).
    - Deadline fallback: at `ts_ms >= start_ms + horizon_ms`, any `remaining > 0` sweeps as IOC taker
      at the current opposing touch (`ask` for buy, `bid` for sell) + `TAKER_SLIP_FALLBACK_BP` + `TAKER_FEE_BP` (4.5 bp).

Benchmark Comparison:
  - Compares passive total implementation shortfall (vs arrival mid at `start_ms`) directly against
    immediate IOC taker execution at `start_ms` (`ask`/`bid` + `TAKER_FEE_BP`).
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import (
    Context,
    Decimal,
    InvalidOperation,
    ROUND_CEILING,
    ROUND_FLOOR,
    ROUND_HALF_EVEN,
    localcontext,
)
import hashlib
import json
import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import pandas as pd

EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False

MAKER_FEE_BP = 1.5
TAKER_FEE_BP = 4.5
TAKER_SLIP_FALLBACK_BP = 2.0

# Wave 29-B Cross-Fusion Exact-Decimal Constants (Binance rank + 4x ATR(20) + BTC-MA200 + R2 Box Stress + ALO)
_FUSION_CTX = Context(prec=50, rounding=ROUND_HALF_EVEN)
_D0 = Decimal("0")
_D1 = Decimal("1")
_D2 = Decimal("2")
_D100 = Decimal("100")
_DBPS = Decimal("10000")
_Q4 = Decimal("0.0001")
_Q6 = Decimal("0.000001")
_Q8 = Decimal("0.00000001")

ATR_STOP_MULT_4X: Decimal = Decimal("4.0")
MIN_ATR_STOP_PCT: Decimal = Decimal("0.05")
MAX_ATR_STOP_PCT: Decimal = Decimal("0.60")
FALLBACK_ATR_STOP_PCT: Decimal = Decimal("0.20")

BOX_STRESS_ELEVATED_BP: Decimal = Decimal("60")
BOX_STRESS_THRESHOLD_BP: Decimal = Decimal("100")
BOX_STRESS_CRISIS_BP: Decimal = Decimal("130")

REGIME_NORMAL_MULT: Decimal = Decimal("1.00")
REGIME_ELEVATED_MULT: Decimal = Decimal("0.75")
REGIME_STRESS_MULT: Decimal = Decimal("0.50")
REGIME_CRISIS_MULT: Decimal = Decimal("0.25")

HL_ALO_MAKER_FEE_BP_DEC: Decimal = Decimal("1.5")
HL_TAKER_FEE_BP_DEC: Decimal = Decimal("4.5")
RISK_REDUCTION_INTENTS: frozenset[str] = frozenset({"REDUCE_ONLY", "HALT", "FLATTEN"})


@dataclass(frozen=True)
class Maker24Config:
    horizon_s: float = 24 * 3600.0
    queue_frac: float = 0.50         # conservative: assume 50% of top-of-book depth is ahead of us
    reprice_bp: float = 15.0         # re-peg passively when mid drifts > 15 bp away
    max_reprices: int = 24           # cap cancels/re-pegs to protect address rate limit (OMS L9)
    maker_fee_bp: float = MAKER_FEE_BP
    taker_fee_bp: float = TAKER_FEE_BP
    taker_slip_bp: float = TAKER_SLIP_FALLBACK_BP


@dataclass(frozen=True)
class TapeEvent:
    ts_ms: int
    bid: float
    bid_sz: float
    ask: float
    ask_sz: float
    trade_px: Optional[float] = None
    trade_sz: float = 0.0
    trade_side: int = 0              # +1 buyer-initiated, -1 seller-initiated, 0 quote-only


@dataclass(frozen=True)
class ExecReport:
    coin: str
    side: int
    target_qty: float
    filled_maker: float
    filled_taker: float
    arrival_mid: float
    avg_exec_px: float
    maker_ratio: float
    reprices: int
    passive_is_bp: float             # implementation shortfall vs arrival mid (positive = cost, negative = gain)
    immediate_taker_is_bp: float     # benchmark cost of immediate taker sweep at arrival
    savings_bp: float                # immediate_taker_is_bp - passive_is_bp (>0 means maker24 beat taker)


def hl_tick(px: float) -> float:
    """Hyperliquid 5-significant-figure tick size (docs/GROUND_TRUTH.md section 1.1)."""
    if not math.isfinite(px) or px <= 0:
        raise ValueError(f"invalid price {px!r}")
    return 10.0 ** (math.floor(math.log10(px)) - 4)


def passive_limit_price(side: int, bid: float, ask: float) -> float:
    """Strict post-only (ALO) limit price that never reaches the opposing touch."""
    t = hl_tick(0.5 * (bid + ask))
    if side > 0:
        px = math.floor(bid / t + 1e-12) * t
        if px >= ask:
            px = max(t, ask - t)
        return round(px, 10)
    px = math.ceil(ask / t - 1e-12) * t
    if px <= bid:
        px = bid + t
    return round(px, 10)


def simulate_maker24(
    coin: str,
    side: int,
    target_qty: float,
    events: Sequence[TapeEvent],
    cfg: Maker24Config = Maker24Config(),
) -> ExecReport:
    """Strictly causal event-driven simulation of one 24-hour ALO parent order over tape events."""
    if side not in (1, -1):
        raise ValueError("side must be +1 or -1")
    if not math.isfinite(target_qty) or target_qty <= 0 or not events:
        raise ValueError("target_qty must be positive and events non-empty")

    first = events[0]
    arrival_mid = 0.5 * (first.bid + first.ask)
    if not math.isfinite(arrival_mid) or arrival_mid <= 0:
        raise ValueError("invalid arrival mid")

    # Benchmark: immediate taker sweep at arrival touch + taker fee + slippage
    imm_px = first.ask * (1.0 + cfg.taker_slip_bp * 1e-4) if side > 0 else first.bid * (1.0 - cfg.taker_slip_bp * 1e-4)
    imm_is_bp = side * (imm_px / arrival_mid - 1.0) * 1e4 + cfg.taker_fee_bp

    deadline_ms = first.ts_ms + int(cfg.horizon_s * 1000.0)
    remaining = float(target_qty)
    filled_maker = 0.0
    filled_taker = 0.0
    notional_cost = 0.0       # signed execution price * qty (plus fee in price terms)

    p_lim = passive_limit_price(side, first.bid, first.ask)
    queue_ahead = cfg.queue_frac * (first.bid_sz if side > 0 else first.ask_sz)
    reprices = 0
    last_ev = first

    for ev in events:
        if remaining <= 1e-12:
            break
        if ev.ts_ms < last_ev.ts_ms:
            raise ValueError("events must be in non-decreasing timestamp order")
        last_ev = ev
        if ev.ts_ms >= deadline_ms:
            break

        # 1. Process trade prints strictly causal at ev.ts_ms
        if ev.trade_px is not None and ev.trade_sz > 0 and math.isfinite(ev.trade_px):
            through = (ev.trade_px < p_lim - 1e-12) if side > 0 else (ev.trade_px > p_lim + 1e-12)
            at_touch = abs(ev.trade_px - p_lim) <= 1e-12 and (
                (side > 0 and ev.trade_side <= 0) or (side < 0 and ev.trade_side >= 0)
            )
            if through:
                queue_ahead = 0.0
                take = min(remaining, ev.trade_sz)
                remaining -= take
                filled_maker += take
                eff_px = p_lim * (1.0 + side * cfg.maker_fee_bp * 1e-4)
                notional_cost += take * eff_px
            elif at_touch:
                if ev.trade_sz <= queue_ahead:
                    queue_ahead -= ev.trade_sz
                else:
                    avail = ev.trade_sz - queue_ahead
                    queue_ahead = 0.0
                    take = min(remaining, avail)
                    remaining -= take
                    filled_maker += take
                    eff_px = p_lim * (1.0 + side * cfg.maker_fee_bp * 1e-4)
                    notional_cost += take * eff_px

        if remaining <= 1e-12:
            break

        # 2. Check adverse drift re-peg (strictly causal: uses current ev bid/ask only)
        mid = 0.5 * (ev.bid + ev.ask)
        if mid > 0 and ev.bid > 0 and ev.ask > ev.bid:
            drift_bp = side * (mid / p_lim - 1.0) * 1e4
            if drift_bp > cfg.reprice_bp and reprices < cfg.max_reprices:
                new_lim = passive_limit_price(side, ev.bid, ev.ask)
                if new_lim != p_lim:
                    p_lim = new_lim
                    queue_ahead = cfg.queue_frac * (ev.bid_sz if side > 0 else ev.ask_sz)
                    reprices += 1

    # 3. Deadline fallback: sweep any remainder as IOC taker at last_ev touch
    if remaining > 1e-12:
        sweep_px = last_ev.ask * (1.0 + cfg.taker_slip_bp * 1e-4) if side > 0 else last_ev.bid * (1.0 - cfg.taker_slip_bp * 1e-4)
        eff_px = sweep_px * (1.0 + side * cfg.taker_fee_bp * 1e-4)
        filled_taker += remaining
        notional_cost += remaining * eff_px
        remaining = 0.0

    total = filled_maker + filled_taker
    avg_px = notional_cost / total
    passive_is_bp = side * (avg_px / arrival_mid - 1.0) * 1e4
    return ExecReport(
        coin=coin,
        side=side,
        target_qty=target_qty,
        filled_maker=round(filled_maker, 8),
        filled_taker=round(filled_taker, 8),
        arrival_mid=arrival_mid,
        avg_exec_px=avg_px,
        maker_ratio=filled_maker / total if total > 0 else 0.0,
        reprices=reprices,
        passive_is_bp=round(passive_is_bp, 3),
        immediate_taker_is_bp=round(imm_is_bp, 3),
        savings_bp=round(imm_is_bp - passive_is_bp, 3),
    )


def plan_maker24_signals(df_bbo: pd.DataFrame, side: int, target_qty: float, cfg: Maker24Config = Maker24Config()) -> pd.DataFrame:
    """Causal rolling passive-quote generator over a BBO DataFrame (for lookahead-shuffling verification)."""
    if df_bbo.empty:
        return pd.DataFrame(columns=["limit_px", "reprice"], index=df_bbo.index)
    out = []
    cur_lim: Optional[float] = None
    reprices = 0
    for _, row in df_bbo.iterrows():
        bid, ask = float(row["bid"]), float(row["ask"])
        if not (math.isfinite(bid) and math.isfinite(ask) and bid > 0 and ask > bid):
            out.append({"limit_px": cur_lim if cur_lim is not None else float("nan"), "reprice": 0})
            continue
        did = 0
        if cur_lim is None:
            cur_lim = passive_limit_price(side, bid, ask)
        else:
            mid = 0.5 * (bid + ask)
            if side * (mid / cur_lim - 1.0) * 1e4 > cfg.reprice_bp and reprices < cfg.max_reprices:
                new_lim = passive_limit_price(side, bid, ask)
                if new_lim != cur_lim:
                    cur_lim = new_lim
                    reprices += 1
                    did = 1
        out.append({"limit_px": cur_lim, "reprice": did})
    return pd.DataFrame(out, index=df_bbo.index)


# ---------------------------------------------------------------------------
# Wave 29-B Opt-In Deep Quant Cross-Fusion Helpers (Pure Lane A / Exact Decimal)
#   1) Binance-funding cross-venue rank signal (HL_EDGE Clusters 42-45)
#   2) 4x ATR(20) stop-width + BTC-MA200 + R2 box-stress regime throttle
#   3) HL ALO post-only maker-first gating (NEVER blocking reduce_only / HALT / FLATTEN)
# ---------------------------------------------------------------------------


def _assert_paper_shadow_only(*, live: bool = False) -> None:
    if live is not False:
        raise PermissionError(
            "Fail-closed: carry_maker24 is strictly PAPER_SHADOW_ONLY "
            "(LIVE_ORDER_CAPABLE=False); live=True is unconditionally prohibited."
        )


def _to_strict_decimal(
    value: Any,
    name: str,
    *,
    allow_zero: bool = True,
    allow_negative: bool = True,
) -> Decimal:
    """Convert Decimal/int/str/finite-float to exact Decimal; fail closed on bool/None/NaN/Inf."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite numeric value, got {value!r}")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite, got {value!r}")
        dec = Decimal(str(value))
    elif isinstance(value, str):
        s = value.strip()
        if not s:
            raise ValueError(f"{name} cannot be empty string")
        try:
            dec = Decimal(s)
        except InvalidOperation as exc:
            raise ValueError(f"{name} is not a valid decimal: {value!r}") from exc
    else:
        raise ValueError(f"{name} has unsupported type {type(value).__name__}")
    if not dec.is_finite():
        raise ValueError(f"{name} must be finite (NaN/sNaN/Inf rejected), got {value!r}")
    if not allow_negative and dec < _D0:
        raise ValueError(f"{name} must be non-negative, got {dec}")
    if not allow_zero and dec == _D0:
        raise ValueError(f"{name} must be non-zero, got 0")
    return _D0 if dec == _D0 else dec


def _dec_str(val: Decimal) -> str:
    if val == _D0:
        return "0"
    rendered = format(val.normalize(), "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return "0" if rendered in ("", "-0") else rendered


def _canonical_sha256(obj: Any) -> str:
    def _norm(x: Any) -> Any:
        if isinstance(x, Decimal):
            if not x.is_finite():
                raise ValueError(f"Non-finite Decimal in hash payload: {x!r}")
            return _dec_str(x)
        if isinstance(x, float):
            if not math.isfinite(x):
                raise ValueError(f"Non-finite float in hash payload: {x!r}")
            return 0.0 if x == 0.0 else x
        if isinstance(x, Mapping):
            return {str(k): _norm(v) for k, v in sorted(x.items(), key=lambda kv: str(kv[0]))}
        if isinstance(x, (list, tuple)):
            return [_norm(v) for v in x]
        return x

    raw = json.dumps(_norm(obj), sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _check_fresh_telemetry(
    telemetry_ts_ms: Optional[int],
    now_ms: Optional[int],
    max_age_ms: int,
) -> Tuple[bool, Optional[int], str]:
    """Fail-closed freshness check when clock domain timestamps are supplied."""
    if isinstance(max_age_ms, bool) or not isinstance(max_age_ms, int) or max_age_ms < 0:
        raise ValueError(f"max_age_ms must be a non-negative int, got {max_age_ms!r}")
    if telemetry_ts_ms is None and now_ms is None:
        return True, None, "NO_CLOCK_GIVEN"
    if telemetry_ts_ms is None or now_ms is None:
        return False, None, "INCOMPLETE_TELEMETRY_CLOCK"
    if isinstance(telemetry_ts_ms, bool) or not isinstance(telemetry_ts_ms, int) or telemetry_ts_ms < 0:
        raise ValueError(f"telemetry_ts_ms must be a non-negative int, got {telemetry_ts_ms!r}")
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise ValueError(f"now_ms must be a non-negative int, got {now_ms!r}")
    age = now_ms - telemetry_ts_ms
    if age < 0:
        return False, age, "FUTURE_TELEMETRY_REJECTED"
    if age > max_age_ms:
        return False, age, "STALE_TELEMETRY_REJECTED"
    return True, age, "FRESH"


def _is_risk_reduction(reduce_only: bool, order_intent: str) -> bool:
    if not isinstance(reduce_only, bool):
        raise ValueError(f"reduce_only must be bool, got {reduce_only!r}")
    intent = str(order_intent or "ENTRY").strip().upper()
    return bool(reduce_only or intent in RISK_REDUCTION_INTENTS)


def hl_tick_decimal(px: Union[Decimal, int, str, float]) -> Decimal:
    """Exact Decimal Hyperliquid 5-significant-figure tick size (`10 ** (floor(log10(px)) - 4)`)."""
    p = _to_strict_decimal(px, "px", allow_zero=False, allow_negative=False)
    exp = p.adjusted() - 4
    return Decimal("1").scaleb(exp)


def passive_limit_price_decimal(
    side: int,
    bid: Union[Decimal, int, str, float],
    ask: Union[Decimal, int, str, float],
) -> Decimal:
    """Exact Decimal strict post-only (ALO) limit price that never crosses the opposing touch."""
    if side not in (1, -1):
        raise ValueError(f"side must be +1 or -1, got {side!r}")
    b = _to_strict_decimal(bid, "bid", allow_zero=False, allow_negative=False)
    a = _to_strict_decimal(ask, "ask", allow_zero=False, allow_negative=False)
    if b >= a:
        raise ValueError(f"Crossed or zero-width quote rejected: bid={b} >= ask={a}")
    with localcontext(_FUSION_CTX):
        mid = (b + a) / _D2
        tick = hl_tick_decimal(mid)
        if side > 0:
            steps = (b / tick).to_integral_value(rounding=ROUND_FLOOR)
            px = steps * tick
            if px >= a:
                px = max(tick, a - tick)
            return px.normalize()
        steps = (a / tick).to_integral_value(rounding=ROUND_CEILING)
        px = steps * tick
        if px <= b:
            px = b + tick
        return px.normalize()


def rank_binance_cross_venue_carry_causal(
    binance_funding_history: Sequence[Mapping[str, Any]],
    *,
    lookback: int = 7,
    min_periods: int = 1,
    max_coin_weight: Union[Decimal, int, str, float] = Decimal("0.05"),
    max_gross: Union[Decimal, int, str, float] = Decimal("2.00"),
    live: bool = False,
) -> Dict[str, Any]:
    """Strictly causal Binance-funding cross-sectional ranker for Hyperliquid carry execution.

    Connects HL_EDGE Clusters 42-45 (`crypto_book_binance_rerank`): ranks coins strictly using
    trailing Binance USD-M funding history ``<= t`` (never reading future bars), going SHORT
    highest positive funding coins and LONG lowest/negative funding coins on a bounded,
    dollar-neutral book, with a deterministic ``prefix_sha256`` digest.
    """
    _assert_paper_shadow_only(live=live)
    if isinstance(lookback, bool) or not isinstance(lookback, int) or lookback < 1:
        raise ValueError(f"lookback must be int >= 1, got {lookback!r}")
    if isinstance(min_periods, bool) or not isinstance(min_periods, int) or not (1 <= min_periods <= lookback):
        raise ValueError(f"min_periods must be in [1, lookback], got {min_periods!r}")
    max_w = _to_strict_decimal(max_coin_weight, "max_coin_weight", allow_zero=False, allow_negative=False)
    max_g = _to_strict_decimal(max_gross, "max_gross", allow_zero=False, allow_negative=False)

    history_buf: Dict[str, List[Decimal]] = {}
    rows: List[Dict[str, Any]] = []

    with localcontext(_FUSION_CTX):
        for idx, raw_row in enumerate(binance_funding_history):
            if not isinstance(raw_row, Mapping):
                raise TypeError(f"binance_funding_history[{idx}] must be a Mapping")
            rates_map = raw_row.get("rates", raw_row) if "rates" in raw_row and isinstance(raw_row["rates"], Mapping) else raw_row
            ts_ms = raw_row.get("timestamp_ms") if "rates" in raw_row else None

            for coin_raw, rate_raw in sorted(rates_map.items(), key=lambda kv: str(kv[0])):
                coin = str(coin_raw).strip().upper()
                if not coin:
                    continue
                rate_dec = _to_strict_decimal(rate_raw, f"binance_funding[{idx}][{coin}]")
                buf = history_buf.setdefault(coin, [])
                buf.append(rate_dec)
                if len(buf) > lookback:
                    del buf[0]

            eligible_means: List[Tuple[Decimal, str]] = []
            for coin in sorted(history_buf.keys()):
                buf = history_buf[coin]
                if len(buf) >= min_periods:
                    mean_r = (sum(buf, _D0) / Decimal(len(buf))).quantize(_Q8, rounding=ROUND_HALF_EVEN)
                    eligible_means.append((mean_r, coin))

            ranks: Dict[str, str] = {}
            weights: Dict[str, str] = {}
            mean_funding_map: Dict[str, str] = {c: _dec_str(m) for m, c in eligible_means}

            n_elig = len(eligible_means)
            if n_elig >= 2:
                # Sort ascending by funding rate (lowest funding -> rank +1 LONG; highest -> rank -1 SHORT)
                eligible_means.sort(key=lambda pair: (pair[0], pair[1]))
                denom = Decimal(n_elig - 1)
                raw_scores: Dict[str, Decimal] = {}
                for pos_i, (_, coin) in enumerate(eligible_means):
                    # pos_i = 0 (lowest funding) => +1; pos_i = n-1 (highest funding) => -1
                    score = (_D1 - (_D2 * Decimal(pos_i) / denom)).quantize(_Q6, rounding=ROUND_HALF_EVEN)
                    raw_scores[coin] = score
                    ranks[coin] = _dec_str(score)

                # Dollar-neutral bounded weights: sum(w) == 0, |w_i| <= max_w, sum(|w_i|) <= max_g
                mean_score = sum(raw_scores.values(), _D0) / Decimal(n_elig)
                centered = {c: raw_scores[c] - mean_score for c in sorted(raw_scores)}
                max_abs_c = max((abs(v) for v in centered.values()), default=_D0)
                if max_abs_c > _D0:
                    scaled = {c: (v / max_abs_c) * max_w for c, v in centered.items()}
                    gross = sum((abs(v) for v in scaled.values()), _D0)
                    if gross > max_g:
                        shrink = max_g / gross
                        scaled = {c: v * shrink for c, v in scaled.items()}
                    for c, v in scaled.items():
                        weights[c] = _dec_str(v.quantize(_Q6, rounding=ROUND_HALF_EVEN))
                else:
                    for c in centered:
                        weights[c] = "0"
            elif n_elig == 1:
                only_m, only_c = eligible_means[0]
                sign_s = Decimal("-1") if only_m > _D0 else (Decimal("1") if only_m < _D0 else _D0)
                ranks[only_c] = _dec_str(sign_s)
                weights[only_c] = _dec_str((sign_s * min(max_w, max_g)).quantize(_Q6, rounding=ROUND_HALF_EVEN))

            rows.append(
                {
                    "index": idx,
                    "timestamp_ms": ts_ms,
                    "eligible_count": n_elig,
                    "mean_funding": mean_funding_map,
                    "ranks": ranks,
                    "weights": weights,
                }
            )

    prefix_sha256 = _canonical_sha256(rows)
    latest = rows[-1] if rows else {"ranks": {}, "weights": {}, "mean_funding": {}}
    return {
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "lookback": lookback,
        "rows": rows,
        "latest_ranks": latest["ranks"],
        "latest_weights": latest["weights"],
        "latest_mean_funding": latest["mean_funding"],
        "prefix_sha256": prefix_sha256,
    }


def compute_atr4x_stop_and_regime_throttle(
    *,
    entry_px: Union[Decimal, int, str, float],
    side: int,
    btc_close: Union[Decimal, int, str, float],
    btc_ma200: Union[Decimal, int, str, float],
    atr20: Optional[Union[Decimal, int, str, float]] = None,
    box_spread_over_tbill_bp: Optional[Union[Decimal, int, str, float]] = None,
    telemetry_ts_ms: Optional[int] = None,
    now_ms: Optional[int] = None,
    max_age_ms: int = 3_600_000,
    reduce_only: bool = False,
    order_intent: str = "ENTRY",
    live: bool = False,
) -> Dict[str, Any]:
    """Compute exact-Decimal 4x ATR(20) stop width + BTC-MA200 + R2 box-stress regime throttle.

    Aligned with `apex/stop_throttle_study.py` (`WIDER_ATR_STOP_4X_REGIME_THROTTLE`) and
    `apex/rates/usd_rate_map.py` (R2 Box-Spread Stress Regime Gate).
    Risk reductions (`reduce_only=True` or `order_intent in {"REDUCE_ONLY", "HALT", "FLATTEN"}`)
    are NEVER blocked or down-throttled.
    """
    _assert_paper_shadow_only(live=live)
    if side not in (1, -1):
        raise ValueError(f"side must be +1 or -1, got {side!r}")
    risk_red = _is_risk_reduction(reduce_only, order_intent)
    px = _to_strict_decimal(entry_px, "entry_px", allow_zero=False, allow_negative=False)
    btc_c = _to_strict_decimal(btc_close, "btc_close", allow_zero=False, allow_negative=False)
    btc_m = _to_strict_decimal(btc_ma200, "btc_ma200", allow_zero=False, allow_negative=False)
    atr_d = (
        None
        if atr20 is None
        else _to_strict_decimal(atr20, "atr20", allow_zero=False, allow_negative=False)
    )
    box_bp = (
        None
        if box_spread_over_tbill_bp is None
        else _to_strict_decimal(box_spread_over_tbill_bp, "box_spread_over_tbill_bp", allow_negative=True)
    )

    is_fresh, age_ms, clock_status = _check_fresh_telemetry(telemetry_ts_ms, now_ms, max_age_ms)

    with localcontext(_FUSION_CTX):
        if atr_d is None:
            stop_width_pct = FALLBACK_ATR_STOP_PCT
            stop_source = "WARMUP_FALLBACK_20PCT"
        else:
            raw_pct = (ATR_STOP_MULT_4X * atr_d) / px
            stop_width_pct = max(MIN_ATR_STOP_PCT, min(MAX_ATR_STOP_PCT, raw_pct)).quantize(_Q6, rounding=ROUND_HALF_EVEN)
            stop_source = "ATR20_4X"

        stop_px = (
            (px * (_D1 - stop_width_pct)) if side > 0 else (px * (_D1 + stop_width_pct))
        ).quantize(_Q6, rounding=ROUND_HALF_EVEN)

        btc_below_ma200 = btc_c < btc_m
        box_stress_triggered = box_bp is not None and box_bp >= BOX_STRESS_THRESHOLD_BP
        box_crisis_triggered = box_bp is not None and box_bp >= BOX_STRESS_CRISIS_BP

        if not is_fresh:
            regime = "STALE_TELEMETRY_FAIL_CLOSED"
            throttle_mult = _D0
            allow_new_entries = False
            reason = f"Telemetry failed freshness gate ({clock_status})"
        elif box_bp is None:
            regime = "MISSING_BOX_STRESS_FAIL_CLOSED"
            throttle_mult = REGIME_STRESS_MULT
            allow_new_entries = not btc_below_ma200
            reason = "Missing R2 box-spread stress telemetry; fail-closed 0.50x cap"
        elif box_crisis_triggered or (btc_below_ma200 and box_stress_triggered):
            regime = "CRISIS"
            throttle_mult = REGIME_CRISIS_MULT
            allow_new_entries = True
            reason = "Crisis regime (box >= 130 bp or BTC < MA200 + box >= 100 bp): 0.25x throttle"
        elif btc_below_ma200 or box_stress_triggered:
            regime = "STRESS"
            throttle_mult = REGIME_STRESS_MULT
            allow_new_entries = True
            reason = "Stress regime (BTC < MA200 or box >= 100 bp): 0.50x throttle"
        elif box_bp >= BOX_STRESS_ELEVATED_BP:
            regime = "ELEVATED"
            throttle_mult = REGIME_ELEVATED_MULT
            allow_new_entries = True
            reason = "Elevated box spread (>= 60 bp): 0.75x throttle"
        else:
            regime = "NORMAL"
            throttle_mult = REGIME_NORMAL_MULT
            allow_new_entries = True
            reason = "Normal regime (BTC >= MA200 and box < 60 bp): 1.00x"

    effective_mult = REGIME_NORMAL_MULT if risk_red else throttle_mult
    allowed = True if risk_red else (allow_new_entries and throttle_mult > _D0)
    payload: Dict[str, Any] = {
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "entry_px": _dec_str(px),
        "side": int(side),
        "atr20": None if atr_d is None else _dec_str(atr_d),
        "atr_stop_mult": _dec_str(ATR_STOP_MULT_4X),
        "stop_width_pct": _dec_str(stop_width_pct),
        "stop_px": _dec_str(stop_px),
        "stop_source": stop_source,
        "btc_close": _dec_str(btc_c),
        "btc_ma200": _dec_str(btc_m),
        "btc_below_ma200": bool(btc_below_ma200),
        "box_spread_over_tbill_bp": None if box_bp is None else _dec_str(box_bp),
        "regime": regime,
        "throttle_mult": _dec_str(throttle_mult),
        "effective_throttle_mult": _dec_str(effective_mult),
        "allowed": bool(allowed),
        "reduce_only": bool(risk_red),
        "order_intent": str(order_intent or "ENTRY").strip().upper(),
        "risk_reduction_bypass": bool(risk_red),
        "telemetry_fresh": bool(is_fresh),
        "telemetry_age_ms": age_ms,
        "clock_status": clock_status,
        "reason": "RISK_REDUCTION_NEVER_BLOCKED" if risk_red else reason,
    }
    payload["snapshot_sha256"] = _canonical_sha256(payload)
    return payload


def plan_carry_maker24_fusion_order(
    *,
    coin: str,
    side: int,
    target_qty: Union[Decimal, int, str, float],
    bid: Union[Decimal, int, str, float],
    ask: Union[Decimal, int, str, float],
    btc_close: Union[Decimal, int, str, float],
    btc_ma200: Union[Decimal, int, str, float],
    atr20: Optional[Union[Decimal, int, str, float]] = None,
    box_spread_over_tbill_bp: Optional[Union[Decimal, int, str, float]] = None,
    binance_funding_rates: Optional[Mapping[str, Any]] = None,
    binance_rank_score: Optional[Union[Decimal, int, str, float]] = None,
    expected_carry_bp: Union[Decimal, int, str, float] = Decimal("10.0"),
    telemetry_ts_ms: Optional[int] = None,
    now_ms: Optional[int] = None,
    max_age_ms: int = 3_600_000,
    reduce_only: bool = False,
    order_intent: str = "ENTRY",
    cfg: Maker24Config = Maker24Config(),
    live: bool = False,
) -> Dict[str, Any]:
    """Opt-in Wave 29-B fused carry execution planner for `carry_maker24`.

    Wires:
      1. Binance-funding cross-venue rank alignment,
      2. 4x ATR(20) stop-width + BTC-MA200 + R2 box-stress regime throttle,
      3. HL ALO post-only maker-first gating (`tif="Alo"`, `post_only=True`, exact 5-sig-fig tick).

    Invariant: Risk reductions (`reduce_only=True` or `order_intent` in `{"REDUCE_ONLY", "HALT", "FLATTEN"}`)
    are NEVER blocked or throttled, even under stale telemetry, crisis box stress, or rank disagreement.
    """
    _assert_paper_shadow_only(live=live)
    sym = str(coin or "").strip().upper()
    if not sym:
        raise ValueError("coin must be a non-empty string")
    if side not in (1, -1):
        raise ValueError(f"side must be +1 or -1, got {side!r}")
    qty_req = _to_strict_decimal(target_qty, "target_qty", allow_zero=False, allow_negative=False)
    exp_carry = _to_strict_decimal(expected_carry_bp, "expected_carry_bp", allow_negative=True)
    risk_red = _is_risk_reduction(reduce_only, order_intent)

    b_dec = _to_strict_decimal(bid, "bid", allow_zero=False, allow_negative=False)
    a_dec = _to_strict_decimal(ask, "ask", allow_zero=False, allow_negative=False)
    if b_dec >= a_dec:
        raise ValueError(f"Crossed quote rejected: bid={b_dec} >= ask={a_dec}")
    with localcontext(_FUSION_CTX):
        mid_dec = ((b_dec + a_dec) / _D2).quantize(_Q6, rounding=ROUND_HALF_EVEN)
        alo_px = passive_limit_price_decimal(side, b_dec, a_dec)
        maker_rt_bp = (_D2 * _to_strict_decimal(cfg.maker_fee_bp, "maker_fee_bp", allow_negative=False)).quantize(
            _Q4, rounding=ROUND_HALF_EVEN
        )
        taker_rt_bp = (_D2 * _to_strict_decimal(cfg.taker_fee_bp, "taker_fee_bp", allow_negative=False)).quantize(
            _Q4, rounding=ROUND_HALF_EVEN
        )
        alo_fee_savings_rt_bp = (taker_rt_bp - maker_rt_bp).quantize(_Q4, rounding=ROUND_HALF_EVEN)

    # 1. Binance cross-venue funding rank signal
    rank_dec: Optional[Decimal] = None
    if binance_rank_score is not None:
        rank_dec = _to_strict_decimal(binance_rank_score, "binance_rank_score", allow_negative=True)
        if rank_dec < Decimal("-1") or rank_dec > _D1:
            raise ValueError(f"binance_rank_score must lie in [-1, 1], got {rank_dec}")
    elif binance_funding_rates is not None:
        ranked = rank_binance_cross_venue_carry_causal([binance_funding_rates], live=False)
        if sym in ranked["latest_ranks"]:
            rank_dec = Decimal(ranked["latest_ranks"][sym])

    rank_aligned = True if rank_dec is None else ((side > 0 and rank_dec > _D0) or (side < 0 and rank_dec < _D0))

    # 2. 4x ATR(20) stop + BTC-MA200 + R2 box-stress regime throttle
    stop_regime = compute_atr4x_stop_and_regime_throttle(
        entry_px=mid_dec,
        side=side,
        btc_close=btc_close,
        btc_ma200=btc_ma200,
        atr20=atr20,
        box_spread_over_tbill_bp=box_spread_over_tbill_bp,
        telemetry_ts_ms=telemetry_ts_ms,
        now_ms=now_ms,
        max_age_ms=max_age_ms,
        reduce_only=risk_red,
        order_intent=order_intent,
        live=False,
    )

    # 3. HL ALO post-only maker-first gating (never blocks risk reductions!)
    reject_reasons: List[str] = []
    if risk_red:
        allowed = True
        effective_qty = qty_req
        tif = "Ioc"
        post_only = False
        limit_px = a_dec if side > 0 else b_dec
        action = f"ALLOW_{str(order_intent or 'REDUCE_ONLY').strip().upper()}"
    else:
        if not stop_regime["telemetry_fresh"]:
            reject_reasons.append(stop_regime["clock_status"])
        if not stop_regime["allowed"]:
            reject_reasons.append(f"REGIME_BLOCKED:{stop_regime['regime']}")
        if not rank_aligned:
            reject_reasons.append("BINANCE_FUNDING_RANK_DISAGREES")
        if exp_carry <= maker_rt_bp:
            reject_reasons.append("CARRY_BELOW_ALO_MAKER_RT_FEE")

        allowed = len(reject_reasons) == 0
        mult_dec = Decimal(stop_regime["effective_throttle_mult"])
        with localcontext(_FUSION_CTX):
            effective_qty = (qty_req * mult_dec).quantize(_Q8, rounding=ROUND_HALF_EVEN) if allowed else _D0
        tif = "Alo"
        post_only = True
        limit_px = alo_px
        action = "POST_ALO_MAKER_ENTRY" if allowed else "BLOCKED_ENTRY"

    payload: Dict[str, Any] = {
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "coin": sym,
        "side": int(side),
        "order_intent": str(order_intent or "ENTRY").strip().upper(),
        "reduce_only": bool(risk_red),
        "allowed": bool(allowed),
        "action": action,
        "tif": tif,
        "post_only": bool(post_only),
        "requested_qty": _dec_str(qty_req),
        "effective_qty": _dec_str(effective_qty),
        "limit_px": _dec_str(limit_px),
        "arrival_mid": _dec_str(mid_dec),
        "alo_post_only_px": _dec_str(alo_px),
        "maker_rt_fee_bp": _dec_str(maker_rt_bp),
        "taker_rt_fee_bp": _dec_str(taker_rt_bp),
        "alo_fee_savings_rt_bp": _dec_str(alo_fee_savings_rt_bp),
        "expected_carry_bp": _dec_str(exp_carry),
        "binance_rank_score": None if rank_dec is None else _dec_str(rank_dec),
        "binance_rank_aligned": bool(rank_aligned),
        "stop_width_pct": stop_regime["stop_width_pct"],
        "stop_px": stop_regime["stop_px"],
        "regime": stop_regime["regime"],
        "throttle_mult": stop_regime["effective_throttle_mult"],
        "reject_reasons": reject_reasons,
    }
    payload["snapshot_sha256"] = _canonical_sha256(payload)
    return payload

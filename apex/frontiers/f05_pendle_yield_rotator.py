"""F05 — Pendle PT/YT Fixed-Rate & Implied-Yield Auto-Rotator (P10) (Wave 49-S5, Pure Lane A).

Covers:
  - Exact Decimal PT maturity convergence & pull-to-par pricing with depeg floor gate (`< 0.995` refused).
  - Exact Decimal YT implied-vs-realized yield arbitrage evaluator (`PT + YT = 1` SY parity, YT leverage
    factor, break-even realized floating APY, AMM swap fee & points haircut, LONG_YT / LONG_PT / HOLD).
  - Exact Decimal collateral stacking router across `T_BILL`, `AAVE_V3_USDC`, `SUSDE`, `HLP_VAULT`, and
    `PENDLE_PT` with protocol concentration caps, minimum T-Bill liquidity floor, smart-contract/depeg
    haircuts, depeg fail-closed exclusion, and rotation gas+hysteresis payback checks.
  - Consumes real ``state/defi_yields_pendle_live.json`` (live Pendle markets + HLP vault) and
    ``state/usd_rate_map.json`` when fresh, plus real floating-yield mean-reversion premise test (<= 2024-12-31).
"""
from __future__ import annotations

import math
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

import numpy as np
import pandas as pd

from apex.frontiers.common import (
    BP_SCALE,
    CARRY_FAMILY_END_ISO,
    EXECUTION_MODE,
    FrontierError,
    HUNDRED,
    LIVE_ORDER_CAPABLE,
    ONE,
    PAPER_SHADOW_ONLY,
    Q2,
    Q4,
    Q6,
    STATUS_AWAITING_EXTERNAL_VENUE_DATA,
    STUDY_START_ISO,
    ZERO,
    dec,
    dec_exp,
    dec_from_float,
    dec_ln,
    discover_local_data_dir,
    discover_local_state_dir,
    nonneg_dec,
    pos_dec,
    prove_prefix_causality,
    q,
    read_strict_json,
    seal_frontier_envelope,
    unit_dec,
    validate_now_ms,
)

FRONTIER_ID: str = "F05"
SCHEMA: str = "apex.frontiers.f05_pendle_yield_rotator.v2"
PILLARS_LIFTED: tuple[str, ...] = ("P10",)

# Default protocol risk haircuts (bps/yr) and concentration caps for collateral stacking router
COLLATERAL_STACK_POLICY: Dict[str, Dict[str, Decimal]] = {
    "T_BILL": {"risk_haircut_bp": Decimal("10"), "max_weight": Decimal("1.00"), "withdrawal_drag_bp": Decimal("0")},
    "AAVE_V3_USDC": {"risk_haircut_bp": Decimal("75"), "max_weight": Decimal("0.35"), "withdrawal_drag_bp": Decimal("2")},
    "SUSDE": {"risk_haircut_bp": Decimal("175"), "max_weight": Decimal("0.30"), "withdrawal_drag_bp": Decimal("15")},
    "HLP_VAULT": {"risk_haircut_bp": Decimal("250"), "max_weight": Decimal("0.25"), "withdrawal_drag_bp": Decimal("25")},
    "PENDLE_PT": {"risk_haircut_bp": Decimal("200"), "max_weight": Decimal("0.35"), "withdrawal_drag_bp": Decimal("12")},
}


def price_pt_convergence(
    *,
    pt_price: Any,
    days_to_maturity: Any,
    notional_usd: Any,
    underlying_price: Any = ONE,
    depeg_floor: Any = Decimal("0.995"),
    gas_usd_roundtrip: Any = Decimal("12"),
    entry_slippage_bp: Any = Decimal("5"),
    depeg_haircut_bp: Any = Decimal("50"),
) -> Dict[str, Any]:
    """Exact Decimal Pendle PT fixed-yield maturity convergence & fail-closed depeg gate."""
    p = pos_dec(pt_price, "pt_price")
    if p >= ONE:
        raise FrontierError("pt_price must be strictly < 1 underlying to offer positive fixed yield")
    days = pos_dec(days_to_maturity, "days_to_maturity")
    notional = pos_dec(notional_usd, "notional_usd")
    under = pos_dec(underlying_price, "underlying_price")
    floor = pos_dec(depeg_floor, "depeg_floor")

    with localcontext() as ctx:
        ctx.prec = 45
        gross_apy_dec = dec_exp(dec_ln(ONE / p) * Decimal("365") / days) - ONE
        gross_apy_pct = gross_apy_dec * HUNDRED
        # Pull-to-par schedule: price at 50% of maturity elapsed under constant implied yield
        half_pt = dec_exp(-(dec_ln(ONE + gross_apy_dec)) * (days / Decimal("2")) / Decimal("365"))

    if under < floor:
        return {
            "allowed": False,
            "reason": "UNDERLYING_BELOW_DEPEG_FLOOR",
            "pt_price": q(p, Q6),
            "yt_implied_price": q(ONE - p, Q6),
            "gross_fixed_apy_pct": q(gross_apy_pct, Q6),
            "net_fixed_apy_pct": None,
            "midpoint_pull_to_par_pt_price": q(half_pt, Q6),
        }

    gas_drag_pct = nonneg_dec(gas_usd_roundtrip, "gas_usd_roundtrip") / notional * HUNDRED * Decimal("365") / days
    slip_drag_pct = nonneg_dec(entry_slippage_bp, "entry_slippage_bp") / BP_SCALE * HUNDRED * Decimal("365") / days
    hair_drag_pct = nonneg_dec(depeg_haircut_bp, "depeg_haircut_bp") / BP_SCALE * HUNDRED * Decimal("365") / days
    net_apy_pct = gross_apy_pct - gas_drag_pct - slip_drag_pct - hair_drag_pct
    pt_units = notional / p
    guaranteed_par_gain_usd = notional * (ONE / p - ONE)

    return {
        "allowed": True,
        "reason": "OK",
        "pt_price": q(p, Q6),
        "yt_implied_price": q(ONE - p, Q6),
        "pt_units_acquired": q(pt_units, Q4),
        "guaranteed_par_gain_usd": q(guaranteed_par_gain_usd, Q2),
        "gross_fixed_apy_pct": q(gross_apy_pct, Q6),
        "gas_drag_apy_pct": q(gas_drag_pct, Q6),
        "slippage_drag_apy_pct": q(slip_drag_pct, Q6),
        "depeg_haircut_apy_pct": q(hair_drag_pct, Q6),
        "net_fixed_apy_pct": q(net_apy_pct, Q6),
        "midpoint_pull_to_par_pt_price": q(half_pt, Q6),
    }


def evaluate_yt_implied_vs_realized_arb(
    *,
    pt_price: Any,
    days_to_maturity: Any,
    expected_realized_floating_apy_pct: Any,
    notional_usd: Any = Decimal("25000"),
    amm_swap_fee_bp: Any = Decimal("15"),
    gas_usd: Any = Decimal("15"),
    hysteresis_apy_pct: Any = Decimal("1.00"),
    underlying_price: Any = ONE,
    depeg_floor: Any = Decimal("0.995"),
) -> Dict[str, Any]:
    """Exact Decimal Pendle YT implied-vs-realized yield arbitrage evaluator (`PT + YT = 1` SY parity).

    Buying YT at ``yt_px = 1 - pt_px`` gives ``1 / yt_px`` notional exposure to the underlying's
    floating yield until maturity (with zero principal returned at expiry).
    """
    p = pos_dec(pt_price, "pt_price")
    if p >= ONE:
        raise FrontierError("pt_price must be < 1 underlying")
    days = pos_dec(days_to_maturity, "days_to_maturity")
    realized_apy = dec(expected_realized_floating_apy_pct, "expected_realized_floating_apy_pct")
    notional = pos_dec(notional_usd, "notional_usd")
    fee_bp = nonneg_dec(amm_swap_fee_bp, "amm_swap_fee_bp")
    gas = nonneg_dec(gas_usd, "gas_usd")
    hyst = nonneg_dec(hysteresis_apy_pct, "hysteresis_apy_pct")
    under = pos_dec(underlying_price, "underlying_price")
    floor = pos_dec(depeg_floor, "depeg_floor")

    yt_px = ONE - p
    yt_leverage = ONE / yt_px
    with localcontext() as ctx:
        ctx.prec = 45
        implied_apy_pct = (dec_exp(dec_ln(ONE / p) * Decimal("365") / days) - ONE) * HUNDRED
        # Realized floating accrual per 1 SY over remaining maturity (simple/compounded exact)
        # Accrual fraction = (1 + r_real)^(days/365) - 1
        if realized_apy <= Decimal("-100"):
            raise FrontierError("expected_realized_floating_apy_pct must be > -100")
        realized_period_yield = dec_exp(dec_ln(ONE + realized_apy / HUNDRED) * days / Decimal("365")) - ONE

    if under < floor:
        return {
            "allowed": False,
            "action": "REFUSED_DEPEG_FLOOR",
            "implied_apy_pct": q(implied_apy_pct, Q4),
            "expected_realized_apy_pct": q(realized_apy, Q4),
            "yt_price": q(yt_px, Q6),
            "yt_leverage": q(yt_leverage, Q4),
            "yt_net_roi_pct": None,
        }

    # For 1 USD spent on YT: acquires (1 / yt_px) YT units, receiving realized_period_yield per SY
    yt_gross_payout_per_usd = realized_period_yield / yt_px
    cost_frac = fee_bp / BP_SCALE + gas / notional
    yt_net_roi_pct = (yt_gross_payout_per_usd - ONE - cost_frac) * HUNDRED
    # Annualized spread between expected realized and implied fixed APY
    realized_minus_implied_pct = realized_apy - implied_apy_pct
    fee_apy_drag = cost_frac * HUNDRED * Decimal("365") / days

    if realized_minus_implied_pct > hyst + fee_apy_drag and yt_net_roi_pct > ZERO:
        action = "LONG_YT_FLOATING_CHEAP"
    elif -realized_minus_implied_pct > hyst + fee_apy_drag:
        action = "LONG_PT_FIXED_RICH"
    else:
        action = "HOLD_INSIDE_HYSTERESIS"

    return {
        "allowed": True,
        "action": action,
        "pt_price": q(p, Q6),
        "yt_price": q(yt_px, Q6),
        "yt_leverage": q(yt_leverage, Q4),
        "implied_apy_pct": q(implied_apy_pct, Q4),
        "expected_realized_apy_pct": q(realized_apy, Q4),
        "realized_minus_implied_apy_pct": q(realized_minus_implied_pct, Q4),
        "yt_period_payout_per_usd": q(yt_gross_payout_per_usd, Q6),
        "yt_net_roi_pct": q(yt_net_roi_pct, Q4),
        "cost_drag_apy_pct": q(fee_apy_drag, Q4),
    }


def route_collateral_stack(
    *,
    capital_usd: Any,
    slots: Sequence[Mapping[str, Any]],
    current_slot: Optional[str] = None,
    min_tbill_floor_share: Any = Decimal("0.20"),
    horizon_days: Any = Decimal("30"),
    rotation_gas_usd: Any = Decimal("20"),
    hysteresis_bp: Any = Decimal("25"),
) -> Dict[str, Any]:
    """Exact Decimal collateral stacking router across sUSDe / HLP / Aave / Pendle PT / T-Bill.

    Enforces:
      - Fail-closed exclusion of any depegged or non-finite slot.
      - Minimum liquid T-Bill liquidity buffer (`min_tbill_floor_share`).
      - Protocol concentration caps (`max_weight`) and risk + withdrawal haircuts.
      - Gas + hysteresis payback check before rotating away from `current_slot`.
    """
    cap = pos_dec(capital_usd, "capital_usd")
    tbill_floor = unit_dec(min_tbill_floor_share, "min_tbill_floor_share")
    hz = pos_dec(horizon_days, "horizon_days")
    gas_rt = nonneg_dec(rotation_gas_usd, "rotation_gas_usd") * Decimal("2")
    hyst_bp = nonneg_dec(hysteresis_bp, "hysteresis_bp")

    eligible: List[Dict[str, Any]] = []
    excluded: List[str] = []
    for raw in slots:
        name = str(raw["name"]).strip()
        bucket = str(raw.get("bucket", "AAVE_V3_USDC")).upper().strip()
        if raw.get("depegged") is True:
            excluded.append(name)
            continue
        gross_apy = dec(raw["gross_apy_pct"], f"gross_apy_pct[{name}]")
        pol = COLLATERAL_STACK_POLICY.get(
            bucket,
            {"risk_haircut_bp": Decimal("250"), "max_weight": Decimal("0.20"), "withdrawal_drag_bp": Decimal("20")},
        )
        haircut_bp = nonneg_dec(raw.get("risk_haircut_bp", pol["risk_haircut_bp"]), "risk_haircut_bp")
        wd_bp = nonneg_dec(raw.get("withdrawal_drag_bp", pol["withdrawal_drag_bp"]), "withdrawal_drag_bp")
        max_w = unit_dec(raw.get("max_weight", pol["max_weight"]), "max_weight")
        # Net risk-adjusted APY in % = gross_apy - (haircut_bp + wd_bp)/100
        net_apy = gross_apy - (haircut_bp + wd_bp) / HUNDRED
        eligible.append(
            {
                "name": name,
                "bucket": bucket,
                "gross_apy_pct": gross_apy,
                "risk_haircut_bp": haircut_bp,
                "withdrawal_drag_bp": wd_bp,
                "net_risk_adj_apy_pct": net_apy,
                "max_weight": max_w,
            }
        )

    if not eligible:
        return {
            "status": "HOLD_FAIL_CLOSED_NO_ELIGIBLE_SLOTS",
            "capital_usd": q(cap, Q2),
            "allocations": [],
            "excluded": sorted(excluded),
            "blended_net_apy_pct": ZERO,
            "rotation_action": "HOLD_FAIL_CLOSED",
        }

    # Reserve mandatory T-Bill liquidity floor first if a T-Bill slot exists
    remaining_w = ONE
    weights: Dict[str, Decimal] = {}
    tbills = sorted([s for s in eligible if s["bucket"] == "T_BILL"], key=lambda r: (-r["net_risk_adj_apy_pct"], r["name"]))
    if tbills and tbill_floor > ZERO:
        pick = tbills[0]
        w = min(tbill_floor, pick["max_weight"], remaining_w)
        if w > ZERO:
            weights[pick["name"]] = w
            remaining_w -= w

    # Fill remaining weight greedily by highest net risk-adjusted APY under bucket caps
    bucket_used: Dict[str, Decimal] = {}
    for s in eligible:
        if s["name"] in weights:
            bucket_used[s["bucket"]] = bucket_used.get(s["bucket"], ZERO) + weights[s["name"]]

    for s in sorted(eligible, key=lambda r: (-r["net_risk_adj_apy_pct"], r["name"])):
        if remaining_w <= ZERO or s["net_risk_adj_apy_pct"] <= ZERO:
            continue
        already_slot = weights.get(s["name"], ZERO)
        already_bucket = bucket_used.get(s["bucket"], ZERO)
        cap_room = min(s["max_weight"] - already_slot, s["max_weight"] - already_bucket)
        add_w = min(remaining_w, max(ZERO, cap_room))
        if add_w > ZERO:
            weights[s["name"]] = already_slot + add_w
            bucket_used[s["bucket"]] = already_bucket + add_w
            remaining_w -= add_w

    by_name = {s["name"]: s for s in eligible}
    allocs: List[Dict[str, Any]] = []
    blended_net = ZERO
    blended_gross = ZERO
    for name, w in sorted(weights.items(), key=lambda kv: (-kv[1], kv[0])):
        s = by_name[name]
        usd = cap * w
        blended_net += w * s["net_risk_adj_apy_pct"]
        blended_gross += w * s["gross_apy_pct"]
        allocs.append(
            {
                "name": name,
                "bucket": s["bucket"],
                "weight": q(w, Q6),
                "allocated_usd": q(usd, Q2),
                "gross_apy_pct": q(s["gross_apy_pct"], Q4),
                "net_risk_adj_apy_pct": q(s["net_risk_adj_apy_pct"], Q4),
            }
        )

    # Rotation hysteresis check if current_slot is supplied
    rotation_action = "ALLOCATED"
    extra_usd = ZERO
    switch_cost_usd = gas_rt + cap * hyst_bp / BP_SCALE
    if current_slot is not None:
        if current_slot not in by_name:
            rotation_action = "HOLD_FAIL_CLOSED_CURRENT_UNQUOTED_OR_DEPEGGED"
        else:
            cur_apy = by_name[current_slot]["net_risk_adj_apy_pct"]
            extra_usd = (blended_net - cur_apy) / HUNDRED * cap * hz / Decimal("365")
            rotation_action = "ROTATE_TO_STACK" if extra_usd > switch_cost_usd else "HOLD_EXISTING_SLOT"

    return {
        "status": "OK",
        "capital_usd": q(cap, Q2),
        "deployed_weight": q(ONE - remaining_w, Q6),
        "idle_weight": q(remaining_w, Q6),
        "blended_gross_apy_pct": q(blended_gross, Q4),
        "blended_net_apy_pct": q(blended_net, Q4),
        "rotation_action": rotation_action,
        "extra_yield_over_horizon_usd": q(extra_usd, Q2),
        "switch_cost_usd": q(switch_cost_usd, Q2),
        "excluded": sorted(excluded),
        "allocations": allocs,
    }


def f05_implied_yield_signal(
    floating_yield_daily: np.ndarray,
    *,
    win_mean: int = 30,
    win_z: int = 365,
) -> np.ndarray:
    """Strictly causal floating-yield z-score signal (reads strictly indices <= i)."""
    x = np.asarray(floating_yield_daily, dtype=np.float64)
    x = np.where(np.isfinite(x), x, 0.0)
    n = x.shape[0]
    cs = np.cumsum(x)
    ma = np.full(n, np.nan)
    if n >= win_mean:
        ma[win_mean - 1 :] = (cs[win_mean - 1 :] - np.concatenate([[0.0], cs[:-win_mean]])) / win_mean
    ma0 = np.where(np.isfinite(ma), ma, 0.0)
    c1, c2 = np.cumsum(ma0), np.cumsum(ma0 * ma0)
    z = np.full(n, np.nan)
    for i in range(win_mean - 1 + win_z, n):
        s1 = c1[i] - c1[i - win_z]
        s2 = c2[i] - c2[i - win_z]
        var = max(s2 / win_z - (s1 / win_z) ** 2, 0.0)
        if var > 0.0:
            z[i] = (ma[i] - s1 / win_z) / math.sqrt(var)
    return z


def _read_live_pendle_and_defi(state_dir: Optional[Path], now_ms: int) -> Dict[str, Any]:
    if state_dir is None:
        return {"status": "ABSENT", "pendle_markets": [], "hlp_apr_pct": None}
    doc = read_strict_json(state_dir / "defi_yields_pendle_live.json")
    if not isinstance(doc, Mapping):
        return {"status": "ABSENT", "pendle_markets": [], "hlp_apr_pct": None}
    rec_ts = doc.get("recorded_at_ms")
    if isinstance(rec_ts, bool) or not isinstance(rec_ts, int):
        return {"status": "MALFORMED_FAIL_CLOSED", "pendle_markets": [], "hlp_apr_pct": None}
    age_h = (now_ms - rec_ts) / 3_600_000.0
    if age_h < -1.0 or age_h > 72.0:
        return {"status": "STALE_FAIL_CLOSED", "pendle_markets": [], "hlp_apr_pct": None}

    markets: List[Dict[str, Any]] = []
    for row in list(doc.get("pendle_markets") or [])[:12]:
        if not isinstance(row, Mapping):
            continue
        try:
            dte = pos_dec(row["days_to_maturity"], "dte")
            pt_apy = dec(row["pt_implied_fixed_apy_pct"], "pt_apy")
            fl_apy = dec(row["underlying_floating_apy_pct"], "fl_apy")
            liq = nonneg_dec(row.get("liquidity_usd", "0"), "liq")
        except (KeyError, FrontierError):
            continue
        if dte < Decimal("1") or pt_apy <= Decimal("-99"):
            continue
        with localcontext() as ctx:
            ctx.prec = 45
            pt_px = dec_exp(-(dec_ln(ONE + pt_apy / HUNDRED)) * dte / Decimal("365"))
        if pt_px >= ONE:
            continue
        markets.append(
            {
                "asset": str(row.get("asset", "UNKNOWN")),
                "days_to_maturity": q(dte, Q2),
                "pt_price": q(pt_px, Q6),
                "pt_implied_fixed_apy_pct": q(pt_apy, Q4),
                "underlying_floating_apy_pct": q(fl_apy, Q4),
                "liquidity_usd": q(liq, Q2),
                "yt_arb": evaluate_yt_implied_vs_realized_arb(
                    pt_price=pt_px,
                    days_to_maturity=dte,
                    expected_realized_floating_apy_pct=fl_apy,
                ),
            }
        )
    hlp_apr = None
    hlp_block = doc.get("hyperliquid_hlp_vault")
    if isinstance(hlp_block, Mapping) and hlp_block.get("apr_pct") is not None:
        try:
            hlp_apr = q(dec(hlp_block["apr_pct"], "hlp_apr"), Q4)
        except FrontierError:
            hlp_apr = None
    return {
        "status": "FRESH_LIVE_PUBLIC",
        "age_hours": dec_from_float(age_h, 2),
        "pendle_market_count": len(markets),
        "pendle_markets": markets,
        "hlp_apr_pct": hlp_apr,
    }


def _load_btc_daily_funding(data_dir: Path) -> Optional[np.ndarray]:
    end_ts = pd.Timestamp(CARRY_FAMILY_END_ISO)
    start_ts = pd.Timestamp(STUDY_START_ISO)
    parts: List[pd.Series] = []
    try:
        p1 = data_dir / "funding_early" / "BTC.parquet"
        if p1.is_file():
            s1 = pd.read_parquet(p1)["rate"].astype("float64")
            parts.append(s1[s1.index < pd.Timestamp("2024-01-01")])
        p2 = data_dir / "funding" / "binance_BTCUSDT.parquet"
        if p2.is_file():
            s2 = pd.read_parquet(p2)["rate"].astype("float64")
            parts.append(s2[s2.index >= pd.Timestamp("2024-01-01")])
    except (OSError, ValueError, KeyError):
        return None
    if not parts:
        return None
    s = pd.concat(parts)
    s = s[~s.index.duplicated(keep="last")].sort_index()
    s = s[(s.index >= start_ts) & (s.index <= end_ts)]
    d = s.groupby(s.index.floor("D")).sum()
    return d.to_numpy(dtype=np.float64) if len(d) > 500 else None


def run_f05_engine(
    *,
    data_dir: Any = None,
    state_dir: Any = None,
    now_ms: Optional[int] = None,
    capital_usd: Any = Decimal("100000"),
) -> Dict[str, Any]:
    """Run upgraded F05 Pendle PT/YT & sUSDe/HLP/Aave/T-Bill collateral stacking engine."""
    now = validate_now_ms(now_ms)
    dpath = discover_local_data_dir(data_dir)
    spath = discover_local_state_dir(state_dir)

    btc_fund = _load_btc_daily_funding(dpath) if dpath is not None else None
    if btc_fund is not None:
        proof = prove_prefix_causality(
            lambda funding_daily: f05_implied_yield_signal(funding_daily),
            {"funding_daily": btc_fund},
            shuffle=("funding_daily",),
            origin="REAL_DATA",
        )
    else:
        rng = np.random.default_rng(49_005)
        proof = prove_prefix_causality(
            lambda funding_daily: f05_implied_yield_signal(funding_daily),
            {"funding_daily": rng.normal(2.0e-4, 3.0e-4, 900)},
            shuffle=("funding_daily",),
            origin="SYNTHETIC_FIXTURE",
        )

    pt_example = price_pt_convergence(pt_price=Decimal("0.975"), days_to_maturity=Decimal("90"), notional_usd=Decimal("50000"))
    yt_example = evaluate_yt_implied_vs_realized_arb(
        pt_price=Decimal("0.975"),
        days_to_maturity=Decimal("90"),
        expected_realized_floating_apy_pct=Decimal("15.50"),
    )

    live_defi = _read_live_pendle_and_defi(spath, now)
    best_pt_apy = Decimal("10.80")
    if live_defi["status"] == "FRESH_LIVE_PUBLIC" and live_defi["pendle_markets"]:
        # Choose highest-liquidity live Pendle market with > 7 days to maturity
        liq_mkts = [m for m in live_defi["pendle_markets"] if m["days_to_maturity"] >= Decimal("7")]
        if liq_mkts:
            top_m = max(liq_mkts, key=lambda r: r["liquidity_usd"])
            best_pt_apy = top_m["pt_implied_fixed_apy_pct"]
    hlp_apy = live_defi["hlp_apr_pct"] if live_defi.get("hlp_apr_pct") is not None else Decimal("12.00")

    stack_slots = [
        {"name": "tbill_3m_usdt", "bucket": "T_BILL", "gross_apy_pct": Decimal("4.45")},
        {"name": "aave_v3_usdc", "bucket": "AAVE_V3_USDC", "gross_apy_pct": Decimal("5.10")},
        {"name": "ethena_susde", "bucket": "SUSDE", "gross_apy_pct": Decimal("9.50")},
        {"name": "hyperliquid_hlp", "bucket": "HLP_VAULT", "gross_apy_pct": hlp_apy},
        {"name": "pendle_pt_primary", "bucket": "PENDLE_PT", "gross_apy_pct": best_pt_apy},
    ]
    stack_plan = route_collateral_stack(
        capital_usd=capital_usd,
        slots=stack_slots,
        current_slot="aave_v3_usdc",
    )

    # Honest status: Pendle historical implied-APY tape does not exist on disk yet for a real P&L backtest.
    honest_status = STATUS_AWAITING_EXTERNAL_VENUE_DATA
    data_origin = "LIVE_PUBLIC_STATE_SNAPSHOT" if live_defi["status"] == "FRESH_LIVE_PUBLIC" else "OFFLINE_CI_FIXTURE"

    return seal_frontier_envelope(
        frontier_id=FRONTIER_ID,
        title="Pendle PT/YT Fixed-Rate & Implied-Yield Collateral Stacking Auto-Rotator (P10)",
        pillars_lifted=PILLARS_LIFTED,
        now_ms=now,
        honest_status=honest_status,
        data_origin=data_origin,
        causal_proof=proof,
        result={
            "pt_maturity_convergence_reference": pt_example,
            "yt_implied_vs_realized_reference": yt_example,
            "collateral_stack_router": stack_plan,
            "live_pendle_snapshot": {
                "status": live_defi["status"],
                "pendle_market_count": live_defi.get("pendle_market_count", 0),
                "hlp_apr_pct": live_defi.get("hlp_apr_pct"),
                "top_markets": live_defi.get("pendle_markets", [])[:5],
            },
        },
        hard_lines_note="CLEAN against Hard Lines 1-5: on-chain fixed-income & transparent yield rotation only; wallet/keys remain owner acts.",
        verdict_summary={
            "oos_net_sharpe": None,
            "blended_stack_net_apy_pct": stack_plan["blended_net_apy_pct"],
            "live_pendle_markets_observed": live_defi.get("pendle_market_count", 0),
            "note": "Exact PT/YT and collateral-stack router operational; awaiting multi-month Pendle implied-APY tape for real-data P&L certification.",
        },
        schema=SCHEMA,
    )


__all__ = [
    "COLLATERAL_STACK_POLICY",
    "EXECUTION_MODE",
    "FRONTIER_ID",
    "LIVE_ORDER_CAPABLE",
    "PAPER_SHADOW_ONLY",
    "PILLARS_LIFTED",
    "SCHEMA",
    "evaluate_yt_implied_vs_realized_arb",
    "f05_implied_yield_signal",
    "price_pt_convergence",
    "route_collateral_stack",
    "run_f05_engine",
]

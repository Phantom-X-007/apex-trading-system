"""F01 — Portfolio-Margin Cross-Venue Capital Efficiency Engine (Wave 49-S5, Pure Lane A).

Upgrades F01 with:
  1. Exact Decimal collateral haircut & portfolio-margin table matrix across:
     OKX PM, Bybit UTA, Deribit PM, and Hyperliquid Unified (asset-level collateral
     haircuts, IM/MM factors, delta-offset credit, basis-shock reserve, stress floor).
  2. Optimal collateral allocation & liquidation-distance optimizer: maximizes net carry
     return-on-capital subject to per-venue concentration caps, liquidity participation
     caps, and a strict minimum liquidation-distance shock buffer (pct & bps).
  3. Cross-venue un-nettable leg proof (`pm_lift_multiplier = 1` across distinct venues).
  4. Real-lake funding selection backtest (strictly clipped <= 2024-12-31) with
     `prefix_sha256` causal proof + fresh `state/usd_rate_map.json` integration.
"""
from __future__ import annotations

import os
from decimal import Decimal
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
    REGISTRY_TRIALS,
    SEALED_FROM,
    STATUS_AWAITING_EXTERNAL_VENUE_DATA,
    STATUS_REAL_DATA_RECORDED_FAILURE,
    STATUS_REAL_DATA_VERIFIED,
    STUDY_START_ISO,
    ZERO,
    dec,
    dec_from_float,
    discover_local_data_dir,
    discover_local_state_dir,
    nonneg_dec,
    period_stats_decimal,
    pos_dec,
    prove_prefix_causality,
    q,
    read_strict_json,
    seal_frontier_envelope,
    unit_dec,
    validate_now_ms,
)

FRONTIER_ID: str = "F01"
SCHEMA: str = "apex.frontiers.f01_portfolio_margin.v2"
PILLARS_LIFTED: tuple[str, ...] = ("P10", "P03")

ISOLATED_LEVERAGE_CAP: Decimal = Decimal("5")

# Exact Decimal venue margin & asset haircut tables.
# Hyperliquid Unified comes from docs/GROUND_TRUTH.md §4 (65% spot LTV / 35% haircut, 5x perp cap).
# OKX PM, Bybit UTA, and Deribit PM carry explicit ASSUMED_PUBLIC_SCHEDULE provenance until recorded live.
VENUE_MARGIN_TABLES: Dict[str, Dict[str, Any]] = {
    "OKX_PM": {
        "mode": "PORTFOLIO_MARGIN",
        "param_source": "ASSUMED_PUBLIC_SCHEDULE_NOT_RECORDED",
        "perp_max_leverage": Decimal("10"),
        "base_im_rate": Decimal("0.04"),
        "base_mm_rate": Decimal("0.02"),
        "delta_netting_credit": Decimal("0.85"),
        "basis_shock_rate": Decimal("0.015"),
        "stress_floor_rate": Decimal("0.03"),
        "asset_haircuts": {
            "USDC": Decimal("0.00"),
            "USDT": Decimal("0.00"),
            "BTC": Decimal("0.05"),
            "ETH": Decimal("0.06"),
            "SOL": Decimal("0.15"),
            "STETH": Decimal("0.10"),
        },
    },
    "BYBIT_UTA": {
        "mode": "PORTFOLIO_MARGIN",
        "param_source": "ASSUMED_PUBLIC_SCHEDULE_NOT_RECORDED",
        "perp_max_leverage": Decimal("10"),
        "base_im_rate": Decimal("0.045"),
        "base_mm_rate": Decimal("0.0225"),
        "delta_netting_credit": Decimal("0.82"),
        "basis_shock_rate": Decimal("0.015"),
        "stress_floor_rate": Decimal("0.03"),
        "asset_haircuts": {
            "USDC": Decimal("0.00"),
            "USDT": Decimal("0.00"),
            "BTC": Decimal("0.05"),
            "ETH": Decimal("0.05"),
            "SOL": Decimal("0.18"),
            "STETH": Decimal("0.12"),
        },
    },
    "DERIBIT_PM": {
        "mode": "PORTFOLIO_MARGIN",
        "param_source": "ASSUMED_PUBLIC_SCHEDULE_NOT_RECORDED",
        "perp_max_leverage": Decimal("10"),
        "base_im_rate": Decimal("0.035"),
        "base_mm_rate": Decimal("0.0175"),
        "delta_netting_credit": Decimal("0.90"),
        "basis_shock_rate": Decimal("0.010"),
        "stress_floor_rate": Decimal("0.02"),
        "asset_haircuts": {
            "USDC": Decimal("0.00"),
            "USDT": Decimal("0.02"),
            "BTC": Decimal("0.04"),
            "ETH": Decimal("0.05"),
            "SOL": Decimal("0.20"),
            "STETH": Decimal("0.08"),
        },
    },
    "HYPERLIQUID_UNIFIED": {
        "mode": "UNIFIED_MARGIN",
        "param_source": "REPO_GROUND_TRUTH_SECTION_4",
        "perp_max_leverage": Decimal("5"),
        "base_im_rate": Decimal("0.06"),
        "base_mm_rate": Decimal("0.03"),
        "delta_netting_credit": Decimal("0.75"),
        "basis_shock_rate": Decimal("0.020"),
        "stress_floor_rate": Decimal("0.05"),
        "asset_haircuts": {
            "USDC": Decimal("0.00"),
            "USDT": Decimal("0.05"),
            "BTC": Decimal("0.35"),  # 65% spot collateral LTV per GROUND_TRUTH §4
            "ETH": Decimal("0.35"),
            "SOL": Decimal("0.45"),
            "HYPE": Decimal("0.50"),
        },
    },
}

_VENUE_ALIAS: Dict[str, str] = {
    "okx": "OKX_PM",
    "okx_pm": "OKX_PM",
    "bybit": "BYBIT_UTA",
    "bybit_uta": "BYBIT_UTA",
    "deribit": "DERIBIT_PM",
    "deribit_pm": "DERIBIT_PM",
    "hyperliquid": "HYPERLIQUID_UNIFIED",
    "hl": "HYPERLIQUID_UNIFIED",
    "hyperliquid_unified": "HYPERLIQUID_UNIFIED",
}


def resolve_venue_profile(venue: str) -> str:
    key = str(venue).strip().lower()
    if key in _VENUE_ALIAS:
        return _VENUE_ALIAS[key]
    raise FrontierError(f"unsupported F01 venue profile: {venue!r}")


def compute_haircut_and_margin_matrix(
    collateral_assets: Sequence[str] = ("USDC", "BTC", "ETH", "SOL"),
) -> Dict[str, Any]:
    """Exact Decimal haircut & portfolio-margin efficiency matrix across OKX PM / Bybit UTA / Deribit PM / HL Unified."""
    matrix: Dict[str, Any] = {}
    for vkey, cfg in sorted(VENUE_MARGIN_TABLES.items()):
        lev = min(cfg["perp_max_leverage"], ISOLATED_LEVERAGE_CAP)
        iso_cap_rate = ONE + ONE / lev
        stress_im = max(cfg["basis_shock_rate"], cfg["stress_floor_rate"])
        netted_perp_im = max(stress_im, cfg["base_im_rate"] * (ONE - cfg["delta_netting_credit"]))
        netted_perp_mm = max(cfg["base_mm_rate"] * (ONE - cfg["delta_netting_credit"]), cfg["basis_shock_rate"] / Decimal("2"))
        assets_out: Dict[str, Dict[str, Decimal]] = {}
        for asset in collateral_assets:
            sym = str(asset).upper().strip()
            haircut = cfg["asset_haircuts"].get(sym, Decimal("0.50"))
            ltv = ONE - haircut
            pm_cap_rate = ONE + max(ZERO, netted_perp_im - ltv)
            eff_mult = iso_cap_rate / pm_cap_rate
            headroom = max(ZERO, ltv - netted_perp_im)
            # Distance to liquidation for 1 unit of spot-long + perp-short delta-neutral notional:
            # liquidation occurs if adverse basis shock erodes (ltv - netted_perp_mm)
            liq_buffer_rate = max(ZERO, ltv - netted_perp_mm)
            assets_out[sym] = {
                "haircut_rate": q(haircut, Q4),
                "collateral_ltv": q(ltv, Q4),
                "isolated_capital_rate": q(iso_cap_rate, Q6),
                "pm_capital_rate": q(pm_cap_rate, Q6),
                "efficiency_multiplier": q(eff_mult, Q6),
                "netted_im_rate": q(netted_perp_im, Q6),
                "netted_mm_rate": q(netted_perp_mm, Q6),
                "free_margin_headroom_rate": q(headroom, Q6),
                "basis_liq_buffer_rate": q(liq_buffer_rate, Q6),
            }
        matrix[vkey] = {
            "mode": cfg["mode"],
            "param_source": cfg["param_source"],
            "perp_max_leverage": cfg["perp_max_leverage"],
            "delta_netting_credit": cfg["delta_netting_credit"],
            "assets": assets_out,
        }
    return matrix


def compute_liquidation_distance(
    *,
    collateral_usd: Any,
    collateral_asset: str,
    venue: str,
    spot_long_notional_usd: Any,
    perp_short_notional_usd: Any,
    portfolio_margin: bool = True,
) -> Dict[str, Decimal]:
    """Exact Decimal liquidation distance & margin health for a venue leg (spot long + perp short)."""
    vkey = resolve_venue_profile(venue)
    cfg = VENUE_MARGIN_TABLES[vkey]
    coll = nonneg_dec(collateral_usd, "collateral_usd")
    spot_n = nonneg_dec(spot_long_notional_usd, "spot_long_notional_usd")
    perp_n = nonneg_dec(perp_short_notional_usd, "perp_short_notional_usd")
    asset = str(collateral_asset).upper().strip()
    haircut = cfg["asset_haircuts"].get(asset, Decimal("0.50"))
    ltv = ONE - haircut
    effective_collateral = coll * ltv

    net_delta = abs(spot_n - perp_n)
    matched_dn = min(spot_n, perp_n)
    gross = spot_n + perp_n
    if portfolio_margin:
        mm_matched = matched_dn * max(cfg["base_mm_rate"] * (ONE - cfg["delta_netting_credit"]), cfg["basis_shock_rate"] / Decimal("2"))
        mm_unhedged = net_delta * cfg["base_mm_rate"]
        im_matched = matched_dn * max(cfg["basis_shock_rate"], cfg["stress_floor_rate"])
        im_unhedged = net_delta * cfg["base_im_rate"]
        maint_margin = mm_matched + mm_unhedged
        init_margin = im_matched + im_unhedged
    else:
        maint_margin = perp_n * cfg["base_mm_rate"]
        init_margin = perp_n * (ONE / min(cfg["perp_max_leverage"], ISOLATED_LEVERAGE_CAP))

    excess_over_mm = effective_collateral - maint_margin
    denom = max(perp_n, ONE) if perp_n > ZERO else max(gross, ONE)
    # Shock to the unhedged / basis exposure required to wipe out excess_over_mm
    liq_dist_pct = (excess_over_mm / denom * HUNDRED) if denom > ZERO else ZERO
    margin_ratio = (maint_margin / effective_collateral) if effective_collateral > ZERO else Decimal("999")
    return {
        "effective_collateral_usd": q(effective_collateral, Q2),
        "initial_margin_usd": q(init_margin, Q2),
        "maintenance_margin_usd": q(maint_margin, Q2),
        "excess_margin_usd": q(excess_over_mm, Q2),
        "maintenance_margin_ratio": q(margin_ratio, Q6),
        "liquidation_distance_pct": q(liq_dist_pct, Q4),
        "liquidation_distance_bps": q(liq_dist_pct * HUNDRED, Q2),
        "healthy": bool(excess_over_mm > ZERO and effective_collateral >= init_margin),
    }


def cross_venue_unnettable_pair(
    funding_long_apr_pct: Any,
    funding_short_apr_pct: Any,
    *,
    long_leverage: Any = 5,
    short_leverage: Any = 5,
    rebalance_bp: Any = 2,
    rebalances_per_year: Any = 12,
) -> Dict[str, Decimal]:
    """Cross-venue perp long vs perp short: venues never net each other (`pm_lift_multiplier = 1`)."""
    fl = dec(funding_long_apr_pct, "funding_long_apr_pct")
    fs = dec(funding_short_apr_pct, "funding_short_apr_pct")
    la = pos_dec(long_leverage, "long_leverage")
    sh = pos_dec(short_leverage, "short_leverage")
    drag_pct = nonneg_dec(rebalance_bp, "rebalance_bp") * nonneg_dec(rebalances_per_year, "rebalances_per_year") / HUNDRED
    net_apr = fs - fl - drag_pct
    cap_rate = ONE / la + ONE / sh
    return {
        "gross_differential_apr_pct": q(fs - fl, Q6),
        "drag_apr_pct": q(drag_pct, Q6),
        "net_apr_pct": q(net_apr, Q6),
        "capital_rate": q(cap_rate, Q6),
        "return_on_capital_pct": q(net_apr / cap_rate, Q6),
        "pm_lift_multiplier": ONE,
    }


def optimize_collateral_and_liquidation_distance(
    capital_usd: Any,
    opportunities: Sequence[Mapping[str, Any]],
    *,
    portfolio_margin: bool = True,
    target_min_liq_distance_pct: Any = Decimal("25"),
    max_venue_share: Any = Decimal("0.40"),
    liquidity_participation: Any = Decimal("0.02"),
    rebalance_bp: Any = Decimal("2"),
    rebalances_per_year: Any = Decimal("12"),
) -> Dict[str, Any]:
    """Optimal exact-Decimal collateral allocator with hard liquidation-distance floor and venue caps.

    For each delta-neutral opportunity `(venue, instrument, collateral_asset, net_carry_apr_pct, liquidity_usd)`:
    computes the capital rate required to satisfy BOTH initial-margin requirements AND the
    `target_min_liq_distance_pct` shock buffer, ranks by risk-adjusted return on capital, and allocates
    deterministically under per-venue concentration and liquidity limits.
    """
    cap = pos_dec(capital_usd, "capital_usd")
    min_liq_pct = nonneg_dec(target_min_liq_distance_pct, "target_min_liq_distance_pct")
    vcap = unit_dec(max_venue_share, "max_venue_share")
    part = unit_dec(liquidity_participation, "liquidity_participation")
    if vcap == ZERO or part == ZERO:
        raise FrontierError("max_venue_share and liquidity_participation must be > 0")
    drag_pct = nonneg_dec(rebalance_bp, "rebalance_bp") * nonneg_dec(rebalances_per_year, "rebalances_per_year") / HUNDRED

    scored: List[Dict[str, Any]] = []
    for raw in opportunities:
        vkey = resolve_venue_profile(str(raw["venue"]))
        cfg = VENUE_MARGIN_TABLES[vkey]
        asset = str(raw.get("collateral_asset", "BTC")).upper().strip()
        haircut = cfg["asset_haircuts"].get(asset, Decimal("0.50"))
        ltv = ONE - haircut
        if ltv <= ZERO:
            continue
        net_apr = dec(raw["net_carry_apr_pct"], "net_carry_apr_pct") - drag_pct
        liq_usd = nonneg_dec(raw["liquidity_usd"], "liquidity_usd")
        lev = min(cfg["perp_max_leverage"], ISOLATED_LEVERAGE_CAP)
        iso_rate = ONE + ONE / lev

        if portfolio_margin:
            netted_im = max(cfg["basis_shock_rate"], cfg["stress_floor_rate"])
            netted_mm = max(cfg["base_mm_rate"] * (ONE - cfg["delta_netting_credit"]), cfg["basis_shock_rate"] / Decimal("2"))
            # Required collateral per 1 USD notional so (ltv * extra_coll + ltv * spot - netted_mm) >= min_liq_pct / 100
            liq_req_eff = netted_mm + min_liq_pct / HUNDRED
            # Spot leg itself supplies `ltv` effective collateral under PM; any shortfall needs USDC buffer (LTV=1)
            extra_usdc_buffer = max(ZERO, max(netted_im, liq_req_eff) - ltv)
            cap_rate = ONE + extra_usdc_buffer
        else:
            # Isolated: spot paid in full + perp margin at least max(1/lev, mm + min_liq_pct/100)
            perp_margin_req = max(ONE / lev, cfg["base_mm_rate"] + min_liq_pct / HUNDRED)
            cap_rate = ONE + perp_margin_req

        roc_pct = net_apr / cap_rate
        scored.append(
            {
                "venue": str(raw["venue"]).lower(),
                "venue_profile": vkey,
                "instrument": str(raw["instrument"]),
                "collateral_asset": asset,
                "net_apr_pct": net_apr,
                "liquidity_usd": liq_usd,
                "capital_rate": cap_rate,
                "iso_capital_rate": iso_rate,
                "roc_pct": roc_pct,
                "ltv": ltv,
            }
        )

    scored.sort(key=lambda r: (-r["roc_pct"], r["venue_profile"], r["instrument"]))
    remaining = cap
    used_by_venue: Dict[str, Decimal] = {}
    allocations: List[Dict[str, Any]] = []
    min_achieved_liq: Optional[Decimal] = None

    for row in scored:
        if row["net_apr_pct"] <= ZERO or remaining <= ZERO:
            continue
        venue_room = max(ZERO, vcap * cap - used_by_venue.get(row["venue_profile"], ZERO))
        notional = min(
            row["liquidity_usd"] * part,
            remaining / row["capital_rate"],
            venue_room / row["capital_rate"],
        )
        if notional <= ZERO:
            continue
        cap_used = notional * row["capital_rate"]
        remaining -= cap_used
        used_by_venue[row["venue_profile"]] = used_by_venue.get(row["venue_profile"], ZERO) + cap_used
        # Spot collateral is `notional` of asset + `(cap_used - notional)` of USDC (LTV=1.0)
        usdc_extra = max(ZERO, cap_used - notional)
        cfg = VENUE_MARGIN_TABLES[row["venue_profile"]]
        eff_coll = notional * row["ltv"] + usdc_extra
        mm = (
            notional * max(cfg["base_mm_rate"] * (ONE - cfg["delta_netting_credit"]), cfg["basis_shock_rate"] / Decimal("2"))
            if portfolio_margin
            else notional * cfg["base_mm_rate"]
        )
        # Under isolated, spot does not back perp margin; only usdc_extra backs perp margin
        perp_eff_coll = eff_coll if portfolio_margin else usdc_extra
        liq_dist_pct = (perp_eff_coll - mm) / notional * HUNDRED
        if min_achieved_liq is None or liq_dist_pct < min_achieved_liq:
            min_achieved_liq = liq_dist_pct

        carry_usd = notional * row["net_apr_pct"] / HUNDRED
        allocations.append(
            {
                "venue": row["venue"],
                "venue_profile": row["venue_profile"],
                "instrument": row["instrument"],
                "collateral_asset": row["collateral_asset"],
                "notional_usd": q(notional, Q2),
                "capital_used_usd": q(cap_used, Q2),
                "capital_rate": q(row["capital_rate"], Q6),
                "net_apr_pct": q(row["net_apr_pct"], Q4),
                "roc_pct": q(row["roc_pct"], Q4),
                "carry_usd_per_year": q(carry_usd, Q2),
                "liquidation_distance_pct": q(liq_dist_pct, Q4),
            }
        )

    total_carry = sum((a["carry_usd_per_year"] for a in allocations), ZERO)
    total_notional = sum((a["notional_usd"] for a in allocations), ZERO)
    return {
        "portfolio_margin": bool(portfolio_margin),
        "capital_usd": q(cap, Q2),
        "deployed_capital_usd": q(cap - remaining, Q2),
        "idle_capital_usd": q(remaining, Q2),
        "total_notional_usd": q(total_notional, Q2),
        "carry_usd_per_year": q(total_carry, Q2),
        "return_on_total_capital_pct": q(total_carry / cap * HUNDRED, Q4),
        "target_min_liq_distance_pct": q(min_liq_pct, Q4),
        "min_achieved_liq_distance_pct": q(min_achieved_liq, Q4) if min_achieved_liq is not None else None,
        "liq_distance_constraint_met": bool(min_achieved_liq is None or min_achieved_liq + Decimal("0.001") >= min_liq_pct),
        "allocations": allocations,
    }


def f01_carry_selection_signal(
    funding_daily: np.ndarray,
    *,
    win: int = 14,
    top_k: int = 3,
    hurdle_daily: float = 1.0e-4,
) -> np.ndarray:
    """Strictly causal cross-sectional funding carry selection weights (row t uses only <= t)."""
    x = np.asarray(funding_daily, dtype=np.float64)
    t, k = x.shape
    avail = np.isfinite(x)
    cs = np.cumsum(np.where(avail, x, 0.0), axis=0)
    ca = np.cumsum(avail.astype(np.float64), axis=0)
    mean = np.full((t, k), -np.inf)
    s = cs[win:] - cs[:-win]
    c = ca[win:] - ca[:-win]
    with np.errstate(divide="ignore", invalid="ignore"):
        m = np.where(c >= win, s / win, -np.inf)
    mean[win:] = m
    w = np.zeros((t, k), dtype=np.float64)
    for i in range(win, t):
        order = np.argsort(-mean[i], kind="stable")[:top_k]
        pick = order[mean[i][order] > hurdle_daily]
        if pick.size:
            w[i, pick] = 1.0 / top_k
    return w


def _load_real_funding_panel(data_dir: Path, max_coins: int = 30) -> Optional[pd.DataFrame]:
    end_ts = pd.Timestamp(CARRY_FAMILY_END_ISO)
    start_ts = pd.Timestamp(STUDY_START_ISO)
    try:
        early_dir = data_dir / "funding_early"
        recent_dir = data_dir / "funding"
        if not early_dir.is_dir() or not recent_dir.is_dir():
            return None
        early = {f[:-8] for f in os.listdir(early_dir) if f.endswith(".parquet")}
        recent = {
            f[len("binance_") : -len("USDT.parquet")]
            for f in os.listdir(recent_dir)
            if f.startswith("binance_") and f.endswith("USDT.parquet") and not f.endswith("_2022.parquet")
        }
    except OSError:
        return None
    cols: Dict[str, pd.Series] = {}
    for coin in sorted(early & recent)[:max_coins]:
        parts: List[pd.Series] = []
        try:
            s1 = pd.read_parquet(early_dir / f"{coin}.parquet")["rate"].astype("float64")
            parts.append(s1[s1.index < pd.Timestamp("2024-01-01")])
            s2 = pd.read_parquet(recent_dir / f"binance_{coin}USDT.parquet")["rate"].astype("float64")
            parts.append(s2[s2.index >= pd.Timestamp("2024-01-01")])
        except (OSError, ValueError, KeyError):
            continue
        combined = pd.concat(parts)
        combined = combined[~combined.index.duplicated(keep="last")].sort_index()
        combined = combined[(combined.index >= start_ts) & (combined.index <= end_ts)]
        combined = combined[np.isfinite(combined.to_numpy())]
        if len(combined) > 100:
            cols[coin] = combined.groupby(combined.index.floor("D")).sum()
    if len(cols) < 5:
        return None
    panel = pd.DataFrame(cols).sort_index()
    return panel[(panel.index >= start_ts) & (panel.index <= end_ts)]


def _parse_fresh_rate_map_opps(state_dir: Optional[Path], now_ms: int) -> Dict[str, Any]:
    if state_dir is None:
        return {"status": "ABSENT", "opportunities": []}
    doc = read_strict_json(state_dir / "usd_rate_map.json")
    if not isinstance(doc, Mapping):
        return {"status": "ABSENT", "opportunities": []}
    as_of = doc.get("as_of_ms")
    max_age = doc.get("max_quote_age_ms")
    if isinstance(as_of, bool) or not isinstance(as_of, int) or isinstance(max_age, bool) or not isinstance(max_age, int) or max_age <= 0:
        return {"status": "MALFORMED_FAIL_CLOSED", "opportunities": []}
    age = now_ms - as_of
    if age < -60_000:
        return {"status": "FUTURE_DATED_FAIL_CLOSED", "opportunities": []}
    if age > max_age:
        return {"status": "STALE_FAIL_CLOSED", "opportunities": []}
    opps: List[Dict[str, Any]] = []
    seen = set()
    for row in list(doc.get("lend_carry_ladder") or []) + list(doc.get("rate_quotes") or []):
        if not isinstance(row, Mapping) or row.get("category") != "PERP_CARRY":
            continue
        venue_raw = str(row.get("venue", "")).lower().strip()
        if venue_raw not in _VENUE_ALIAS:
            continue
        try:
            apr = dec(row["effective_lend_carry_apr_pct"], "apr")
            liq = nonneg_dec(row["available_liquidity_usd"], "liq")
        except (KeyError, FrontierError):
            continue
        inst = str(row.get("instrument", ""))
        key = (venue_raw, inst)
        if key in seen:
            continue
        seen.add(key)
        asset = "ETH" if "ETH" in inst.upper() else ("SOL" if "SOL" in inst.upper() else "BTC")
        opps.append(
            {
                "venue": venue_raw,
                "instrument": inst,
                "collateral_asset": asset,
                "net_carry_apr_pct": apr,
                "liquidity_usd": liq,
            }
        )
    return {"status": "FRESH", "as_of_ms": as_of, "age_ms": age, "opportunities": opps}


def run_f01_engine(
    *,
    data_dir: Any = None,
    state_dir: Any = None,
    now_ms: Optional[int] = None,
    capital_usd: Any = Decimal("100000"),
) -> Dict[str, Any]:
    """Run upgraded F01 engine: margin matrix, liquidation-distance optimizer, causal proof & real-lake funding study."""
    now = validate_now_ms(now_ms)
    dpath = discover_local_data_dir(data_dir)
    spath = discover_local_state_dir(state_dir)

    matrix = compute_haircut_and_margin_matrix()
    rmap = _parse_fresh_rate_map_opps(spath, now)

    # Default benchmark fixture opportunities when live rate map is stale/absent (explicitly labelled)
    default_opps = [
        {"venue": "hyperliquid", "instrument": "BTC-PERP", "collateral_asset": "BTC", "net_carry_apr_pct": Decimal("9.50"), "liquidity_usd": Decimal("2000000")},
        {"venue": "okx", "instrument": "ETH-USDT-SWAP", "collateral_asset": "ETH", "net_carry_apr_pct": Decimal("8.20"), "liquidity_usd": Decimal("2500000")},
        {"venue": "bybit", "instrument": "SOLUSDT", "collateral_asset": "SOL", "net_carry_apr_pct": Decimal("11.10"), "liquidity_usd": Decimal("1500000")},
        {"venue": "deribit", "instrument": "BTC-PERPETUAL", "collateral_asset": "BTC", "net_carry_apr_pct": Decimal("7.80"), "liquidity_usd": Decimal("1800000")},
    ]
    used_live_quotes = rmap["status"] == "FRESH" and bool(rmap["opportunities"])
    opps = rmap["opportunities"] if used_live_quotes else default_opps

    pm_opt = optimize_collateral_and_liquidation_distance(capital_usd, opps, portfolio_margin=True)
    iso_opt = optimize_collateral_and_liquidation_distance(capital_usd, opps, portfolio_margin=False)
    pm_uplift_bp = q(
        (pm_opt["carry_usd_per_year"] - iso_opt["carry_usd_per_year"]) / pos_dec(capital_usd, "capital_usd") * BP_SCALE,
        Q2,
    )
    unnettable_example = cross_venue_unnettable_pair("3.00", "10.95")

    panel = _load_real_funding_panel(dpath) if dpath is not None else None
    if panel is not None:
        arr = panel.to_numpy(dtype=np.float64)
        proof = prove_prefix_causality(
            lambda funding_daily: f01_carry_selection_signal(funding_daily),
            {"funding_daily": arr},
            shuffle=("funding_daily",),
            origin="REAL_DATA",
        )
        w = f01_carry_selection_signal(arr)
        fut = np.vstack([np.where(np.isfinite(arr[1:]), arr[1:], 0.0), np.zeros((1, arr.shape[1]))])
        gross = (w * fut).sum(axis=1)
        turn = np.abs(np.diff(w, axis=0, prepend=np.zeros((1, w.shape[1])))).sum(axis=1)
        net = gross - turn * (15.5 / 1e4)
        net[-1] = 0.0
        avail = np.isfinite(arr)
        ew = np.where(avail, 1.0, 0.0)
        ew = ew / np.maximum(ew.sum(axis=1, keepdims=True), 1.0)
        ctrl = (ew * fut).sum(axis=1)
        ctrl[-1] = 0.0
        oos_mask = np.asarray(panel.index >= pd.Timestamp("2023-01-01"))
        full_stats = period_stats_decimal(net, periods_per_year=365.0, n_trials=REGISTRY_TRIALS + 1)
        oos_stats = period_stats_decimal(net[oos_mask], periods_per_year=365.0, n_trials=REGISTRY_TRIALS + 1)
        ctrl_oos = period_stats_decimal(ctrl[oos_mask], periods_per_year=365.0, n_trials=REGISTRY_TRIALS)
        uplift_bp = dec_from_float((float(np.nanmean(net[oos_mask])) - float(np.nanmean(ctrl[oos_mask]))) * 1e4, 3)
        oos_sh = oos_stats["sharpe"]
        passed = bool(oos_sh is not None and oos_sh > Decimal("0.75") and uplift_bp is not None and uplift_bp > ZERO)
        honest_status = STATUS_REAL_DATA_VERIFIED if passed else STATUS_REAL_DATA_RECORDED_FAILURE
        data_origin = "REAL_LOCAL_LAKE"
        bt_block: Dict[str, Any] = {
            "backtested": True,
            "coins": int(arr.shape[1]),
            "window_start": str(panel.index[0].date()),
            "window_end": str(panel.index[-1].date()),
            "sealed_from": SEALED_FROM,
            "full": full_stats,
            "oos_2023_2024": oos_stats,
            "equal_weight_control_oos": ctrl_oos,
            "selection_uplift_oos_bp_per_day": uplift_bp,
            "passed_dev_bar": passed,
        }
        verdict = {
            "oos_net_sharpe": oos_sh,
            "oos_t_stat": oos_stats["t_stat"],
            "pm_carry_uplift_bp_per_year": pm_uplift_bp,
            "passed_dev_bar": passed,
            "note": (
                "Real funding panel evaluated (<= 2024-12-31). PM uplift arithmetic is exact Decimal; "
                "top-3 funding selection OOS uplift vs equal-weight basket decides the honest status."
            ),
        }
    else:
        rng = np.random.default_rng(49_001)
        fixture = rng.normal(2.0e-4, 3.0e-4, (700, 8))
        proof = prove_prefix_causality(
            lambda funding_daily: f01_carry_selection_signal(funding_daily),
            {"funding_daily": fixture},
            shuffle=("funding_daily",),
            origin="SYNTHETIC_FIXTURE",
        )
        honest_status = STATUS_AWAITING_EXTERNAL_VENUE_DATA
        data_origin = "OFFLINE_CI_FIXTURE"
        bt_block = {
            "backtested": False,
            "reason": "Local data/funding lake absent in this environment; causal proof ran on seeded CI fixture only.",
        }
        verdict = {
            "oos_net_sharpe": None,
            "oos_t_stat": None,
            "pm_carry_uplift_bp_per_year": pm_uplift_bp,
            "passed_dev_bar": False,
            "note": "No local funding lake present; no real-data Sharpe is claimed.",
        }

    result = {
        "venue_margin_matrix": matrix,
        "rate_map_status": rmap["status"],
        "allocator_quote_origin": "LIVE_USD_RATE_MAP" if used_live_quotes else "SCENARIO_MODEL_QUOTES_NOT_MEASURED",
        "portfolio_margin_allocation": pm_opt,
        "isolated_margin_allocation": iso_opt,
        "pm_incremental_carry_bp_per_year": pm_uplift_bp,
        "cross_venue_unnettable_check": unnettable_example,
        "real_funding_backtest": bt_block,
    }
    return seal_frontier_envelope(
        frontier_id=FRONTIER_ID,
        title="Portfolio-Margin Cross-Venue Capital Efficiency & Liquidation-Distance Optimizer",
        pillars_lifted=PILLARS_LIFTED,
        now_ms=now,
        honest_status=honest_status,
        data_origin=data_origin,
        causal_proof=proof,
        result=result,
        hard_lines_note="CLEAN against Hard Lines 1-5: structural collateral efficiency & risk-capped allocation only; accounts remain owner acts.",
        verdict_summary=verdict,
        schema=SCHEMA,
    )


__all__ = [
    "EXECUTION_MODE",
    "FRONTIER_ID",
    "LIVE_ORDER_CAPABLE",
    "PAPER_SHADOW_ONLY",
    "PILLARS_LIFTED",
    "SCHEMA",
    "VENUE_MARGIN_TABLES",
    "compute_haircut_and_margin_matrix",
    "compute_liquidation_distance",
    "cross_venue_unnettable_pair",
    "f01_carry_selection_signal",
    "optimize_collateral_and_liquidation_distance",
    "resolve_venue_profile",
    "run_f01_engine",
]

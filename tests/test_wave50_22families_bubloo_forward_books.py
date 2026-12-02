"""Wave 50-4 Verification Suite (Pure Lane A):
1. All 22 Launch Promotion Matrix families in `apex/fund/live_edge_paper_trader.py`:
   - Causal signal generation for all 11 previously silent families plus all 11 active families
   - Deterministic UCB unvisited-family exploration budget preventing Tick-#407 slot/gross starvation
   - Shizu D1 causal lookahead-shuffling proof + `data/hl/live/d1` short-column (`c,v,h,l`) loader
   - Realistic entry/exit fee & exact Decimal conservation (`$0.00` residual, zero NaN/Inf)
   - Honesty invariant: flat/no-signal markets never fabricate fake fills
2. Bubloo 3-Tranche Extraction Ladders in `apex/fund/solana_jito_bubloo_extractor.py`:
   - Deterministic exact-Decimal `+15% / +35% / -8% trail` ladders on clean renounced launches
     (both `LAUNCH_VELOCITY_EXTRACTION` and verified clean `CLUSTER_MONITOR` / scam-radar schemas)
   - Fail-closed hard vetoes on every unrenounced, unverified, bundled, high-cabal, low-liq,
     lookahead, non-finite, or Meme-Shield-denied launch
3. Forward Book Audit Hardening in `apex/paper_book_health_auditor.py`:
   - `rotation_calm` single-day >25% spot-identity scale-jump & XMR1 depeg detection (`scale_anomaly_flagged`)
   - `ts_trend` forward-record & summary-mapping eligibility diagnosis
   - `fresh_fade` HL_EDGE §56 `DEFINED_FROM` warm-up eligibility diagnosis
   - Zero raw floats, viewer-safe SHA-256 sealing, and strict read-only immutability of historical files
"""
from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
from datetime import timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Tuple

import numpy as np
import pandas as pd
import pytest

from apex import paper_book_health_auditor as PBHA
from apex.fund import live_edge_paper_trader as LEPT
from apex.fund import multi_venue_router as MVR
from apex.fund import solana_jito_bubloo_extractor as SJITO


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _assert_no_raw_floats(obj: Any, path: str = "root") -> None:
    if isinstance(obj, float):
        raise AssertionError(f"Raw float found at {path}: {obj!r}")
    if isinstance(obj, dict):
        for k, v in obj.items():
            _assert_no_raw_floats(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            _assert_no_raw_floats(item, f"{path}[{i}]")


def _tree_sha256(root: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_file():
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def _make_shizu_wick_and_trend_d1(end_day: str = "2026-12-01") -> Dict[str, pd.DataFrame]:
    """Build two strictly closed 30-day D1 OHLC frames:
    - `WICKCOIN`: breaks above prior 20-day high on the last closed bar and closes back inside -> `wick_cont = +1`
    - `TRENDCOIN`: clean steady upward trend (Kaufman ER20 > 0.85) -> `efficient_trend_5d = +1`
    """
    idx = pd.date_range(end=pd.Timestamp(end_day), periods=30, freq="1D")

    # WICKCOIN: choppy range 95..105 for 29 days, then day 30 pierces high to 112 and closes inside at 102
    base_c = np.array([100.0 + (2.0 if i % 2 == 0 else -2.0) for i in range(30)], dtype=float)
    w_open = base_c.copy()
    w_high = base_c + 3.0
    w_low = base_c - 3.0
    w_close = base_c.copy()
    w_high[-1] = 112.0   # strictly > prior 20d max (105.0)
    w_low[-1] = 99.0     # strictly >= prior 20d min (95.0)
    w_close[-1] = 102.0  # strictly inside (95.0, 105.0)
    wick_df = pd.DataFrame(
        {"open": w_open, "high": w_high, "low": w_low, "close": w_close},
        index=idx,
    )

    # TRENDCOIN: smooth monotonic advance from 50 -> 80 (Kaufman ER20 == 1.0 >= 0.55)
    t_close = np.linspace(50.0, 80.0, 30)
    trend_df = pd.DataFrame(
        {"open": t_close - 0.5, "high": t_close + 0.8, "low": t_close - 0.8, "close": t_close},
        index=idx,
    )
    return {"WICKCOIN": wick_df, "TRENDCOIN": trend_df}


def _realistic_22_family_universe() -> tuple[dict[str, Any], dict[str, dict[str, Decimal]], dict[str, pd.DataFrame]]:
    """Build a realistic, self-consistent multi-market snapshot capable of firing causal signals across all 22 families."""
    scan: Dict[str, Any] = {
        "as_of_utc": "2026-12-02T00:00:00Z",
        "cross_venue_funding_spreads": [
            {
                "symbol": "HYPE",
                "ext_venue": "Binance",
                "hl_ann_pct": 52.0,
                "ext_ann_pct": 10.0,
                "spread_ann_pct": 42.0,
                "action": "SHORT HL / LONG BINANCE",
                "breakeven_days": 2.4,
            },
        ],
        "hyperliquid_spot_perp_basis": [
            {"symbol": "PURR", "basis_bp": 14.5, "perp_px": 0.402, "spot_px": 0.4014, "funding_ann_pct": 10.95},
        ],
        "hyperliquid_oracle_dislocations": [
            {"symbol": "DOGE", "basis_bp": -16.0, "mark_px": 0.19968, "oracle_px": 0.20000, "day_volume_usd": 90_000_000},
        ],
        "hyperliquid_funding_opps": [
            {"symbol": "PEPE", "annualized_pct": 78.0, "mark_px": 0.012, "day_volume_usd": 45_000_000, "oi_usd": 32_000_000},
        ],
        "solana_dex_arbs": [
            {"symbol": "SOL", "spread_bp": 29.5, "min_pool_liq_usd": 500_000.0, "buy_px": 240.0, "sell_px": 240.708},
        ],
        "polymarket_dutch_book": [
            {"id": "POLY_FED", "symbol": "FED-CUT", "yes_px": 0.48, "no_px": 0.50, "direction": "BUY YES+NO < 1.00"},
        ],
        "polymarket_catalysts": [],
        "onchain_mev": {
            "available": True,
            "top_atomic_opportunities": [
                {
                    "id": "MEV_HYPEREVM_WHYPE_prjx_nest",
                    "chain": "hyperevm",
                    "symbol": "WHYPE",
                    "buy_dex": "prjx",
                    "sell_dex": "nest",
                    "buy_px": 25.00,
                    "sell_px": 25.25,
                    "gross_spread_bp": 100.0,
                    "total_fee_bp": 50.0,
                    "optimal_borrow_usd": 15_000.0,
                    "gas_usd": 0.02,
                    "tip_usd": 2.98,
                    "net_profit_usd": 32.00,
                    "executable_now": True,
                }
            ],
        },
        "bubblemap_alpha": {
            "extraction_targets": [
                {
                    "mint": "CleanMint111111111111111111111111111111111",
                    "symbol": "BONKLAB",
                    "dex": "Meteora",
                    "price_usd": 0.025,
                    "liquidity_usd": 42_000.0,
                    "vol_liq_ratio": 4.2,
                    "cabal_risk_score": 21.0,
                    "authorities_checked": True,
                    "mint_authority_active": False,
                    "freeze_authority_active": False,
                    "signal": "LAUNCH_VELOCITY_EXTRACTION",
                }
            ],
            "vetoed_hl_symbols": [],
        },
    }

    # Liquid HL perp cross-section (14 coins) with realistic moves, funding, OI, and breadth (>= 65% advancing -> long thrust)
    marks: Dict[str, Dict[str, Decimal]] = {
        # Leader +2.8%, elevated funding -> triggers VOL_TAIL_OVERLAY, LEAD_LAG_CATCHUP, INTRADAY_BREADTH_THRUST
        "BTC": {"mark_px": Decimal("95000.00"), "oracle_px": Decimal("95000.00"), "ret_24h_pct": Decimal("2.8"), "day_vol_usd": Decimal("900000000"), "oi_usd": Decimal("500000000"), "funding_ann_pct": Decimal("22.0")},
        "ETH": {"mark_px": Decimal("3400.00"), "oracle_px": Decimal("3400.00"), "ret_24h_pct": Decimal("3.2"), "day_vol_usd": Decimal("500000000"), "oi_usd": Decimal("300000000"), "funding_ann_pct": Decimal("10.95")},
        # Calm HL baseline 10.95%/yr carry with high OI -> FUNDING_PERSISTENCE_CARRY
        "SOL": {"mark_px": Decimal("240.00"), "oracle_px": Decimal("240.00"), "ret_24h_pct": Decimal("1.1"), "day_vol_usd": Decimal("220000000"), "oi_usd": Decimal("120000000"), "funding_ann_pct": Decimal("10.95")},
        # Ecosystem pair divergence vs SOL (+4.6% - 1.1% = +3.5% >= 1.8%) -> KALMAN_ECOSYSTEM_PAIRS
        "JUP": {"mark_px": Decimal("1.25"), "oracle_px": Decimal("1.25"), "ret_24h_pct": Decimal("4.6"), "day_vol_usd": Decimal("35000000"), "oi_usd": Decimal("18000000"), "funding_ann_pct": Decimal("10.95")},
        # Ecosystem pair divergence vs ETH (+0.4% - 3.2% = -2.8%) + laggard catchup -> LEAD_LAG_CATCHUP & KALMAN
        "ARB": {"mark_px": Decimal("0.92"), "oracle_px": Decimal("0.92"), "ret_24h_pct": Decimal("0.4"), "day_vol_usd": Decimal("40000000"), "oi_usd": Decimal("22000000"), "funding_ann_pct": Decimal("10.95")},
        # Strong momentum leader -> MOMENTUM_BREAKOUT
        "SUI": {"mark_px": Decimal("3.80"), "oracle_px": Decimal("3.80"), "ret_24h_pct": Decimal("7.2"), "day_vol_usd": Decimal("85000000"), "oi_usd": Decimal("40000000"), "funding_ann_pct": Decimal("10.95")},
        # Blow-off pump + extreme funding -> LIQUIDATION_REBOUND & VOL_DISPERSION_RV & FACTOR_RV_DISPERSION
        "PEPE": {"mark_px": Decimal("0.012"), "oracle_px": Decimal("0.012"), "ret_24h_pct": Decimal("17.5"), "day_vol_usd": Decimal("45000000"), "oi_usd": Decimal("32000000"), "funding_ann_pct": Decimal("78.0")},
        # Oversold flush + negative funding -> LIQUIDATION_REBOUND & FACTOR_RV_DISPERSION short leg
        "DOGE": {"mark_px": Decimal("0.19968"), "oracle_px": Decimal("0.20000"), "ret_24h_pct": Decimal("-11.5"), "day_vol_usd": Decimal("90000000"), "oi_usd": Decimal("55000000"), "funding_ann_pct": Decimal("-26.0")},
        # Institutional stop-hunt sweep on >= $10M vol -> SMC_LIQUIDITY_SWEEP (distinct coin from DOGE/PEPE!)
        "AVAX": {"mark_px": Decimal("42.00"), "oracle_px": Decimal("42.00"), "ret_24h_pct": Decimal("-5.4"), "day_vol_usd": Decimal("32000000"), "oi_usd": Decimal("16000000"), "funding_ann_pct": Decimal("4.0")},
        # High OI/Vol crowding skew (OI/Vol = 0.85 >= 0.55, funding = 28%) -> OI_CROWDING_SQUEEZE
        "LINK": {"mark_px": Decimal("18.50"), "oracle_px": Decimal("18.50"), "ret_24h_pct": Decimal("2.4"), "day_vol_usd": Decimal("20000000"), "oi_usd": Decimal("17000000"), "funding_ann_pct": Decimal("28.0")},
        # Additional advancing coins for >= 65% breadth & laggard pool
        "HYPE": {"mark_px": Decimal("25.00"), "oracle_px": Decimal("25.00"), "ret_24h_pct": Decimal("4.2"), "day_vol_usd": Decimal("95000000"), "oi_usd": Decimal("60000000"), "funding_ann_pct": Decimal("52.0")},
        "PURR": {"mark_px": Decimal("0.402"), "oracle_px": Decimal("0.4014"), "ret_24h_pct": Decimal("1.5"), "day_vol_usd": Decimal("12000000"), "oi_usd": Decimal("6000000"), "funding_ann_pct": Decimal("10.95")},
        "NEAR": {"mark_px": Decimal("6.10"), "oracle_px": Decimal("6.10"), "ret_24h_pct": Decimal("0.8"), "day_vol_usd": Decimal("18000000"), "oi_usd": Decimal("9000000"), "funding_ann_pct": Decimal("10.95")},
        "PAXG": {"mark_px": Decimal("2660.00"), "oracle_px": Decimal("2660.00"), "ret_24h_pct": Decimal("0.7"), "day_vol_usd": Decimal("14000000"), "oi_usd": Decimal("9000000"), "funding_ann_pct": Decimal("5.0")},
        # Dedicated Shizu D1 coins
        "WICKCOIN": {"mark_px": Decimal("102.00"), "oracle_px": Decimal("102.00"), "ret_24h_pct": Decimal("0.5"), "day_vol_usd": Decimal("12000000"), "oi_usd": Decimal("6000000"), "funding_ann_pct": Decimal("5.0")},
        "TRENDCOIN": {"mark_px": Decimal("80.00"), "oracle_px": Decimal("80.00"), "ret_24h_pct": Decimal("1.4"), "day_vol_usd": Decimal("12000000"), "oi_usd": Decimal("6000000"), "funding_ann_pct": Decimal("5.0")},
    }
    shizu_d1 = _make_shizu_wick_and_trend_d1("2026-12-01")
    return scan, marks, shizu_d1


# ===========================================================================
# 1. All 22 Launch Promotion Matrix Families — Causal Entries, Exits & Starvation Fix
# ===========================================================================
def test_all_22_families_emit_causal_entries_and_exits_with_exact_conservation(tmp_path: Path) -> None:
    t0 = dt.datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc)
    scan, marks, shizu_d1 = _realistic_22_family_universe()
    plan = MVR.build_multi_venue_routing_plan(capital_usd=Decimal("200000"), edge_scan=scan, now_utc=t0, mode="prop_unchained")

    b0 = LEPT.run_live_edge_book_tick(
        tmp_path,
        edge_scan=scan,
        router_plan=plan,
        live_marks=marks,
        daily_ohlc_by_coin=shizu_d1,
        fetch_live_prices=False,
        now_utc=t0,
    )

    assert b0["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert b0["live_order_capable"] is False
    assert b0["exact_conservation_residual_usd"] == "0.00"
    assert Decimal(b0["total_fees_usd"]) > Decimal("0")
    # Strict RFC-8259 JSON (zero NaN/Inf)
    json.dumps(b0, allow_nan=False)

    fams_active = {f["family"] for f in b0["by_family"] if (f["open_count"] + f["closed_count"]) > 0}
    missing = set(LEPT.CATALOGUED_22_FAMILIES) - fams_active
    assert missing == set(), f"Silent families with 0 fills: {sorted(missing)}"
    assert b0["families_coverage"]["catalogued_total"] == 22
    assert b0["families_coverage"]["visited_count"] == 22
    assert b0["families_coverage"]["unvisited_families"] == []

    # Verify VOL_DISPERSION_RV and KALMAN_ECOSYSTEM_PAIRS opened as genuine 2-leg dollar-neutral pairs
    for pair_fam in ("KALMAN_ECOSYSTEM_PAIRS", "VOL_DISPERSION_RV", "FACTOR_RV_DISPERSION"):
        legs = [p for p in b0["open_positions"] if p["vector"] == pair_fam]
        assert len(legs) >= 2 and len(legs) % 2 == 0, f"{pair_fam} did not open balanced pair legs"
        assert {l["side"] for l in legs} == {"long", "short"}

    # Advance 170h with realistic price moves so open positions cleanly exercise exit rules (TP / timeout / convergence)
    marks_t1 = copy.deepcopy(marks)
    for coin, m in marks_t1.items():
        m["mark_px"] = (m["mark_px"] * Decimal("1.045")).quantize(Decimal("0.000001"))
        m["oracle_px"] = m["mark_px"]
        m["funding_ann_pct"] = Decimal("1.0")  # triggers funding carry normalization exits
    t1 = t0 + timedelta(hours=170)
    b1 = LEPT.run_live_edge_book_tick(
        tmp_path,
        edge_scan={"as_of_utc": LEPT._iso_utc(t1)},
        router_plan={"tickets": []},
        live_marks=marks_t1,
        daily_ohlc_by_coin={},
        fetch_live_prices=False,
        now_utc=t1,
    )
    assert b1["exact_conservation_residual_usd"] == "0.00"
    assert b1["closed_trades_count"] >= 20
    assert Decimal(b1["total_fees_usd"]) > Decimal(b0["total_fees_usd"])
    json.dumps(b1, allow_nan=False)


SILENT_11 = frozenset({
    "MOMENTUM_BREAKOUT",
    "MACRO_GOLD_TREND",
    "VOL_TAIL_OVERLAY",
    "KALMAN_ECOSYSTEM_PAIRS",
    "LEAD_LAG_CATCHUP",
    "INTRADAY_BREADTH_THRUST",
    "SMC_LIQUIDITY_SWEEP",
    "FUNDING_PERSISTENCE_CARRY",
    "VOL_DISPERSION_RV",
    "SHIZU_D1_WICK_CONT",
    "SHIZU_D1_EFFICIENT_TREND_5D",
})


def _incumbent_wall(n: int, fams: Tuple[str, ...], notional: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for i in range(n):
        coin = f"INC{i}"
        out.append({
            "position_id": f"inc-{i}",
            "vector": fams[i % len(fams)],
            "venue": "hyperliquid",
            "symbol": coin,
            "coin": coin,
            "side": "short" if i % 2 == 0 else "long",
            "notional_usd": notional,
            "qty": "140.000000",
            "entry_fill_px": "100.000000",
            "mark_px": "100.000000",
            "entry_basis_bp": "0.00",
            "one_way_cost_bp": 6.5,
            "entry_fee_usd": "9.10",
            "funding_earned_usd": "0.00",
            "unrealized_pnl_usd": "0.00",
            "total_pos_pnl_usd": "-9.10",
            "live_funding_ann_pct": 12.0,
            "xarb_key": "",
            "opened_utc": "2026-12-01T23:30:00Z",
            "hold_hours": 0.5,
            "execution_mode": "PAPER_SHADOW_ONLY",
        })
    return out


def _run_tick407(tmp_path: Path, incumbent_open: List[Dict[str, Any]]) -> Dict[str, Any]:
    t0 = dt.datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc)
    st_dir = tmp_path / "state" / "paper" / "live_edge_book"
    st_dir.mkdir(parents=True, exist_ok=True)
    # LIQUIDATION_REBOUND is a proven bleeder (-$350.00 -> 0.00x) and MUST stay blocked!
    (st_dir / "book_state.json").write_text(
        json.dumps({
            "schema_version": LEPT.SCHEMA_VERSION,
            "execution_mode": LEPT.EXECUTION_MODE,
            "live_order_capable": False,
            "started_utc": "2026-11-25T00:00:00Z",
            "as_of_utc": "2026-12-01T23:45:00Z",
            "ticks": 407,
            "starting_capital_usd": "200000.00",
            "realized_pnl_usd": "1500.00",
            "accrued_funding_usd": "400.00",
            "unrealized_pnl_usd": "0.00",
            "total_fees_usd": "527.80",
            "extracted_profit_vault_usd": "300.00",
            "partial_harvests_count": 5,
            "nav_usd": "201372.20",
            "wins": 40,
            "losses": 10,
            "total_closed_trades_count": 50,
            "family_closed_totals": {
                "CROSS_VENUE_FUNDING_ARB": {"closed_count": 20, "partial_harvests_count": 0, "funding_usd": "400.00", "net_pnl_usd": "600.00", "realized_price_pnl_usd": "250.00", "fees_paid_usd": "50.00", "wins": 18, "losses": 2},
                "HL_EXTREME_FUNDING_CARRY": {"closed_count": 10, "partial_harvests_count": 0, "funding_usd": "0.00", "net_pnl_usd": "150.00", "realized_price_pnl_usd": "170.00", "fees_paid_usd": "20.00", "wins": 8, "losses": 2},
                "HL_SPOT_PERP_BASIS": {"closed_count": 10, "partial_harvests_count": 0, "funding_usd": "0.00", "net_pnl_usd": "120.00", "realized_price_pnl_usd": "140.00", "fees_paid_usd": "20.00", "wins": 8, "losses": 2},
                "HL_ORACLE_MARK_MEANREV": {"closed_count": 8, "partial_harvests_count": 0, "funding_usd": "0.00", "net_pnl_usd": "110.00", "realized_price_pnl_usd": "130.00", "fees_paid_usd": "20.00", "wins": 6, "losses": 2},
                "LIQUIDATION_REBOUND": {"closed_count": 2, "partial_harvests_count": 0, "funding_usd": "0.00", "net_pnl_usd": "-350.00", "realized_price_pnl_usd": "-340.00", "fees_paid_usd": "10.00", "wins": 0, "losses": 2},
            },
            "open_positions": incumbent_open,
            "closed_trades": [],
            "equity_curve": [],
        }),
        encoding="utf-8",
    )

    scan, marks, shizu_d1 = _realistic_22_family_universe()
    # Add marks for existing incumbents so they hold cleanly
    for p in incumbent_open:
        marks[p["coin"]] = {
            "mark_px": Decimal("100.00"),
            "oracle_px": Decimal("100.00"),
            "ret_24h_pct": Decimal("0.0"),
            "day_vol_usd": Decimal("1000000"),
            "oi_usd": Decimal("1000000"),
            "funding_ann_pct": Decimal("12.0"),
        }

    return LEPT.run_live_edge_book_tick(
        tmp_path,
        edge_scan=scan,
        router_plan={"tickets": []},
        live_marks=marks,
        daily_ohlc_by_coin=shizu_d1,
        fetch_live_prices=False,
        now_utc=t0,
    )


def test_tick407_legacy_58_leg_book_opens_nothing_flattens_orphans_and_is_flagged(tmp_path: Path) -> None:
    """W53: live Tick #407 (58 open incumbent legs, ~$812k gross = 4.06x) is ABOVE the hard ceilings (24 legs, 3.0x).
    The book must open nothing new, flatten its orphan single-leg CROSS_VENUE_FUNDING_ARB legs (a pair needs both legs),
    and persist an integrity audit that refuses to call it a clean record. (Before W53 this test admitted 11 more families
    on top of the 58-leg wall: exactly the over-stacking that inflated the owner's book.)"""
    inc_fams = ("CROSS_VENUE_FUNDING_ARB", "HL_EXTREME_FUNDING_CARRY", "HL_SPOT_PERP_BASIS", "HL_ORACLE_MARK_MEANREV")
    incumbent_open = _incumbent_wall(58, inc_fams, "14000.00")
    b = _run_tick407(tmp_path, incumbent_open)
    assert b["exact_conservation_residual_usd"] == "0.00"
    opened_now = [p for p in b["open_positions"] if not str(p["position_id"]).startswith("inc-")]
    assert opened_now == []
    assert not any(p["vector"] == "CROSS_VENUE_FUNDING_ARB" for p in b["open_positions"])
    flattened = [c for c in b["closed_trades"] if c["exit_reason"] == "XARB_ORPHAN_LEG_FLATTENED"]
    assert len(flattened) == sum(1 for p in incumbent_open if p["vector"] == "CROSS_VENUE_FUNDING_ARB")
    assert b["integrity_audit"]["integrity_status"] == LEPT.INTEGRITY_STATUS_INFLATED
    assert "OPEN_POSITIONS_ABOVE_CAP" in b["integrity_audit"]["issue_codes"]
    # flattening the 15 orphan legs took gross from 4.06x to under the 3.0x ceiling; the 43-leg count is still flagged
    assert Decimal(b["gross_notional_usd"]) < Decimal("58") * Decimal("14000")


def test_tick407_starvation_fix_admits_all_11_silent_families_within_hard_ceilings(tmp_path: Path) -> None:
    """UCB exploration still unblocks the 11 silent families past a heavy incumbent gross wall (4 legs x $100k = 2.0x),
    never unblocks the proven bleeder (0.00x), and the book ends inside 24 legs and 3.0x gross of NAV."""
    incumbent_open = _incumbent_wall(4, ("HL_EXTREME_FUNDING_CARRY", "HL_SPOT_PERP_BASIS", "HL_ORACLE_MARK_MEANREV"), "100000.00")
    b = _run_tick407(tmp_path, incumbent_open)
    assert b["exact_conservation_residual_usd"] == "0.00"
    opened_vectors = {p["vector"] for p in b["open_positions"]}
    assert SILENT_11.issubset(opened_vectors), f"Still starved: {sorted(SILENT_11 - opened_vectors)}"
    # Proven bleeder LIQUIDATION_REBOUND MUST remain blocked (0 open)!
    assert "LIQUIDATION_REBOUND" not in opened_vectors
    assert b["open_positions_count"] <= LEPT.MAX_OPEN_POSITIONS
    assert Decimal(b["gross_notional_usd"]) <= LEPT.MAX_GROSS_LEVERAGE * Decimal(b["nav_usd"])


def test_shizu_d1_reads_hl_live_d1_short_columns_and_preserves_causal_prefix_invariance(tmp_path: Path) -> None:
    """Verify `data/hl/live/d1/<COIN>.parquet` (`c,v,h,l`) loads cleanly, stale feeds fail closed,
    and `compute_shizu_daily_gems_from_df` passes strict lookahead-shuffling prefix invariance."""
    now = dt.datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)
    d1_live = tmp_path / "data" / "hl" / "live" / "d1"
    d1_live.mkdir(parents=True)

    frames = _make_shizu_wick_and_trend_d1("2026-12-01")
    # Save with hl_shadow's short column names `['c', 'v', 'h', 'l']` (no `open` column!)
    for coin, df in frames.items():
        short_df = pd.DataFrame(
            {"c": df["close"], "v": 10_000_000.0, "h": df["high"], "l": df["low"]},
            index=df.index,
        )
        short_df.to_parquet(d1_live / f"{coin}.parquet")

    # Add a STALE coin (> 4 days old) -> MUST fail closed and emit zero tickets!
    stale_idx = pd.date_range(end=pd.Timestamp("2026-11-20"), periods=30, freq="1D")
    stale_c = np.linspace(50.0, 80.0, 30)
    pd.DataFrame({"c": stale_c, "v": 10_000_000.0, "h": stale_c + 1.0, "l": stale_c - 1.0}, index=stale_idx).to_parquet(
        d1_live / "STALECOIN.parquet"
    )

    marks = {
        "WICKCOIN": {"mark_px": Decimal("102.0")},
        "TRENDCOIN": {"mark_px": Decimal("80.0")},
        "STALECOIN": {"mark_px": Decimal("80.0")},
    }
    tickets = LEPT._generate_shizu_daily_gem_signals(tmp_path, marks, Decimal("200000"), now)
    vecs_by_sym = {(t["vector"], t["symbol"]): t["side"] for t in tickets}
    assert vecs_by_sym[("SHIZU_D1_WICK_CONT", "WICKCOIN")] == "long"
    assert vecs_by_sym[("SHIZU_D1_EFFICIENT_TREND_5D", "TRENDCOIN")] == "long"
    assert not any(t["symbol"] == "STALECOIN" for t in tickets)

    # Strict causal prefix-shuffling invariance proof (GROUND_TRUTH §6)
    rng = np.random.default_rng(2026)
    idx = pd.date_range("2025-01-01", periods=55, freq="1D")
    closes = np.maximum(5.0, 100.0 + rng.normal(0.0, 3.0, len(idx)).cumsum())
    df = pd.DataFrame(
        {"open": closes, "high": closes + rng.uniform(0.5, 5.0, len(idx)), "low": np.maximum(1.0, closes - rng.uniform(0.5, 5.0, len(idx))), "close": closes},
        index=idx,
    )
    for cutoff in range(22, len(df) - 1):
        sig_base = LEPT.compute_shizu_daily_gems_from_df(df.iloc[: cutoff + 1])
        mut = df.copy()
        mut.iloc[cutoff + 1 :] = mut.iloc[cutoff + 1 :] * rng.uniform(0.1, 8.0, (len(df) - cutoff - 1, 4))
        sig_mut = LEPT.compute_shizu_daily_gems_from_df(mut.iloc[: cutoff + 1])
        assert hashlib.sha256(json.dumps(sig_base, sort_keys=True).encode()).hexdigest() == hashlib.sha256(
            json.dumps(sig_mut, sort_keys=True).encode()
        ).hexdigest()


def test_honesty_flat_zero_signal_market_never_fabricates_fake_fills(tmp_path: Path) -> None:
    """Honesty rule: when all marks are flat with zero dislocation/funding/spread, no phantom signals fire."""
    t0 = dt.datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc)
    flat_marks = {
        coin: {
            "mark_px": Decimal("100.00"),
            "oracle_px": Decimal("100.00"),
            "ret_24h_pct": Decimal("0.0"),
            "day_vol_usd": Decimal("50000000"),
            "oi_usd": Decimal("20000000"),
            "funding_ann_pct": Decimal("0.0"),
        }
        for coin in ("BTC", "ETH", "SOL", "JUP", "ARB", "AVAX", "LINK", "SUI")
    }
    b = LEPT.run_live_edge_book_tick(
        tmp_path,
        edge_scan={"as_of_utc": "2026-12-02T00:00:00Z"},
        router_plan={"tickets": []},
        live_marks=flat_marks,
        fetch_live_prices=False,
        now_utc=t0,
    )
    assert b["open_positions"] == []
    assert b["closed_trades"] == []
    assert b["exact_conservation_residual_usd"] == "0.00"


# ===========================================================================
# 2. Bubloo 3-Tranche Extraction Ladders — Clean Admissions & Hard Safety Vetoes
# ===========================================================================
def test_bubloo_builds_exact_decimal_3tranche_ladders_and_strictly_vetoes_all_rugs(tmp_path: Path) -> None:
    # Realistic payload including clean CLUSTER_MONITOR & scam-radar schema aliases (optional fields = None)
    # alongside EVERY category of rug / unrenounced / bundled / non-finite / lookahead launch.
    payload: Dict[str, Any] = {
        "counts": {"launches_scanned": 959},
        "extraction_targets": [
            # Clean #1: LAUNCH_VELOCITY_EXTRACTION (renounced, low risk, $30k liq)
            {
                "mint": "CleanMintAAA111",
                "symbol": "CHIMP",
                "dex": "Meteora",
                "price_usd": "0.01000000",
                "liquidity_usd": "30000.00",
                "volume_usd": "144000.00",
                "vol_liq_ratio": 4.8,
                "cabal_risk_score": 22.0,
                "max_cluster_pct": 8.5,
                "authorities_checked": True,
                "mint_authority_active": False,
                "freeze_authority_active": False,
                "change_5m_pct": None,
                "change_1h_pct": None,
                "signal": "LAUNCH_VELOCITY_EXTRACTION",
            },
            # Clean #2: Real mature Raydium launch labeled CLUSTER_MONITOR by bubblemap_cluster_alpha (vol/liq 1.4x, renounced!)
            {
                "mint": "CleanMintBBB222",
                "symbol": "RAYCLEAN",
                "dex": "Raydium",
                "price_usd": "0.05000000",
                "liquidity_usd": "120000.00",
                "volume_usd": "168000.00",
                "vol_liq_ratio": 1.4,
                "cabal_risk_score": 18.0,
                "authorities_checked": True,
                "mint_authority_active": False,
                "freeze_authority_active": False,
                "signal": "CLUSTER_MONITOR",
            },
            # Clean #3: Scam-radar alias schema (priceUsd, liquidity, volume, mintAuthority=None, freezeAuthority=None)
            {
                "mint": "CleanMintCCC333",
                "symbol": "ALIASOK",
                "dex": "PumpSwap",
                "priceUsd": "0.00200000",
                "liquidity": "25000.00",
                "volume": "30000.00",
                "cabal_risk_score": 20.0,
                "mintAuthority": None,
                "freezeAuthority": None,
                "verdict": "CLEAN_ORGANIC_SUPPLY",
            },
            # VETO 1: Active mint authority
            {"mint": "RugMint1", "symbol": "MINTON", "dex": "PumpSwap", "price_usd": 0.01, "liquidity_usd": 40000, "vol_liq_ratio": 5.0, "cabal_risk_score": 20.0, "mint_authority_active": True, "freeze_authority_active": False, "signal": "LAUNCH_VELOCITY_EXTRACTION"},
            # VETO 2: Active freeze authority
            {"mint": "RugFreeze2", "symbol": "FRZON", "dex": "PumpSwap", "price_usd": 0.01, "liquidity_usd": 40000, "vol_liq_ratio": 5.0, "cabal_risk_score": 20.0, "mint_authority_active": False, "freeze_authority_active": True, "signal": "LAUNCH_VELOCITY_EXTRACTION"},
            # VETO 3: Unverified authorities (authorities_checked=False)
            {"mint": "RugUnver3", "symbol": "UNVER", "dex": "Raydium", "price_usd": 0.01, "liquidity_usd": 40000, "vol_liq_ratio": 5.0, "cabal_risk_score": 20.0, "authorities_checked": False, "mint_authority_active": False, "freeze_authority_active": False, "signal": "LAUNCH_VELOCITY_EXTRACTION"},
            # VETO 4: Missing authority fields completely -> fail closed!
            {"mint": "RugNoAuth4", "symbol": "NOAUTH", "dex": "Raydium", "price_usd": 0.01, "liquidity_usd": 40000, "vol_liq_ratio": 5.0, "cabal_risk_score": 20.0, "signal": "LAUNCH_VELOCITY_EXTRACTION"},
            # VETO 5: High cabal risk (>= 45)
            {"mint": "RugCabal5", "symbol": "CABAL", "dex": "Meteora", "price_usd": 0.01, "liquidity_usd": 40000, "vol_liq_ratio": 5.0, "cabal_risk_score": 52.0, "mint_authority_active": False, "freeze_authority_active": False, "signal": "LAUNCH_VELOCITY_EXTRACTION"},
            # VETO 6: High cluster concentration (>= 25%)
            {"mint": "RugClust6", "symbol": "CLUST", "dex": "Meteora", "price_usd": 0.01, "liquidity_usd": 40000, "vol_liq_ratio": 5.0, "cabal_risk_score": 20.0, "max_cluster_pct": 28.0, "mint_authority_active": False, "freeze_authority_active": False, "signal": "LAUNCH_VELOCITY_EXTRACTION"},
            # VETO 7: Bundled launch (bundle_edges >= 3)
            {"mint": "RugBund7", "symbol": "BUNDL", "dex": "PumpSwap", "price_usd": 0.01, "liquidity_usd": 40000, "vol_liq_ratio": 5.0, "cabal_risk_score": 20.0, "bundle_edges": 4, "mint_authority_active": False, "freeze_authority_active": False, "signal": "LAUNCH_VELOCITY_EXTRACTION"},
            # VETO 8: Thin liquidity (< $15k)
            {"mint": "RugThin8", "symbol": "THIN", "dex": "Raydium", "price_usd": 0.01, "liquidity_usd": 9000, "vol_liq_ratio": 5.0, "cabal_risk_score": 20.0, "mint_authority_active": False, "freeze_authority_active": False, "signal": "LAUNCH_VELOCITY_EXTRACTION"},
            # VETO 9: Meme Shield desk denial
            {"mint": "DeniedDesk9", "symbol": "DENYME", "dex": "Raydium", "price_usd": 0.01, "liquidity_usd": 50000, "vol_liq_ratio": 4.0, "cabal_risk_score": 18.0, "mint_authority_active": False, "freeze_authority_active": False, "signal": "LAUNCH_VELOCITY_EXTRACTION"},
            # VETO 10: Causal lookahead (observation > decision)
            {"mint": "Lookahead10", "symbol": "FUTURE", "dex": "Raydium", "price_usd": 0.01, "liquidity_usd": 50000, "vol_liq_ratio": 4.0, "cabal_risk_score": 18.0, "mint_authority_active": False, "freeze_authority_active": False, "observation_ts_ms": 2000, "decision_ts_ms": 1000, "signal": "LAUNCH_VELOCITY_EXTRACTION"},
            # VETO 11: Non-finite NaN price
            {"mint": "BadNan11", "symbol": "NANPX", "dex": "Raydium", "price_usd": float("nan"), "liquidity_usd": 50000, "vol_liq_ratio": 4.0, "cabal_risk_score": 18.0, "mint_authority_active": False, "freeze_authority_active": False, "signal": "LAUNCH_VELOCITY_EXTRACTION"},
        ],
        "rug_vetoes": [
            # Items in rug_vetoes must NEVER be pulled into ladders!
            {"mint": "RugVetoList12", "symbol": "NEVERADD", "dex": "Raydium", "price_usd": 0.01, "liquidity_usd": 50000, "vol_liq_ratio": 4.0, "cabal_risk_score": 18.0, "mint_authority_active": False, "freeze_authority_active": False, "signal": "LAUNCH_VELOCITY_EXTRACTION"},
        ],
    }
    meme_shield_desk = {
        "shield_evaluations": [
            {"asset": "DENYME", "mint": "DeniedDesk9", "allowed": False, "exit_required": True, "score": 3, "flag_count": 2},
        ]
    }

    audit: Dict[str, Any] = {}
    ladders = SJITO.build_bubloo_velocity_extraction_ladders(
        payload,
        max_ticket_usd=2_500.0,
        jito_tip_lamports=60_000,
        meme_shield_data=meme_shield_desk,
        audit_out=audit,
    )

    assert [l["symbol"] for l in ladders] == ["CHIMP", "RAYCLEAN", "ALIASOK"]
    assert audit["admitted_ladders"] == 3
    assert audit["blocked_count"] == 11
    assert audit["blocked_by_reason"]["MEME_SHIELD_DESK_DENY"] == 1
    assert audit["blocked_by_reason"]["CAUSAL_LOOKAHEAD_VIOLATION"] == 1
    assert audit["blocked_by_reason"]["BUNDLED_LAUNCH"] == 1

    # Exact Decimal checks on CHIMP ($0.01 entry, $30k liq -> 4% = $1200.00; TP1=$0.0115, TP2=$0.0135, Stop=$0.0088)
    chimp = ladders[0]
    assert chimp["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert chimp["live_order_capable"] is False
    assert chimp["dry_run_only"] is True
    assert chimp["authorities_verified_renounced"] is True
    assert chimp["meme_shield_status"] == "PASS"
    assert chimp["entry_notional_usd_dec"] == "1200.00"
    assert chimp["tranches"][0]["target_px_usd_dec"] == "0.0115"
    assert chimp["tranches"][0]["gain_pct"] == 15.0
    assert chimp["tranches"][1]["target_px_usd_dec"] == "0.0135"
    assert chimp["tranches"][1]["gain_pct"] == 35.0
    assert chimp["tranches"][2]["trail_from_peak_pct"] == -8.0
    assert chimp["hard_stop_px_usd_dec"] == "0.0088"

    # RAYCLEAN capped at max_ticket_usd = $2500.00 (4% of $120k = $4800 -> capped at $2500.00)
    assert ladders[1]["entry_notional_usd_dec"] == "2500.00"
    assert ladders[1]["tranches"][0]["target_px_usd_dec"] == "0.0575"
    assert ladders[1]["tranches"][1]["target_px_usd_dec"] == "0.0675"
    assert ladders[1]["hard_stop_px_usd_dec"] == "0.044"

    # Full offline scan reads fallback `state/paper/bubblemap_scam_radar.json` + enforces `state/meme_shield_desk.json`
    (tmp_path / "state" / "paper").mkdir(parents=True)
    (tmp_path / "state" / "paper" / "bubblemap_scam_radar.json").write_text(
        json.dumps({"clean_launches": payload["extraction_targets"][:3] + [payload["extraction_targets"][11]]}),
        encoding="utf-8",
    )
    (tmp_path / "state" / "meme_shield_desk.json").write_text(json.dumps(meme_shield_desk), encoding="utf-8")

    def _mock_http(url: str, _timeout: float) -> Any:
        if "tip_floor" in url:
            return [{"landed_tips_50th_percentile": 0.00001, "landed_tips_75th_percentile": 0.00002, "landed_tips_95th_percentile": 0.00005}]
        return {"outAmount": "100000000"}

    scan_res = SJITO.run_solana_jito_extractor_scan(tmp_path, write=True, live=False, http_get=_mock_http)
    assert scan_res["live_order_capable"] is False
    assert scan_res["counts"]["bubloo_extraction_ladders"] == 3
    assert scan_res["bubloo_ladder_audit"]["meme_shield_cross_checked"] is True
    assert scan_res["bubloo_ladder_audit"]["source_file"] == "state/paper/bubblemap_scam_radar.json"
    SJITO.dumps_strict_json(scan_res)


# ===========================================================================
# 3. Forward Book Audit Hardening — rotation_calm, ts_trend & fresh_fade
# ===========================================================================
def test_forward_book_audit_flags_scale_anomalies_and_diagnoses_ts_trend_and_fresh_fade(tmp_path: Path) -> None:
    state_root = tmp_path / "state"
    paper_dir = state_root / "paper"
    hl_shadow = state_root / "fund" / "hl_shadow"
    desk_dir = state_root / "desk_books"
    ff_dir = state_root / "fresh_flow"
    dyn_dir = state_root / "fund" / "dynamic"
    for d in (paper_dir / "live_edge_book", hl_shadow, desk_dir, ff_dir, dyn_dir):
        d.mkdir(parents=True, exist_ok=True)

    now_before_gate = dt.datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc)

    # Active paper book with an anomalous +35% single-step NAV jump in its equity_curve
    (paper_dir / "live_edge_book" / "book_state.json").write_text(
        json.dumps({
            "nav_usd": "270000.00",
            "starting_capital_usd": "200000.00",
            "net_pnl_usd": "70000.00",
            "open_positions_count": 12,
            "as_of_utc": "2026-12-01T23:50:00Z",
            "equity_curve": [
                {"t": "2026-12-01T23:00:00Z", "nav_usd": "200000.00"},
                {"t": "2026-12-01T23:50:00Z", "nav_usd": "270000.00"},
            ],
        }),
        encoding="utf-8",
    )

    # 1. rotation_calm: 21 days with XMR1 -12.25% depeg (2026-11-20) + +83.8% spot-identity scale jump (2026-11-21) -> +61.31% week 3 FAILED!
    rc_idx = pd.date_range("2026-11-05", periods=21, freq="1D")
    rc_vals = [0.0005] * 21
    rc_vals[15] = -0.1225  # 2026-11-20 XMR1 Wagyu.xyz -99.86% depeg
    rc_vals[16] = 0.8200   # 2026-11-21 spot-identity scale jump (> +25%!)
    pd.DataFrame({"net": rc_vals}, index=rc_idx).to_parquet(hl_shadow / "rotation_calm_daily.parquet")

    # 2. ts_trend: trend_daily.parquet exists with 21 days, while summary.json omits `ts_trend`!
    tr_idx = pd.date_range("2026-11-07", periods=21, freq="1D")
    pd.DataFrame({"net": [0.001] * 21}, index=tr_idx).to_parquet(hl_shadow / "trend_daily.parquet")
    (hl_shadow / "trend_targets.json").write_text(json.dumps({"as_of": "2026-11-27", "positions": {}}), encoding="utf-8")
    (hl_shadow / "summary.json").write_text(
        json.dumps({
            "ran": "2026-12-01T23:00:00",
            "rotation_calm": {"weeks": 3, "total_return": 0.6131, "worst_day": -0.1225, "verdict": "FAILED"},
        }),
        encoding="utf-8",
    )
    (dyn_dir / "allocation.json").write_text(json.dumps({"sleeves": {"trend": {"share": 0.1}}}), encoding="utf-8")

    # 3. fresh_fade: pre-gate journal lines (scored=False) before DEFINED_FROM = 2026-12-04
    (ff_dir / "done.json").write_text(json.dumps({"hour": "2026-12-01 23:00:00"}), encoding="utf-8")
    (desk_dir / "journal.jsonl").write_text(
        json.dumps({"day": "2026-12-01", "book": "fresh_fade", "weights": {}, "scored": False, "net": 0.0}) + "\n",
        encoding="utf-8",
    )

    before_fp = _tree_sha256(tmp_path)
    snap = PBHA.build_paper_book_health_snapshot(state_dir=state_root, now_utc=now_before_gate)
    after_fp = _tree_sha256(tmp_path)

    # Strictly read-only: ZERO files created, edited, or deleted!
    assert before_fp == after_fp
    assert PBHA.verify_snapshot_integrity(snap) is True
    _assert_no_raw_floats(snap)

    # PaperBookCard flagged +35% single-step curve jump
    leb_card = {c["book_name"]: c for c in snap["book_cards"]}["live_edge_book"]
    assert leb_card["scale_anomaly_flagged"] is True
    assert "35.00" in str(leb_card["scale_anomaly_detail"])

    # Forward books diagnostics
    fba = snap["forward_books_audit"]
    assert fba["read_only"] is True
    assert fba["historical_files_untampered"] is True

    rc = fba["rotation_calm"]
    assert rc["scale_anomaly_flagged"] is True
    assert rc["adverse_depeg_flagged"] is True
    assert rc["status"] == "SCALE_ANOMALY_FLAGGED_RESTATEMENT_NEEDED"
    assert rc["recorded_verdict"] == "FAILED"
    assert any(d["day"] == "2026-11-21" for d in rc["anomaly_audit"]["scale_jump_days"])
    assert any(d["day"] == "2026-11-20" for d in rc["anomaly_audit"]["adverse_drop_days"])
    # Compounded excluding anomalies removes both the -12.25% depeg and +82% spike -> modest ~+0.95%
    assert Decimal(rc["anomaly_audit"]["compounded_excluding_anomalies_pct"]) < Decimal("5.00")

    ts = fba["ts_trend"]
    assert ts["eligibility_status"] == "DAILY_PARQUET_PRESENT_UNMAPPED_IN_SUMMARY"
    assert ts["trend_daily_present"] is True
    assert ts["trend_daily_days"] == 21
    assert ts["trend_daily_weeks"] == 3
    assert ts["summary_has_ts_trend_key"] is False
    assert ts["dynamic_allocation_alias_present"] is True

    ff = fba["fresh_fade"]
    assert ff["eligibility_status"] == "WAITING_FOR_DEFINED_FROM_WARMUP"
    assert ff["defined_from_utc"] == "2026-12-04T00:00:00Z"
    assert ff["is_past_defined_from"] is False
    assert ff["days_until_defined"] == "2.00"
    assert ff["scored_days"] == 0

    # After DEFINED_FROM (2026-12-05), fresh_fade transitions cleanly to ELIGIBLE_AWAITING_FIRST_SCORED_DAY
    post_gate = PBHA.audit_forward_books(state_dir=state_root, now_utc=dt.datetime(2026, 12, 5, 1, 0, tzinfo=timezone.utc))
    assert post_gate["fresh_fade"]["is_past_defined_from"] is True
    assert post_gate["fresh_fade"]["days_until_defined"] == "0.00"
    assert post_gate["fresh_fade"]["eligibility_status"] == "ELIGIBLE_AWAITING_FIRST_SCORED_DAY"

    # Clean daily series must NOT falsely trigger scale_anomaly_flagged
    clean = PBHA.detect_daily_return_scale_anomalies(
        ["2026-11-28", "2026-11-29", "2026-11-30"],
        [Decimal("0.0012"), Decimal("-0.0004"), Decimal("0.0021")],
    )
    assert clean["scale_anomaly_flagged"] is False
    assert clean["adverse_depeg_flagged"] is False
    assert clean["restatement_recommended"] is False
    _assert_no_raw_floats(clean)

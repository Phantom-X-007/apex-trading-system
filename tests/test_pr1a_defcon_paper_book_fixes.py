"""PR #1A Regression Suite (Pure Lane A):
Proves all 5 verified bug fixes with zero overlap against PR #416:
  1. False DEFCON_1 from sub-14d Deribit expiries & 2001 US Treasury T-Bill yield
     (`apex/live_recorders_suite.py` + `apex/rates/usd_rate_map.py`).
  2. All 6 live-edge paper book accounting & safety bugs
     (`apex/fund/live_edge_paper_trader.py`).
  3. `bubblemap_alpha` HTTP 502 fail-open -> fail-closed (`AUTHORITIES_UNVERIFIED`,
     `rug_shield_veto: True`, never `CLEAN_PERP_ELIGIBLE`).
  4. `onchain_mev` Kamino 0.0 bp flash-fee violation -> enforced >= 1.0 bp floor.
  5. War Room DEFCON 5 contradiction -> reconciled with live `intel_summary` DEFCON
     and `alert_triage` (`FLATTEN` / live `CRIT` alerts), clearly distinguishing
     mainnet vs market-intel vs alert-triage triggers.
"""
from __future__ import annotations

import copy
import datetime as dt
import json
import shutil
import subprocess
import urllib.error
from datetime import timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

import pytest

from apex import live_recorders_suite as rec
from apex.fund import bubblemap_cluster_alpha as BM
from apex.fund import live_edge_paper_trader as LEPT
from apex.fund import onchain_mev_scanner as MEV
from apex.rates import usd_rate_map as rm

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "apex" / "app" / "static" / "v2" / "app.js"
FIXED_TS_MS = rec.SAMPLE_RECEIPT_TS_MS  # 2026-11-29T10:00:00Z
_EPOCH_UTC = dt.datetime(1970, 1, 1, tzinfo=timezone.utc)


def _fixed_clock(ts: int = FIXED_TS_MS):
    return lambda: ts


def _patched_transport(overrides: Mapping[str, Any], *, base_ts_ms: int = FIXED_TS_MS):
    base = rec.build_sample_transport(base_ts_ms)

    def _transport(url: str, params: Mapping[str, Any] | None = None, timeout_s: float = rec.DEFAULT_TIMEOUT_S) -> Any:
        if url in overrides:
            val = overrides[url]
            if isinstance(val, BaseException):
                raise val
            if callable(val):
                return val(url, params, timeout_s)
            return copy.deepcopy(val)
        return copy.deepcopy(base(url, params, timeout_s))

    return _transport


def _make_box(
    *,
    quote_id: str,
    venue: str = "deribit",
    underlying: str = "BTC_USDC",
    tenor_label: str = "3m",
    dte_days: Decimal = Decimal("90"),
    k1: Decimal = Decimal("80000"),
    k2: Decimal = Decimal("100000"),
    mid_box: Decimal = Decimal("19750"),
    half_spread: Decimal = Decimal("10"),
    ts_ms: int = FIXED_TS_MS - 1_000,
) -> rm.BoxSpreadQuote:
    p1_m = Decimal("1000")
    c2_m = Decimal("2000")
    p2_m = Decimal("3000")
    c1_m = mid_box + p1_m + c2_m - p2_m
    return rm.BoxSpreadQuote(
        quote_id=quote_id,
        venue=venue,
        underlying=underlying,
        tenor_label=tenor_label,
        dte_days=dte_days,
        k1=k1,
        k2=k2,
        call_k1=rm.OptionLegQuote(strike=k1, option_type="CALL", bid=c1_m - half_spread, ask=c1_m + half_spread, fee_per_unit=Decimal("1"), ts_ms=ts_ms),
        put_k1=rm.OptionLegQuote(strike=k1, option_type="PUT", bid=p1_m - half_spread, ask=p1_m + half_spread, fee_per_unit=Decimal("1"), ts_ms=ts_ms),
        call_k2=rm.OptionLegQuote(strike=k2, option_type="CALL", bid=c2_m - half_spread, ask=c2_m + half_spread, fee_per_unit=Decimal("1"), ts_ms=ts_ms),
        put_k2=rm.OptionLegQuote(strike=k2, option_type="PUT", bid=p2_m - half_spread, ask=p2_m + half_spread, fee_per_unit=Decimal("1"), ts_ms=ts_ms),
        exercise_style="EUROPEAN",
        settlement_type="CASH",
        settlement_currency="USDC" if venue == "deribit" else "USD",
        is_linear=True,
        is_offshore=(venue == "deribit"),
        contract_multiplier=Decimal("1"),
        ts_ms=ts_ms,
    )


# ===========================================================================
# 1. False DEFCON_1 (sub-14d Deribit boxes) & 2001 Treasury T-Bill Yield
# ===========================================================================


def test_deribit_sub_14d_expiry_skipped_and_never_triggers_false_crisis(tmp_path: Path):
    base = rec.build_sample_transport(FIXED_TS_MS)
    deribit = copy.deepcopy(base(rec.DERIBIT_BOOK_SUMMARY_URL, None, 8.0))
    ts = FIXED_TS_MS - 3_000
    dt_now = _EPOCH_UTC + timedelta(milliseconds=FIXED_TS_MS)
    mon_names = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
    # Expiry < 22h ahead (next day 08:00 UTC -> ~0.92d DTE): normal $50 box noise annualizes to >100% APR!
    subday_dt = (dt_now + timedelta(days=1)).replace(hour=8, minute=0, second=0, microsecond=0)
    subday_tag = f"{subday_dt.day}{mon_names[subday_dt.month - 1]}{subday_dt.year % 100:02d}"
    # Expiry 7d ahead (still < 14d MIN_BOX_DTE_DAYS floor)
    weekly_dt = (dt_now + timedelta(days=7)).replace(hour=8, minute=0, second=0, microsecond=0)
    weekly_tag = f"{weekly_dt.day}{mon_names[weekly_dt.month - 1]}{weekly_dt.year % 100:02d}"

    for tag in (subday_tag, weekly_tag):
        deribit["result"].extend([
            {"instrument_name": f"BTC_USDC-{tag}-80000-C", "quote_currency": "USDC", "settlement_currency": "USDC", "is_linear": True, "bid_price": "11600", "ask_price": "11700", "underlying_price": "91500", "open_interest": "10", "creation_timestamp": ts},
            {"instrument_name": f"BTC_USDC-{tag}-80000-P", "quote_currency": "USDC", "settlement_currency": "USDC", "is_linear": True, "bid_price": "100", "ask_price": "150", "underlying_price": "91500", "open_interest": "10", "creation_timestamp": ts},
            {"instrument_name": f"BTC_USDC-{tag}-100000-C", "quote_currency": "USDC", "settlement_currency": "USDC", "is_linear": True, "bid_price": "100", "ask_price": "150", "underlying_price": "91500", "open_interest": "10", "creation_timestamp": ts},
            {"instrument_name": f"BTC_USDC-{tag}-100000-P", "quote_currency": "USDC", "settlement_currency": "USDC", "is_linear": True, "bid_price": "8400", "ask_price": "8500", "underlying_price": "91500", "open_interest": "10", "creation_timestamp": ts},
        ])

    stats: dict[str, Any] = {}
    boxes, _, rej = rec.normalize_deribit_linear_boxes(deribit, receipt_ts_ms=FIXED_TS_MS, stats=stats)
    assert rej == []
    assert stats["skipped_short_dte_count"] == 2
    assert len(boxes) == 2
    assert all(b.dte_days >= rec.MIN_BOX_DTE_DAYS for b in boxes)

    res = rec.record_usd_rate_map(
        transport=_patched_transport({rec.DERIBIT_BOOK_SUMMARY_URL: deribit}),
        clock=_fixed_clock(FIXED_TS_MS),
        out_dir=tmp_path / "out",
        data_dir=tmp_path / "data",
    )
    assert res["status"] == "OK"
    assert res["skipped_counts"]["deribit_short_dte_boxes"] == 2
    assert res["snapshot"]["stress_gate"]["regime"] in {"NORMAL", "ELEVATED"}


def test_usd_rate_map_stress_gate_ignores_sub_14d_noise_and_catches_real_90d_crisis():
    tb = rm.RateQuote(
        quote_id="tb_3m",
        category="TRADFI_BENCHMARK",
        venue="us_treasury",
        instrument="TBILL_3M",
        tenor_label="3m",
        lend_apr_pct=Decimal("4.20"),
        is_tbill_benchmark=True,
        ts_ms=FIXED_TS_MS - 1_000,
    )
    # 0.8671d noisy box with ~21% mid APR (+1680 bp over T-bill!) alongside a calm 90d box (~4.6% mid APR)
    noisy_subday = _make_box(quote_id="deribit_subday", tenor_label="1w", dte_days=Decimal("0.8671"), mid_box=Decimal("19990"))
    calm_90d = _make_box(quote_id="deribit_90d", tenor_label="3m", dte_days=Decimal("90"), mid_box=Decimal("19776"))
    snap = rm.build_usd_rate_map(now_ms=FIXED_TS_MS, box_quotes=[noisy_subday, calm_90d], rate_quotes=[tb])
    assert rm.verify_usd_rate_map_snapshot(snap) is True
    assert snap["stress_gate"]["regime"] == "NORMAL"
    assert Decimal(snap["stress_gate"]["box_over_tbill_bp"]) < Decimal("60")

    # If ONLY sub-14d box exists, fail closed to UNKNOWN_FAIL_CLOSED (never false CRISIS / DEFCON_1!)
    snap_sub_only = rm.build_usd_rate_map(now_ms=FIXED_TS_MS, box_quotes=[noisy_subday], rate_quotes=[tb])
    assert snap_sub_only["stress_gate"]["regime"] == "UNKNOWN_FAIL_CLOSED"
    assert snap_sub_only["stress_gate"]["allow_new_borrowing"] is False

    # Genuine 90d crisis (~7.5% mid APR = +330 bp over 4.20% T-bill) STILL triggers CRISIS
    crisis_90d = _make_box(quote_id="deribit_crisis_90d", tenor_label="3m", dte_days=Decimal("90"), mid_box=Decimal("19636"))
    snap_crisis = rm.build_usd_rate_map(now_ms=FIXED_TS_MS, box_quotes=[crisis_90d], rate_quotes=[tb])
    assert snap_crisis["stress_gate"]["regime"] == "CRISIS"


def test_treasury_tbill_sorts_newest_and_rejects_2001_stale_yield(tmp_path: Path):
    seen_params: list[Any] = []

    def _tbill_transport(_url: str, params: Mapping[str, Any] | None, _timeout_s: float) -> Any:
        seen_params.append(dict(params or {}))
        return {
            "data": [
                {"record_date": "2001-01-31", "security_desc": "Treasury Bills", "avg_interest_rate_amt": "6.059"},
                {"record_date": "2026-10-31", "security_desc": "Treasury Notes", "avg_interest_rate_amt": "3.900"},
                {"record_date": "2026-10-31", "security_desc": "Treasury Bills", "avg_interest_rate_amt": "4.250"},
                {"record_date": "2026-11-29", "security_desc": "Treasury Bills", "avg_interest_rate_amt": "4.180"},
            ]
        }

    res = rec.record_usd_rate_map(
        transport=_patched_transport({rec.TREASURY_RATES_URL: _tbill_transport}),
        clock=_fixed_clock(FIXED_TS_MS),
        out_dir=tmp_path / "ok_out",
        data_dir=tmp_path / "ok_data",
    )
    assert res["status"] == "OK"
    assert seen_params == [{"sort": "-record_date", "page[size]": "20"}]
    tb_row = next(q for q in res["snapshot"]["rate_quotes"] if q["quote_id"] == "tbill_3m")
    assert Decimal(tb_row["effective_lend_carry_apr_pct"]) == Decimal("4.1800")

    # 2001-01-31 stale-only payload MUST fail closed (never stamped as live!)
    stale_2001 = {
        "data": [
            {"record_date": "2001-01-31", "security_desc": "Treasury Bills", "avg_interest_rate_amt": "6.059"},
        ]
    }
    with pytest.raises(rec.RecorderDataError) as exc_info:
        rec._normalize_tradfi_tbill(stale_2001, receipt_ts_ms=FIXED_TS_MS, max_age_ms=rm.DEFAULT_MAX_QUOTE_AGE_MS)
    assert exc_info.value.code == "STALE_TBILL_RECORD_DATE"

    res_stale = rec.record_usd_rate_map(
        transport=_patched_transport({rec.TREASURY_RATES_URL: stale_2001}),
        clock=_fixed_clock(FIXED_TS_MS),
        out_dir=tmp_path / "stale_out",
        data_dir=tmp_path / "stale_data",
    )
    assert res_stale["status"] == "DEGRADED"
    assert any(e["code"] == "STALE_TBILL_RECORD_DATE" for e in res_stale["errors"])


# ===========================================================================
# 2. All 6 Accounting & Safety Bugs in `apex/fund/live_edge_paper_trader.py`
# ===========================================================================


def _empty_scan(**overrides: Any) -> dict[str, Any]:
    base = {
        "as_of_utc": "2026-11-29T00:00:00Z",
        "cross_venue_funding_spreads": [],
        "hyperliquid_funding_opps": [],
        "hyperliquid_oracle_dislocations": [],
        "hyperliquid_spot_perp_basis": [],
        "solana_dex_arbs": [],
        "polymarket_dutch_book": [],
        "polymarket_catalysts": [],
    }
    base.update(overrides)
    return base


def test_lept_bug1_xarb_strict_hedged_pair_no_triple_leg_no_same_side_and_exact_split(tmp_path: Path):
    t0 = dt.datetime(2026, 11, 29, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(hours=24)
    scan = _empty_scan(
        cross_venue_funding_spreads=[
            {"symbol": "HYPE", "ext_venue": "Binance", "hl_ann_pct": 50.0, "ext_ann_pct": 10.0, "spread_ann_pct": 40.0, "action": "SHORT HL / LONG BINANCE", "breakeven_days": 2.0},
            {"symbol": "HYPE", "ext_venue": "Bybit", "hl_ann_pct": 50.0, "ext_ann_pct": 15.0, "spread_ann_pct": 35.0, "action": "SHORT HL / LONG BYBIT", "breakeven_days": 2.5},
        ]
    )
    plan = {
        "tickets": [
            {"vector": "CROSS_VENUE_FUNDING_ARB", "venue": "hyperliquid", "symbol": "HYPE", "side": "short", "notional_usd": "10000.00", "est_one_way_cost_bp": 6.5},
            {"vector": "CROSS_VENUE_FUNDING_ARB", "venue": "binance", "symbol": "HYPE", "side": "long", "notional_usd": "10000.00", "est_one_way_cost_bp": 7.0},
            # Duplicate 3rd leg on Bybit for same coin MUST be rejected!
            {"vector": "CROSS_VENUE_FUNDING_ARB", "venue": "hyperliquid", "symbol": "HYPE", "side": "short", "notional_usd": "10000.00", "est_one_way_cost_bp": 6.5},
            {"vector": "CROSS_VENUE_FUNDING_ARB", "venue": "bybit", "symbol": "HYPE", "side": "long", "notional_usd": "10000.00", "est_one_way_cost_bp": 7.0},
            # Malformed two-long pair on BADCOIN MUST be rejected!
            {"vector": "CROSS_VENUE_FUNDING_ARB", "venue": "hyperliquid", "symbol": "BADCOIN", "side": "long", "notional_usd": "10000.00", "est_one_way_cost_bp": 6.5},
            {"vector": "CROSS_VENUE_FUNDING_ARB", "venue": "binance", "symbol": "BADCOIN", "side": "long", "notional_usd": "10000.00", "est_one_way_cost_bp": 7.0},
            # Orphan single leg MUST be rejected!
            {"vector": "CROSS_VENUE_FUNDING_ARB", "venue": "hyperliquid", "symbol": "ORPHAN", "side": "short", "notional_usd": "10000.00", "est_one_way_cost_bp": 6.5},
        ]
    }
    marks = {
        "HYPE": {"mark_px": Decimal("25.00"), "oracle_px": Decimal("25.00"), "ret_24h_pct": Decimal("0"), "day_vol_usd": Decimal("1000000"), "oi_usd": Decimal("1000000"), "funding_ann_pct": Decimal("0")},
        "BADCOIN": {"mark_px": Decimal("10.00"), "oracle_px": Decimal("10.00"), "ret_24h_pct": Decimal("0"), "day_vol_usd": Decimal("1000000"), "oi_usd": Decimal("1000000"), "funding_ann_pct": Decimal("0")},
        "ORPHAN": {"mark_px": Decimal("5.00"), "oracle_px": Decimal("5.00"), "ret_24h_pct": Decimal("0"), "day_vol_usd": Decimal("1000000"), "oi_usd": Decimal("1000000"), "funding_ann_pct": Decimal("0")},
    }
    b0 = LEPT.run_live_edge_book_tick(tmp_path, edge_scan=scan, router_plan=plan, live_marks=marks, fetch_live_prices=False, now_utc=t0)
    xarb_open = [p for p in b0["open_positions"] if p["vector"] == "CROSS_VENUE_FUNDING_ARB"]
    assert len(xarb_open) == 2
    assert {p["coin"] for p in xarb_open} == {"HYPE"}
    assert {p["side"] for p in xarb_open} == {"long", "short"}
    assert {p["venue"] for p in xarb_open} == {"hyperliquid", "binance"}
    assert all(p["live_funding_ann_pct"] == 20.0 for p in xarb_open)

    # Tick 24h later: exact 1.0x pair funding = $10,000 * 40% * (24/8760) = $10.96 ($5.48 per leg, NOT $21.92!)
    b1 = LEPT.run_live_edge_book_tick(tmp_path, edge_scan=scan, router_plan={"tickets": []}, live_marks=marks, fetch_live_prices=False, now_utc=t1)
    assert b1["exact_conservation_residual_usd"] == "0.00"
    xarb_1 = [p for p in b1["open_positions"] if p["vector"] == "CROSS_VENUE_FUNDING_ARB"]
    assert all(p["live_funding_ann_pct"] == 20.0 for p in xarb_1)
    assert Decimal(b1["accrued_funding_usd"]) == Decimal("10.96")

    # Legacy pre-existing 3-leg book on disk divides by 3 legs so combined accrual NEVER exceeds 1.0x spread
    leg_dir = tmp_path / "legacy3"
    st_dir = leg_dir / "state" / "paper" / "live_edge_book"
    st_dir.mkdir(parents=True, exist_ok=True)
    (st_dir / "book_state.json").write_text(json.dumps({
        "schema_version": LEPT.SCHEMA_VERSION, "execution_mode": LEPT.EXECUTION_MODE, "live_order_capable": False,
        "started_utc": "2026-11-29T00:00:00Z", "as_of_utc": "2026-11-29T00:00:00Z", "ticks": 1,
        "starting_capital_usd": "200000.00", "realized_pnl_usd": "0.00", "accrued_funding_usd": "0.00",
        "unrealized_pnl_usd": "0.00", "total_fees_usd": "0.00", "extracted_profit_vault_usd": "0.00",
        "partial_harvests_count": 0, "nav_usd": "200000.00", "wins": 0, "losses": 0,
        "open_positions": [
            {"position_id": "p1", "vector": "CROSS_VENUE_FUNDING_ARB", "venue": "hyperliquid", "symbol": "HYPE", "coin": "HYPE", "side": "short", "notional_usd": "10000.00", "qty": "400", "entry_fill_px": "25.0", "mark_px": "25.0", "entry_basis_bp": "0.00", "one_way_cost_bp": 6.5, "entry_fee_usd": "0.00", "funding_earned_usd": "0.00", "xarb_key": "HYPE:BINANCE", "opened_utc": "2026-11-29T00:00:00Z"},
            {"position_id": "p2", "vector": "CROSS_VENUE_FUNDING_ARB", "venue": "binance", "symbol": "HYPE", "coin": "HYPE", "side": "long", "notional_usd": "10000.00", "qty": "400", "entry_fill_px": "25.0", "mark_px": "25.0", "entry_basis_bp": "0.00", "one_way_cost_bp": 7.0, "entry_fee_usd": "0.00", "funding_earned_usd": "0.00", "xarb_key": "HYPE:BINANCE", "opened_utc": "2026-11-29T00:00:00Z"},
            {"position_id": "p3", "vector": "CROSS_VENUE_FUNDING_ARB", "venue": "bybit", "symbol": "HYPE", "coin": "HYPE", "side": "long", "notional_usd": "10000.00", "qty": "400", "entry_fill_px": "25.0", "mark_px": "25.0", "entry_basis_bp": "0.00", "one_way_cost_bp": 7.0, "entry_fee_usd": "0.00", "funding_earned_usd": "0.00", "xarb_key": "HYPE:BINANCE", "opened_utc": "2026-11-29T00:00:00Z"},
        ],
        "closed_trades": [], "equity_curve": [],
    }), encoding="utf-8")
    b_leg = LEPT.run_live_edge_book_tick(leg_dir, edge_scan=scan, router_plan={"tickets": []}, live_marks=marks, fetch_live_prices=False, now_utc=t1)
    assert Decimal(b_leg["accrued_funding_usd"]) <= Decimal("10.98")
    # W53: a 3-leg stack is not a delta-neutral pair: it accrues $0.00 (no 1/3 split) and every leg is flattened
    assert Decimal(b_leg["accrued_funding_usd"]) == Decimal("0.00")
    assert b_leg["open_positions"] == []
    assert {c["exit_reason"] for c in b_leg["closed_trades"]} == {"XARB_STACKED_LEGS_3_FLATTENED"}
    assert b_leg["exact_conservation_residual_usd"] == "0.00"


def test_lept_bug2_missing_xarb_spread_zeros_funding_and_fires_convergence_exit(tmp_path: Path):
    t0 = dt.datetime(2026, 11, 29, 0, 0, tzinfo=timezone.utc)
    scan_open = _empty_scan(
        cross_venue_funding_spreads=[
            {"symbol": "HYPE", "ext_venue": "Binance", "hl_ann_pct": 510.0, "ext_ann_pct": 10.0, "spread_ann_pct": 500.0, "action": "SHORT HL / LONG BINANCE", "breakeven_days": 0.2},
        ]
    )
    plan = {
        "tickets": [
            {"vector": "CROSS_VENUE_FUNDING_ARB", "venue": "hyperliquid", "symbol": "HYPE", "side": "short", "notional_usd": "10000.00", "est_one_way_cost_bp": 6.5},
            {"vector": "CROSS_VENUE_FUNDING_ARB", "venue": "binance", "symbol": "HYPE", "side": "long", "notional_usd": "10000.00", "est_one_way_cost_bp": 7.0},
        ]
    }
    marks = {"HYPE": {"mark_px": Decimal("25.00"), "oracle_px": Decimal("25.00"), "ret_24h_pct": Decimal("0"), "day_vol_usd": Decimal("1000000"), "oi_usd": Decimal("1000000"), "funding_ann_pct": Decimal("0")}}
    LEPT.run_live_edge_book_tick(tmp_path, edge_scan=scan_open, router_plan=plan, live_marks=marks, fetch_live_prices=False, now_utc=t0)

    # 30 minutes later: HYPE dropped off the top list -> rate MUST zero out & mark stale (zero phantom funding!)
    b1 = LEPT.run_live_edge_book_tick(tmp_path, edge_scan=_empty_scan(), router_plan={"tickets": []}, live_marks=marks, fetch_live_prices=False, now_utc=t0 + timedelta(minutes=30))
    assert b1["accrued_funding_usd"] == "0.00"
    assert len(b1["open_positions"]) == 2
    assert all(p["live_funding_ann_pct"] == 0.0 and p["funding_rate_stale"] is True for p in b1["open_positions"])

    # 90 minutes after open: convergence exit MUST fire and close BOTH legs!
    b2 = LEPT.run_live_edge_book_tick(tmp_path, edge_scan=_empty_scan(), router_plan={"tickets": []}, live_marks=marks, fetch_live_prices=False, now_utc=t0 + timedelta(minutes=90))
    assert b2["open_positions"] == []
    assert b2["closed_trades_count"] == 2
    assert b2["accrued_funding_usd"] == "0.00"
    assert all(c["exit_reason"] == "SPREAD_CONVERGED_OR_STALE" for c in b2["closed_trades"])
    assert b2["exact_conservation_residual_usd"] == "0.00"


def test_lept_bug3_adverse_funding_is_negative_never_abs_fake_profit(tmp_path: Path):
    t0 = dt.datetime(2026, 11, 29, 0, 0, tzinfo=timezone.utc)
    scan_open = _empty_scan(
        cross_venue_funding_spreads=[
            {"symbol": "HYPE", "ext_venue": "Binance", "hl_ann_pct": 60.0, "ext_ann_pct": 10.0, "spread_ann_pct": 50.0, "action": "SHORT HL / LONG BINANCE", "breakeven_days": 2.0},
        ]
    )
    plan = {
        "tickets": [
            {"vector": "CROSS_VENUE_FUNDING_ARB", "venue": "hyperliquid", "symbol": "HYPE", "side": "short", "notional_usd": "10000.00", "est_one_way_cost_bp": 6.5},
            {"vector": "CROSS_VENUE_FUNDING_ARB", "venue": "binance", "symbol": "HYPE", "side": "long", "notional_usd": "10000.00", "est_one_way_cost_bp": 7.0},
        ]
    }
    marks = {"HYPE": {"mark_px": Decimal("25.00"), "oracle_px": Decimal("25.00"), "ret_24h_pct": Decimal("0"), "day_vol_usd": Decimal("1000000"), "oi_usd": Decimal("1000000"), "funding_ann_pct": Decimal("0")}}
    LEPT.run_live_edge_book_tick(tmp_path, edge_scan=scan_open, router_plan=plan, live_marks=marks, fetch_live_prices=False, now_utc=t0)

    # Funding flips violently adverse: HL = -20%, Binance = +30% -> spread = -50% against SHORT HL / LONG BINANCE!
    scan_adverse = _empty_scan(
        cross_venue_funding_spreads=[
            {"symbol": "HYPE", "ext_venue": "Binance", "hl_ann_pct": -20.0, "ext_ann_pct": 30.0, "spread_ann_pct": -50.0, "action": "LONG HL / SHORT BINANCE", "breakeven_days": 2.0},
        ]
    )
    b1 = LEPT.run_live_edge_book_tick(tmp_path, edge_scan=scan_adverse, router_plan={"tickets": []}, live_marks=marks, fetch_live_prices=False, now_utc=t0 + timedelta(hours=24))
    assert Decimal(b1["accrued_funding_usd"]) < Decimal("0")
    # Exact 24h adverse carry on $10k pair at -50%/yr = -$13.70 (-$6.85 per leg)
    assert Decimal(b1["accrued_funding_usd"]) == Decimal("-13.70")
    assert b1["open_positions"] == []
    assert all(c["exit_reason"] == "SPREAD_REVERSED_ADVERSE" for c in b1["closed_trades"])
    assert b1["exact_conservation_residual_usd"] == "0.00"


def test_lept_bug4_no_phantom_hl_basis_credited_to_binance_or_bybit_legs(tmp_path: Path):
    t0 = dt.datetime(2026, 11, 29, 0, 0, tzinfo=timezone.utc)
    scan = _empty_scan(
        cross_venue_funding_spreads=[
            {"symbol": "HYPE", "ext_venue": "Binance", "hl_ann_pct": 50.0, "ext_ann_pct": 10.0, "spread_ann_pct": 40.0, "action": "SHORT HL / LONG BINANCE", "breakeven_days": 2.0},
        ]
    )
    plan = {
        "tickets": [
            {"vector": "CROSS_VENUE_FUNDING_ARB", "venue": "hyperliquid", "symbol": "HYPE", "side": "short", "notional_usd": "10000.00", "est_one_way_cost_bp": 6.5},
            {"vector": "CROSS_VENUE_FUNDING_ARB", "venue": "binance", "symbol": "HYPE", "side": "long", "notional_usd": "10000.00", "est_one_way_cost_bp": 7.0},
        ]
    }
    # HL mark is +400bp above oracle; no separate Binance mark feed
    marks0 = {"HYPE": {"mark_px": Decimal("26.00"), "oracle_px": Decimal("25.00"), "ret_24h_pct": Decimal("0"), "day_vol_usd": Decimal("1000000"), "oi_usd": Decimal("1000000"), "funding_ann_pct": Decimal("0")}}
    b0 = LEPT.run_live_edge_book_tick(tmp_path, edge_scan=scan, router_plan=plan, live_marks=marks0, fetch_live_prices=False, now_utc=t0)
    by_v0 = {p["venue"]: p for p in b0["open_positions"]}
    assert Decimal(by_v0["hyperliquid"]["entry_basis_bp"]) == Decimal("400.00")
    assert Decimal(by_v0["binance"]["entry_basis_bp"]) == Decimal("0.00")

    # HL mark converges to oracle ($25.00): HL short leg gains +$400 basis PnL, Binance long leg MUST stay $0.00!
    marks1 = {"HYPE": {"mark_px": Decimal("25.00"), "oracle_px": Decimal("25.00"), "ret_24h_pct": Decimal("0"), "day_vol_usd": Decimal("1000000"), "oi_usd": Decimal("1000000"), "funding_ann_pct": Decimal("0")}}
    b1 = LEPT.run_live_edge_book_tick(tmp_path, edge_scan=scan, router_plan={"tickets": []}, live_marks=marks1, fetch_live_prices=False, now_utc=t0 + timedelta(minutes=30))
    by_v1 = {p["venue"]: p for p in b1["open_positions"]}
    assert Decimal(by_v1["hyperliquid"]["unrealized_pnl_usd"]) == Decimal("400.00")
    assert Decimal(by_v1["binance"]["unrealized_pnl_usd"]) == Decimal("0.00")
    assert b1["exact_conservation_residual_usd"] == "0.00"

    # When Binance DOES supply its own venue mark/oracle, Binance leg tracks ONLY Binance's own basis (independent of HL)
    ven_dir = tmp_path / "own_venue_marks"
    marks_v0 = {
        "HYPE": {"mark_px": Decimal("26.00"), "oracle_px": Decimal("25.00"), "ret_24h_pct": Decimal("0"), "day_vol_usd": Decimal("1000000"), "oi_usd": Decimal("1000000"), "funding_ann_pct": Decimal("0")},
        "BINANCE:HYPE": {"mark_px": Decimal("25.25"), "oracle_px": Decimal("25.00")},
    }
    LEPT.run_live_edge_book_tick(ven_dir, edge_scan=scan, router_plan=plan, live_marks=marks_v0, fetch_live_prices=False, now_utc=t0)
    marks_v1 = {
        "HYPE": {"mark_px": Decimal("26.00"), "oracle_px": Decimal("25.00"), "ret_24h_pct": Decimal("0"), "day_vol_usd": Decimal("1000000"), "oi_usd": Decimal("1000000"), "funding_ann_pct": Decimal("0")},
        "BINANCE:HYPE": {"mark_px": Decimal("25.00"), "oracle_px": Decimal("25.00")},
    }
    bv1 = LEPT.run_live_edge_book_tick(ven_dir, edge_scan=scan, router_plan={"tickets": []}, live_marks=marks_v1, fetch_live_prices=False, now_utc=t0 + timedelta(minutes=30))
    by_vv1 = {p["venue"]: p for p in bv1["open_positions"]}
    assert Decimal(by_vv1["hyperliquid"]["unrealized_pnl_usd"]) == Decimal("0.00")
    assert Decimal(by_vv1["binance"]["unrealized_pnl_usd"]) == Decimal("-100.00")
    assert bv1["exact_conservation_residual_usd"] == "0.00"


def test_lept_bug5_truncation_amnesia_preserves_cumulative_family_pnl_and_bandit(tmp_path: Path):
    st_dir = tmp_path / "state" / "paper" / "live_edge_book"
    st_dir.mkdir(parents=True, exist_ok=True)
    # 45 recent SOLANA_DEX_ATOMIC_ARB trades completely evict the earlier -$300 MOMENTUM_BREAKOUT loss from closed_trades[:40]
    recent_45 = [
        {
            "position_id": f"sol-{i}",
            "vector": "SOLANA_DEX_ATOMIC_ARB",
            "venue": "solana",
            "symbol": "SOL",
            "side": "atomic_split",
            "notional_usd": "1000.00",
            "closed_utc": "2026-11-28T00:00:00Z",
            "price_pnl_usd": "3.00",
            "funding_earned_usd": "0.00",
            "fees_paid_usd": "1.00",
            "net_pnl_usd": "2.00",
            "exit_reason": "ATOMIC_JITO_SETTLED_30.00bp",
            "is_partial_harvest": False,
        }
        for i in range(45)
    ]
    (st_dir / "book_state.json").write_text(json.dumps({
        "schema_version": LEPT.SCHEMA_VERSION,
        "execution_mode": LEPT.EXECUTION_MODE,
        "live_order_capable": False,
        "started_utc": "2026-11-25T00:00:00Z",
        "as_of_utc": "2026-11-29T00:00:00Z",
        "ticks": 50,
        "starting_capital_usd": "200000.00",
        "realized_pnl_usd": "-165.00",
        "accrued_funding_usd": "0.00",
        "unrealized_pnl_usd": "0.00",
        "total_fees_usd": "45.00",
        "extracted_profit_vault_usd": "0.00",
        "partial_harvests_count": 0,
        "nav_usd": "199790.00",
        "wins": 45,
        "losses": 1,
        "total_closed_trades_count": 46,
        "family_closed_totals": {
            "MOMENTUM_BREAKOUT": {"closed_count": 1, "partial_harvests_count": 0, "funding_usd": "0.00", "net_pnl_usd": "-300.00", "realized_price_pnl_usd": "-300.00", "fees_paid_usd": "0.00", "wins": 0, "losses": 1},
            "SOLANA_DEX_ATOMIC_ARB": {"closed_count": 45, "partial_harvests_count": 0, "funding_usd": "0.00", "net_pnl_usd": "90.00", "realized_price_pnl_usd": "135.00", "fees_paid_usd": "45.00", "wins": 45, "losses": 0},
        },
        "open_positions": [],
        "closed_trades": recent_45[:40],
        "equity_curve": [],
    }), encoding="utf-8")

    # Strong momentum breakout signal on HYPE MUST still be blocked (0.00x bleeder scale) even though closed_trades[:40] has 0 momentum rows!
    marks = {"HYPE": {"mark_px": Decimal("25.0"), "oracle_px": Decimal("25.0"), "ret_24h_pct": Decimal("12.0"), "day_vol_usd": Decimal("50000000"), "oi_usd": Decimal("10000000"), "funding_ann_pct": Decimal("5.0")}}
    b = LEPT.run_live_edge_book_tick(tmp_path, edge_scan=_empty_scan(), router_plan={"tickets": []}, live_marks=marks, fetch_live_prices=False, now_utc=dt.datetime(2026, 11, 29, 1, 0, tzinfo=timezone.utc))
    assert not any(p["vector"] == "MOMENTUM_BREAKOUT" for p in b["open_positions"])
    assert len(b["closed_trades"]) <= 40
    assert b["closed_trades_count"] == 46
    fam_by_name = {f["family"]: f for f in b["by_family"]}
    assert fam_by_name["MOMENTUM_BREAKOUT"]["net_pnl_usd"] == "-300.00"
    assert fam_by_name["MOMENTUM_BREAKOUT"]["bandit_scale"] == 0.0
    assert fam_by_name["MOMENTUM_BREAKOUT"]["promotion_status"] == "THROTTLED_BLEEDER"
    assert fam_by_name["SOLANA_DEX_ATOMIC_ARB"]["closed_count"] == 45
    assert fam_by_name["SOLANA_DEX_ATOMIC_ARB"]["net_pnl_usd"] == "90.00"


def test_lept_bug6_tp50_partial_harvest_does_not_double_count_closed_trades_or_promotion(tmp_path: Path):
    t0 = dt.datetime(2026, 11, 29, 0, 0, tzinfo=timezone.utc)
    plan = {
        "tickets": [
            {"vector": "MOMENTUM_BREAKOUT", "venue": "hyperliquid", "symbol": "HYPE", "side": "long", "notional_usd": "10000.00", "est_one_way_cost_bp": 6.5},
        ]
    }
    marks0 = {"HYPE": {"mark_px": Decimal("25.00"), "oracle_px": Decimal("25.00"), "ret_24h_pct": Decimal("0"), "day_vol_usd": Decimal("1000000"), "oi_usd": Decimal("1000000"), "funding_ann_pct": Decimal("0")}}
    b0 = LEPT.run_live_edge_book_tick(tmp_path, edge_scan=_empty_scan(), router_plan=plan, live_marks=marks0, fetch_live_prices=False, now_utc=t0)
    assert len(b0["open_positions"]) == 1

    # Tick 1: +260 bp triggers TP50 partial harvest -> MUST NOT increment closed_trades_count, wins, losses, or family closed_count!
    marks1 = copy.deepcopy(marks0)
    marks1["HYPE"]["mark_px"] = Decimal("25.65")
    b1 = LEPT.run_live_edge_book_tick(tmp_path, edge_scan=_empty_scan(), router_plan={"tickets": []}, live_marks=marks1, fetch_live_prices=False, now_utc=t0 + timedelta(hours=1))
    assert b1["exact_conservation_residual_usd"] == "0.00"
    assert b1["partial_harvests_count"] == 1
    assert b1["closed_trades_count"] == 0
    assert b1["wins"] == 0 and b1["losses"] == 0
    fam1 = {f["family"]: f for f in b1["by_family"]}["MOMENTUM_BREAKOUT"]
    assert fam1["closed_count"] == 0
    assert fam1["promotion_status"] != "OUTPERFORMING"

    # Tick 2: +420 bp triggers final close -> entire parent trade counts as 1 closed trade (NOT 2!)
    marks2 = copy.deepcopy(marks0)
    marks2["HYPE"]["mark_px"] = Decimal("26.06")
    b2 = LEPT.run_live_edge_book_tick(tmp_path, edge_scan=_empty_scan(), router_plan={"tickets": []}, live_marks=marks2, fetch_live_prices=False, now_utc=t0 + timedelta(hours=2))
    assert b2["exact_conservation_residual_usd"] == "0.00"
    assert b2["open_positions"] == []
    assert b2["partial_harvests_count"] == 1
    assert b2["closed_trades_count"] == 1
    assert b2["wins"] == 1 and b2["losses"] == 0
    fam2 = {f["family"]: f for f in b2["by_family"]}["MOMENTUM_BREAKOUT"]
    assert fam2["closed_count"] == 1
    # Promotion gate requires >= 2 independent closed trades -> single TP50+close MUST NOT inflate into OUTPERFORMING!
    assert fam2["promotion_status"] == "POSITIVE_LIVE"


# ===========================================================================
# 3. `bubblemap_alpha` HTTP 502 Fail-Closed
# ===========================================================================


def test_bubblemap_http_502_fails_closed_never_clean_perp_eligible(tmp_path: Path):
    def _mock_http_502(url: str, _timeout_s: float) -> Any:
        if "/api/tokens/launches" in url:
            return {
                "launches": [
                    {"mint": "MINT502AAA", "symbol": "BAD502", "dex": "Raydium", "priceUsd": 0.05, "volume": 150_000, "liquidity": 35_000, "marketCap": 250_000, "change1h": 10.0, "change24h": 30.0},
                ]
            }
        if "/api/tokens/authorities" in url:
            raise urllib.error.HTTPError(url, 502, "Bad Gateway", hdrs=None, fp=None)
        if "/clusters" in url:
            return {}
        return {}

    out = BM.run_bubblemap_cluster_scan(tmp_path, write=True, live=False, http_get=_mock_http_502)
    shield = out["hl_perp_solana_shield"]
    assert len(shield) == 6
    for row in shield:
        assert row["authorities_checked"] is False
        assert row["rug_shield_veto"] is True
        assert row["status"] == "AUTHORITIES_UNVERIFIED"
        assert row["status"] != "CLEAN_PERP_ELIGIBLE"
    assert len(out["vetoed_hl_symbols"]) == 6
    assert out["counts"]["hl_perp_vetoed"] == 6
    # Launch whose authority check failed 502 MUST also fail closed to RUG_SHIELD_VETO!
    assert out["extraction_targets"] == []
    assert any(r["symbol"] == "BAD502" and r["signal"] == "RUG_SHIELD_VETO" and "AUTHORITIES_UNVERIFIED" in r["risk_flags"] for r in out["rug_vetoes"])


def test_bubblemap_verified_clean_authorities_stay_clean_perp_eligible(tmp_path: Path):
    def _mock_http_ok(url: str, _timeout_s: float) -> Any:
        if "/api/tokens/launches" in url:
            return {"launches": []}
        if "/api/tokens/authorities" in url:
            return {"mintAuthority": None, "freezeAuthority": None, "token2022": False}
        if "/clusters" in url:
            return {"bundles": {"links": []}, "transfers": {"links": []}, "relays": {"routes": []}}
        return {}

    out = BM.run_bubblemap_cluster_scan(tmp_path, write=False, live=False, http_get=_mock_http_ok)
    assert all(r["authorities_checked"] is True and r["rug_shield_veto"] is False and r["status"] == "CLEAN_PERP_ELIGIBLE" for r in out["hl_perp_solana_shield"])
    assert out["vetoed_hl_symbols"] == []


# ===========================================================================
# 4. `onchain_mev` Kamino >= 1.0 bp Flash Fee Floor (Hard Line #3)
# ===========================================================================


def test_onchain_mev_kamino_enforces_1bp_floor_never_0bp(tmp_path: Path):
    sol_pairs = [
        # Spread = (100.095 - 100.0) / 100.0 = 9.5 bp; DEX fees = 5bp (raydium) + 4bp (orca) = 9.0bp.
        # Under buggy 0bp Kamino: 9.5 > 9.0 looks profitable; under verified >= 1.0bp Kamino: 9.5 < 10.0 is NOT profitable!
        {"chainId": "solana", "dexId": "raydium", "pairAddress": "sol_p1", "baseToken": {"symbol": "SOL"}, "quoteToken": {"symbol": "USDC"}, "priceUsd": "100.000", "liquidity": {"usd": 2_000_000}, "volume": {"h24": 5_000_000}},
        {"chainId": "solana", "dexId": "orca", "pairAddress": "sol_p2", "baseToken": {"symbol": "SOL"}, "quoteToken": {"symbol": "USDC"}, "priceUsd": "100.095", "liquidity": {"usd": 2_000_000}, "volume": {"h24": 5_000_000}},
    ]
    parsed_kam = MEV.parse_dex_atomic_flash_arbs(
        sol_pairs,
        chain_id="solana",
        flash_lender="solana_kamino",
        flash_fee_bp=0.0,  # caller attempts 0.0 bp -> MUST be clamped to >= 1.0 bp!
        gas_usd=0.01,
        builder_tip_share=0.50,
        channel="jito_bundle",
        min_liq_usd=250_000.0,
        as_of_ms=FIXED_TS_MS,
    )
    assert len(parsed_kam["opportunities"]) == 1
    opp = parsed_kam["opportunities"][0]
    assert opp["flash_fee_bp"] >= 1.0
    assert opp["total_fee_bp"] == pytest.approx(10.0, abs=0.01)
    assert opp["executable_now"] is False

    # MarginFi V2 still legitimately allows 0.0 bp
    parsed_mfi = MEV.parse_dex_atomic_flash_arbs(
        sol_pairs,
        chain_id="solana",
        flash_lender="solana_marginfi",
        flash_fee_bp=0.0,
        gas_usd=0.01,
        builder_tip_share=0.50,
        channel="jito_bundle",
        min_liq_usd=250_000.0,
        as_of_ms=FIXED_TS_MS,
    )
    assert parsed_mfi["opportunities"][0]["flash_fee_bp"] == 0.0

    # Full scan run_onchain_mev_scan enforces >= 1.0 bp on Solana Kamino & liquidation radar, with zero "Kamino 0bp" strings
    def _mock_get(url: str, _timeout_s: float) -> Any:
        if "dex/tokens/" in url:
            return {"pairs": sol_pairs}
        return {"pairs": []}

    def _mock_post(_url: str, payload: Mapping[str, Any], _timeout_s: float) -> Any:
        m = payload.get("method")
        if m == "eth_blockNumber":
            return {"result": "0x100"}
        if m == "eth_gasPrice":
            return {"result": "0x5f5e100"}
        if m == "eth_call":
            return {"result": "0x" + "0" * 63 + "1"}
        return {}

    res = MEV.run_onchain_mev_scan(tmp_path, write=True, live=False, http_get=_mock_get, http_post=_mock_post)
    assert all(o["flash_fee_bp"] >= 1.0 for o in res["solana_kamino_jito_arbs"])
    kam_liq = next(r for r in res["defi_liquidation_oev_radar"] if r["chain"] == "solana")
    assert kam_liq["flashloan_fee_bp"] >= 1.0
    raw_json = json.dumps(res, allow_nan=False)
    assert "Kamino 0bp" not in raw_json


# ===========================================================================
# 5. War Room DEFCON Sync in `apex/app/static/v2/app.js`
# ===========================================================================


def test_war_room_defcon_syncs_with_intel_summary_and_alert_triage_and_escapes_xss(tmp_path: Path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")

    harness = tmp_path / "run_warroom_defcon_vm.js"
    harness.write_text(
        r"""
const fs = require("fs");
const vm = require("vm");
const appCode = fs.readFileSync(process.argv[2], "utf8");

function makeEl(id) {
  return {
    id, tagName: "DIV", innerHTML: "", textContent: "", value: "", content: "", className: "",
    dataset: {}, style: { setProperty() {} }, hidden: false,
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    setAttribute() {}, getAttribute: () => null, addEventListener() {},
    querySelector: () => null, querySelectorAll: () => [],
    appendChild() {}, focus() {}, closest: () => null,
  };
}
const els = new Map();
function getEl(sel) { if (!els.has(sel)) els.set(sel, makeEl(sel)); return els.get(sel); }
getEl('meta[name="apex-role"]').content = "owner";
const loc = { hash: "#/risk/warroom", pathname: "/v2/", search: "", origin: "http://127.0.0.1:8765", protocol: "http:" };
const sb = {
  window: { location: loc, addEventListener() {}, removeEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {} }), navigator: {}, history: { replaceState() {}, pushState() {} }, innerWidth: 1280 },
  document: { documentElement: makeEl("html"), body: makeEl("body"), getElementById: (id) => getEl("#" + id), querySelector: (sel) => getEl(sel), querySelectorAll: () => [], addEventListener() {}, createElement: (tag) => makeEl(tag), dispatchEvent() {} },
  location: loc, localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  navigator: { clipboard: { writeText: () => Promise.resolve() } },
  fetch: () => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}), text: () => Promise.resolve("") }),
  setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {}, requestAnimationFrame: () => 0,
  URLSearchParams, console,
};
sb.window.document = sb.document; sb.window.localStorage = sb.localStorage; sb.globalThis = sb;
vm.createContext(sb);
vm.runInContext(appCode + '\nglobalThis.__app = { DATA, keyOf, warRoomHtml, resolveWarRoomDefcon };', sb, { filename: "app.js" });

function renderScenario(mn, ov, ks) {
  sb.__app.DATA[sb.__app.keyOf("/api/war-room")] = { body: { ai_council: {}, go_live: {} }, at: Date.now() };
  sb.__app.DATA[sb.__app.keyOf("/api/mainnet")] = { body: mn, at: Date.now() };
  sb.__app.DATA[sb.__app.keyOf("/api/overview")] = { body: ov, at: Date.now() };
  sb.__app.DATA[sb.__app.keyOf("/api/kill_status")] = { body: ks || {}, at: Date.now() };
  return {
    resolved: sb.__app.resolveWarRoomDefcon(mn, ov, ks || {}),
    html: sb.__app.warRoomHtml(),
  };
}

const out = {
  nominal: renderScenario(
    { armed: false, halt: false, flatten: false },
    { intel_summary: { present: true, defcon: "DEFCON_5_CALM", status: "OK" }, alert_triage: { live_crit_count: 0, actionable_live: [] } }
  ),
  intel_defcon1: renderScenario(
    { armed: false, halt: false, flatten: false },
    { intel_summary: { present: true, defcon: "DEFCON_1_EMERGENCY", status: "CRIT" }, alert_triage: { live_crit_count: 0, actionable_live: [] } }
  ),
  intel_headline_defcon3: renderScenario(
    { armed: false, halt: false, flatten: false },
    { intel_workbench: { intel_summary: { present: true, headline: "DEFCON_3_ELEVATED · TIGHTEN_LEVERAGE", status: "WARN" } }, alert_triage: { live_crit_count: 0, actionable_live: [] } }
  ),
  testnet_flatten: renderScenario(
    { armed: false, halt: false, flatten: false },
    { intel_summary: { present: true, defcon: "DEFCON_5_CALM", status: "OK" }, alert_triage: { live_crit_count: 1, actionable_live: [{ severity: "CRIT", scope: "testnet", label: "FLATTEN · stack_core/testnet", summary: "FLATTEN active" }] } }
  ),
  live_crit_alerts: renderScenario(
    { armed: false, halt: false, flatten: false },
    { intel_summary: { present: true, defcon: "DEFCON_5_CALM", status: "OK" }, alert_triage: { live_crit_count: 2, actionable_live: [{ severity: "CRIT", scope: "market", label: "HIP-3 dislocation", summary: "300bp" }, { severity: "CRIT", scope: "system", label: "Health check", summary: "bad" }] } }
  ),
  mainnet_flatten_with_intel: renderScenario(
    { armed: true, halt: false, flatten: true },
    { intel_summary: { present: true, defcon: "DEFCON_2_SEVERE", status: "CRIT" }, alert_triage: { live_crit_count: 1, actionable_live: [{ severity: "CRIT", scope: "mainnet", label: "FLATTEN · mainnet", summary: "mainnet flatten" }] } }
  ),
  simulated_ignored: renderScenario(
    { armed: false, halt: false, flatten: false },
    { intel_summary: { present: true, is_simulated: true, defcon: "DEFCON_1_EMERGENCY", status: "CRIT" }, alert_triage: { live_crit_count: 0, actionable_live: [] } }
  ),
  xss_payload: renderScenario(
    { armed: false, halt: false, flatten: false },
    { intel_summary: { present: true, defcon: "DEFCON_1_EMERGENCY", headline: '<script>alert(1)</script>' }, alert_triage: { live_crit_count: 1, actionable_live: [{ severity: "CRIT", scope: "testnet", label: '<img src=x onerror=alert(2)>', summary: "crit" }] } }
  ),
};
process.stdout.write(JSON.stringify(out));
""",
        encoding="utf-8",
    )
    proc = subprocess.run([node, str(harness), str(APP_JS)], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    res = json.loads(proc.stdout)

    # 1. Truly nominal -> DEFCON 5
    assert res["nominal"]["resolved"]["defcon"]["level"] == 5
    assert "DEFCON 5 · NOMINAL · SAFE LOCK" in res["nominal"]["html"]

    # 2. Live intel DEFCON_1 -> NEVER DEFCON 5 NOMINAL; clearly labeled MARKET INTEL + MAINNET SAFE LOCK
    assert res["intel_defcon1"]["resolved"]["defcon"]["level"] == 1
    assert res["intel_defcon1"]["resolved"]["defcon"]["source"] == "market-intel"
    assert "DEFCON 1 · MARKET INTEL EMERGENCY · MAINNET SAFE LOCK" in res["intel_defcon1"]["html"]
    assert "DEFCON 5" not in res["intel_defcon1"]["html"]

    # 3. Live intel DEFCON_3 parsed from headline (data.py schema) -> DEFCON 3 WARN, NEVER DEFCON 5
    assert res["intel_headline_defcon3"]["resolved"]["defcon"]["level"] == 3
    assert res["intel_headline_defcon3"]["resolved"]["defcon"]["cls"] == "warn"
    assert "DEFCON 3 · MARKET INTEL ELEVATED · MAINNET SAFE LOCK" in res["intel_headline_defcon3"]["html"]
    assert "DEFCON 5" not in res["intel_headline_defcon3"]["html"]

    # 4. Active testnet FLATTEN -> DEFCON 2 TESTNET FLATTEN, NEVER DEFCON 5
    assert res["testnet_flatten"]["resolved"]["defcon"]["level"] == 2
    assert res["testnet_flatten"]["resolved"]["defcon"]["source"] == "alert-triage"
    assert "DEFCON 2 · TESTNET FLATTEN · MAINNET SAFE LOCK" in res["testnet_flatten"]["html"]
    assert "DEFCON 5" not in res["testnet_flatten"]["html"]

    # 5. Live CRIT alerts -> DEFCON 2 LIVE CRIT ALERTS, NEVER DEFCON 5
    assert res["live_crit_alerts"]["resolved"]["defcon"]["level"] == 2
    assert "DEFCON 2 · 2 LIVE CRIT ALERTS · MAINNET SAFE LOCK" in res["live_crit_alerts"]["html"]
    assert "DEFCON 5" not in res["live_crit_alerts"]["html"]

    # 6. Mainnet FLATTEN takes priority as MAINNET trigger + preserves secondary MARKET INTEL DEFCON 2 tag
    assert res["mainnet_flatten_with_intel"]["resolved"]["defcon"]["level"] == 1
    assert res["mainnet_flatten_with_intel"]["resolved"]["defcon"]["source"] == "mainnet"
    assert "DEFCON 1 · MAINNET FLATTEN ACTIVE" in res["mainnet_flatten_with_intel"]["html"]
    assert "MARKET INTEL DEFCON 2 (SEVERE)" in res["mainnet_flatten_with_intel"]["html"]

    # 7. Simulated / offline fixture DEFCON_1 does NOT trigger false live DEFCON
    assert res["simulated_ignored"]["resolved"]["defcon"]["level"] == 5
    assert "DEFCON 5 · NOMINAL · SAFE LOCK" in res["simulated_ignored"]["html"]

    # 8. Hostile XSS strings never appear raw
    assert "<script>" not in res["xss_payload"]["html"]
    assert "onerror=" not in res["xss_payload"]["html"]

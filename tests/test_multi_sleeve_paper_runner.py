"""Offline deterministic verification suite for APEX Multi-Sleeve Paper Shadow Runner.

Verifies:
- 10-tick multi-regime replay (CALM_CARRY -> STRESS_LIQUIDATION -> FLATTEN) with exact
  zero-residual equity conservation via ops_reconcile.attribute_pnl_waterfall()
- Realistic non-mid paper fills (Hyperliquid 4.5 bp taker + spread/depth crossing, L2 book walk,
  partial fills, price-band rejections; NEVER mid fills)
- Exact Hyperliquid hourly funding accrual sign (long pays positive rate, short receives, zero at entry)
- Central-book cross-sleeve netting internalized volume and fee savings
- HALT blocking new openings while allowing risk-reducing exits (and stale-snapshot auto-halt)
- FLATTEN zeroing all open positions with zero residual dust
- Strict fail-closed refusal of state/mainnet paths and live=True (PermissionError)
- Atomic state reload & bit-for-bit continuity across runner restarts (+ .bak crash recovery)
- SHA-256 append-only journal chain verification and tamper detection
- Strict JSON safety (json.dumps(..., allow_nan=False)) and timestamp monotonicity
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
from typing import Dict, List

import numpy as np
import pytest

from apex.fund.multi_sleeve_paper_runner import (
    EXECUTION_MODE,
    GENESIS_HASH,
    JOURNAL_FILENAME,
    STATE_FILENAME,
    MultiSleevePaperRunner,
    PaperStackConfig,
    PaperTickResult,
    validate_paper_state_dir,
)
from apex.fund.strategy_stack_orchestrator import SleeveState, StrategyStackOrchestrator


def _iso_hour(step: int, start: datetime = datetime(2026, 11, 22, 0, 0, 0, tzinfo=timezone.utc)) -> str:
    return (start + timedelta(hours=step)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _calm_btc_history(n: int = 80) -> List[float]:
    # Gentle low-vol alternating noise around 0 -> strictly CALM_CARRY
    rng = np.random.default_rng(42)
    return [float(x) for x in rng.normal(0.0, 0.0012, size=n)]


def _stress_btc_history() -> List[float]:
    # 72 calm baseline bars followed by a sharp liquidation cascade shock -> STRESS_LIQUIDATION
    base = _calm_btc_history(72)
    shock = [-0.032, -0.048, 0.025, -0.055, -0.062, 0.038, -0.071, -0.065]
    return base + shock


# --------------------------------------------------------------------------- 1. Multi-tick 10-tick replay


def test_ten_tick_calm_stress_flatten_replay_conservation(tmp_path: Path) -> None:
    state_dir = tmp_path / "paper_replay_10"
    cfg = PaperStackConfig(
        initial_equity_usd=250_000.0,
        max_gross=2.0,
        max_net=0.25,
        max_coin=0.05,
        taker_fee_bp=4.5,
        default_spread_bp=4.0,
        depth_impact_bp_per_100k=0.5,
    )
    runner = MultiSleevePaperRunner(state_dir, config=cfg)

    calm_hist = _calm_btc_history(80)
    stress_hist = _stress_btc_history()

    # 10 hourly ticks: 0..3 CALM_CARRY, 4..7 STRESS_LIQUIDATION, 8..9 FLATTEN
    price_path = [
        {"BTC": 90_000.0, "ETH": 3_200.0, "SOL": 210.0, "ARB": 1.10},
        {"BTC": 90_450.0, "ETH": 3_230.0, "SOL": 208.0, "ARB": 1.12},
        {"BTC": 90_900.0, "ETH": 3_215.0, "SOL": 212.0, "ARB": 1.09},
        {"BTC": 91_200.0, "ETH": 3_250.0, "SOL": 215.0, "ARB": 1.11},
        # Stress phase: sharp drawdown / volatility spike
        {"BTC": 86_500.0, "ETH": 2_980.0, "SOL": 192.0, "ARB": 0.98},
        {"BTC": 83_200.0, "ETH": 2_840.0, "SOL": 180.0, "ARB": 0.91},
        {"BTC": 84_600.0, "ETH": 2_910.0, "SOL": 185.0, "ARB": 0.94},
        {"BTC": 82_100.0, "ETH": 2_790.0, "SOL": 176.0, "ARB": 0.89},
        # Flatten phase
        {"BTC": 82_500.0, "ETH": 2_810.0, "SOL": 178.0, "ARB": 0.90},
        {"BTC": 82_900.0, "ETH": 2_825.0, "SOL": 179.0, "ARB": 0.91},
    ]

    signals = {
        "core_carry": {"BTC": 0.25, "ETH": -0.20, "SOL": 0.15, "ARB": -0.15},
        "xs_ml_momentum": {"BTC": -0.20, "ETH": 0.25, "SOL": 0.20, "ARB": -0.10},
        "stat_arb_pca": {"BTC": 0.10, "ETH": 0.10, "SOL": -0.25, "ARB": 0.20},
        "basis_term_structure": {"BTC": 0.15, "ETH": -0.10, "SOL": 0.10, "ARB": -0.05},
    }
    funding = {"BTC": 0.00012, "ETH": 0.00008, "SOL": -0.00005, "ARB": 0.00010}
    spreads = {"BTC": 3.0, "ETH": 4.0, "SOL": 6.0, "ARB": 8.0}

    results: List[PaperTickResult] = []
    for i in range(10):
        is_stress = 4 <= i <= 7
        is_flatten = i >= 8
        res = runner.run_tick(
            ts_utc=_iso_hour(i),
            mids=price_path[i],
            sleeve_signals=signals,
            funding_1h=funding,
            spread_bp_by_coin=spreads,
            btc_return_history=stress_hist if is_stress else calm_hist,
            halt_active=False,
            flatten_active=is_flatten,
            market_data_ts_utc=_iso_hour(i),
        )
        results.append(res)

        # Invariants on EVERY single tick
        assert res.execution_mode == EXECUTION_MODE
        assert res.live_orders_sent == 0
        assert res.freshness_ok is True
        assert res.pnl_identity_holds is True
        assert abs(res.pnl_residual_usd) <= 1e-6
        assert res.post_net_gross <= cfg.max_gross + 1e-6
        assert abs(res.net_exposure) <= cfg.max_net + 1e-6
        assert res.max_coin_exposure <= cfg.max_coin + 1e-3  # small fill-fee equity change tolerance
        assert res.sentinel["advisory_only"] is True
        assert res.sentinel["mutated_live_state"] is False
        assert res.house_mm["read_only"] is True
        # Strict JSON safety (no NaN / Inf anywhere)
        json.dumps(res.to_dict(), allow_nan=False)

    # Verify regime transitions across calm -> stress
    assert results[0].market_regime == "CALM_CARRY"
    assert results[0].stack_regime == "CALM_CARRY"
    assert results[4].market_regime == "STRESS_LIQUIDATION"
    assert results[4].stack_regime == "VOL_SHOCK_CASCADE"
    assert results[4].meta_regime_gross_scale < 1.0
    assert results[4].house_mm["toxic_halted"] is True

    # Verify flatten zeroed all positions cleanly
    assert results[8].flatten_active is True
    assert results[8].positions_qty == {}
    assert results[8].post_net_gross == 0.0
    assert results[9].positions_qty == {}
    assert results[9].fills == ()  # already flat on tick 9

    # Exact cumulative equity conservation across all 10 ticks
    sum_alpha = sum(r.price_alpha_usd for r in results)
    sum_funding = sum(r.funding_carry_usd for r in results)
    sum_fees = sum(r.taker_fees_usd for r in results)
    sum_slip = sum(r.slippage_impact_usd for r in results)
    expected_end_eq = cfg.initial_equity_usd + sum_alpha + sum_funding - sum_fees - sum_slip
    assert abs(results[-1].end_equity_usd - expected_end_eq) <= 1e-6
    assert sum_fees > 0.0
    assert sum_slip > 0.0

    # Verify hash chain & APEX Terminal snapshot
    chain = runner.verify_journal_chain()
    assert chain["valid"] is True
    assert chain["entries"] == 10
    assert chain["state_head_matches"] is True
    assert chain["head_hash"] == results[-1].entry_hash

    snap = runner.terminal_snapshot()
    assert snap["execution_mode"] == EXECUTION_MODE
    assert snap["live_orders_sent"] == 0
    assert snap["tick_count"] == 10
    assert snap["cumulative_pnl"]["identity_holds"] is True
    assert abs(snap["cumulative_pnl"]["residual_usd"]) <= 1e-6
    assert snap["journal_integrity"]["valid"] is True
    json.dumps(snap, allow_nan=False)


# --------------------------------------------------------------------------- 2. Non-mid fills & L2 depth


def test_realistic_non_mid_fills_fees_spread_and_l2_partial_fill(tmp_path: Path) -> None:
    # Part A: Parametric spread + 4.5 bp taker fee (and zero-spread floor prevents mid fill)
    cfg = PaperStackConfig(
        initial_equity_usd=100_000.0,
        max_coin=0.05,
        taker_fee_bp=4.5,
        default_spread_bp=6.0,
        min_spread_bp=1.0,
        depth_impact_bp_per_100k=2.0,
    )
    runner = MultiSleevePaperRunner(tmp_path / "non_mid_param", config=cfg)
    r0 = runner.run_tick(
        ts_utc=_iso_hour(0),
        mids={"BTC": 100_000.0, "ETH": 2_000.0},
        sleeve_signals={"core_carry": {"BTC": 0.20, "ETH": -0.20}},  # 0.30 budget -> +/- 0.06 capped to +/- 0.05 ($5k)
        spread_bp_by_coin={"BTC": 0.0, "ETH": 10.0},  # 0.0 must be floored to min_spread_bp=1.0!
        market_data_ts_utc=_iso_hour(0),
    )
    assert len(r0.fills) == 2
    fills_by_sym = {f["symbol"]: f for f in r0.fills}

    btc_fill = fills_by_sym["BTC"]
    assert btc_fill["side"] == "buy"
    assert btc_fill["fill_px"] > btc_fill["mid_px"]  # NEVER mid fill even when spread=0.0 passed!
    assert btc_fill["slippage_usd"] > 0.0
    assert math.isclose(btc_fill["fee_usd"], btc_fill["notional_usd"] * 4.5e-4, rel_tol=1e-6, abs_tol=1e-6)

    eth_fill = fills_by_sym["ETH"]
    assert eth_fill["side"] == "sell"
    assert eth_fill["fill_px"] < eth_fill["mid_px"]  # SELL strictly below mid
    assert eth_fill["slippage_usd"] > 0.0
    # ETH: 10 bp full spread -> 5 bp half + (5k/100k)*2 bp = 5.1 bp
    assert math.isclose(eth_fill["slippage_bp"], 5.1, rel_tol=1e-4)
    assert math.isclose(eth_fill["fee_usd"], eth_fill["notional_usd"] * 4.5e-4, rel_tol=1e-6, abs_tol=1e-6)
    assert r0.pnl_identity_holds is True

    # Part B: Finite-depth L2 book walk with partial fill + crossed book rejection
    runner_l2 = MultiSleevePaperRunner(tmp_path / "non_mid_l2", config=cfg)
    books = {
        "BTC": {
            "bids": [(99_980.0, 0.05), (99_950.0, 0.05)],
            # Ask depth is only 0.03 BTC ($3k) vs $5k target -> realistic partial fill!
            "asks": [(100_020.0, 0.01), (100_060.0, 0.02)],
        },
        "ETH": {
            # Crossed book (bid >= ask) -> fail-closed rejection!
            "bids": [(2_005.0, 10.0)],
            "asks": [(2_000.0, 10.0)],
        },
    }
    r_l2 = runner_l2.run_tick(
        ts_utc=_iso_hour(0),
        mids={"BTC": 100_000.0, "ETH": 2_000.0},
        sleeve_signals={"core_carry": {"BTC": 0.20, "ETH": -0.20}},
        books=books,
        market_data_ts_utc=_iso_hour(0),
    )
    assert len(r_l2.fills) == 1
    f_btc = r_l2.fills[0]
    assert f_btc["symbol"] == "BTC"
    assert f_btc["fill_model"] == "l2_book_walk"
    assert f_btc["partial_fill"] is True
    assert math.isclose(f_btc["qty"], 0.03, rel_tol=1e-9)
    expected_vwap = (0.01 * 100_020.0 + 0.02 * 100_060.0) / 0.03
    assert math.isclose(f_btc["fill_px"], expected_vwap, rel_tol=1e-9)
    reasons = {rej["symbol"]: rej["reason"] for rej in r_l2.rejected_tickets}
    assert reasons["BTC"] == "partial_fill_depth_exhausted"
    assert reasons["ETH"] == "crossed_book"
    assert r_l2.pnl_identity_holds is True

    # Part C: Opening price band (> 100 bp) blocks opening while reduce_only exits still pass
    cfg_band = PaperStackConfig(initial_equity_usd=100_000.0, max_coin=0.05, max_open_slippage_bp=100.0)
    runner_band = MultiSleevePaperRunner(tmp_path / "band_test", config=cfg_band)
    r_blk = runner_band.run_tick(
        ts_utc=_iso_hour(0),
        mids={"BTC": 100_000.0},
        sleeve_signals={"core_carry": {"BTC": 0.20}},
        spread_bp_by_coin={"BTC": 250.0},  # 125 bp half-spread > 100 bp opening cap
        market_data_ts_utc=_iso_hour(0),
    )
    assert r_blk.fills == ()
    assert r_blk.rejected_tickets[0]["reason"] == "price_band_exceeded"


# --------------------------------------------------------------------------- 3. Funding accrual sign


def test_exact_hyperliquid_funding_accrual_sign(tmp_path: Path) -> None:
    cfg = PaperStackConfig(initial_equity_usd=100_000.0, max_coin=0.05, taker_fee_bp=4.5, default_spread_bp=4.0)
    runner = MultiSleevePaperRunner(tmp_path / "funding_sign", config=cfg)

    # Tick 0: Open +$5,000 BTC (long) and -$5,000 ETH (short). Zero funding paid at entry instant!
    r0 = runner.run_tick(
        ts_utc=_iso_hour(0),
        mids={"BTC": 100_000.0, "ETH": 2_000.0},
        sleeve_signals={"core_carry": {"BTC": 0.20, "ETH": -0.20}},
        funding_1h={"BTC": 0.001, "ETH": 0.001},
        market_data_ts_utc=_iso_hour(0),
    )
    assert r0.funding_carry_usd == 0.0
    q_btc = r0.positions_qty["BTC"]
    q_eth = r0.positions_qty["ETH"]
    assert q_btc > 0.0 and q_eth < 0.0

    # Tick 1 (1 hour later, flat mids): positive funding on BTC ONLY -> long PAYS (< 0)
    r1 = runner.run_tick(
        ts_utc=_iso_hour(1),
        mids={"BTC": 100_000.0, "ETH": 2_000.0},
        sleeve_signals={"core_carry": {"BTC": 0.20, "ETH": -0.20}},
        funding_1h={"BTC": 0.001, "ETH": 0.0},
        market_data_ts_utc=_iso_hour(1),
    )
    expected_long_pay = -q_btc * 100_000.0 * 0.001 * 1.0
    assert expected_long_pay < 0.0
    assert math.isclose(r1.funding_carry_usd, expected_long_pay, rel_tol=1e-7, abs_tol=1e-7)
    assert r1.pnl_identity_holds is True

    # Tick 2 (1 hour later, flat mids): positive funding on ETH ONLY -> short RECEIVES (> 0)
    q_eth_2 = r1.positions_qty["ETH"]
    r2 = runner.run_tick(
        ts_utc=_iso_hour(2),
        mids={"BTC": 100_000.0, "ETH": 2_000.0},
        sleeve_signals={"core_carry": {"BTC": 0.20, "ETH": -0.20}},
        funding_1h={"BTC": 0.0, "ETH": 0.002},
        market_data_ts_utc=_iso_hour(2),
    )
    expected_short_recv = -q_eth_2 * 2_000.0 * 0.002 * 1.0
    assert expected_short_recv > 0.0
    assert math.isclose(r2.funding_carry_usd, expected_short_recv, rel_tol=1e-7, abs_tol=1e-7)
    assert r2.pnl_identity_holds is True

    # Tick 3 (2 hours later): negative funding on BTC -> long RECEIVES (> 0), scaled by 2h elapsed
    q_btc_3 = r2.positions_qty["BTC"]
    r3 = runner.run_tick(
        ts_utc=_iso_hour(4),
        mids={"BTC": 100_000.0, "ETH": 2_000.0},
        sleeve_signals={"core_carry": {"BTC": 0.20, "ETH": -0.20}},
        funding_1h={"BTC": -0.0005, "ETH": 0.0},
        market_data_ts_utc=_iso_hour(4),
    )
    expected_long_recv_2h = -q_btc_3 * 100_000.0 * (-0.0005) * 2.0
    assert expected_long_recv_2h > 0.0
    assert math.isclose(r3.funding_carry_usd, expected_long_recv_2h, rel_tol=1e-7, abs_tol=1e-7)
    assert r3.pnl_identity_holds is True


# --------------------------------------------------------------------------- 4. Central-book netting savings


def test_central_book_netting_internalized_volume_and_fee_savings(tmp_path: Path) -> None:
    cfg = PaperStackConfig(initial_equity_usd=250_000.0, max_coin=0.20, taker_fee_bp=4.5)
    runner = MultiSleevePaperRunner(tmp_path / "netting_savings", config=cfg)

    # core_carry (budget 0.30 * 1.0 in CALM_CARRY): +0.40 -> +0.12 weight (+$30,000 BTC)
    # xs_ml_momentum (budget 0.15 * 0.85 in CALM_CARRY = 0.1275): -0.80 -> -0.102 weight (-$25,500 BTC)
    # Opposing cross: matched = $25,500 -> internalized = $51,000, net external = +$4,500!
    r = runner.run_tick(
        ts_utc=_iso_hour(0),
        mids={"BTC": 100_000.0},
        sleeve_signals={
            "core_carry": {"BTC": 0.40},
            "xs_ml_momentum": {"BTC": -0.80},
        },
        btc_return_history=_calm_btc_history(60),
        market_data_ts_utc=_iso_hour(0),
    )
    assert r.internalized_usd > 50_000.0
    assert r.netting_efficiency_pct > 80.0
    # Immediate fee savings = internalized_usd * 4.5 bp
    expected_savings = r.internalized_usd * 4.5 * 1e-4
    assert math.isclose(r.estimated_fee_savings_usd, expected_savings, rel_tol=1e-5)
    assert r.roundtrip_lifecycle_savings_usd > r.estimated_fee_savings_usd
    # Only the small residual (+$4,500) goes to external execution
    assert len(r.fills) == 1
    assert r.fills[0]["side"] == "buy"
    assert r.fills[0]["notional_usd"] < 6_000.0


# --------------------------------------------------------------------------- 5. HALT & FLATTEN & Stale Freshness


def test_halt_blocks_openings_allows_reductions_and_stale_auto_halt(tmp_path: Path) -> None:
    cfg = PaperStackConfig(initial_equity_usd=100_000.0, max_coin=0.05, max_snapshot_age_s=30.0)
    runner = MultiSleevePaperRunner(tmp_path / "halt_test", config=cfg)

    # Tick 0: HALT active from flat -> blocks ALL openings
    r0 = runner.run_tick(
        ts_utc=_iso_hour(0),
        mids={"BTC": 100_000.0, "ETH": 2_000.0},
        sleeve_signals={"core_carry": {"BTC": 0.15, "ETH": -0.15}},
        halt_active=True,
        market_data_ts_utc=_iso_hour(0),
    )
    assert r0.halt_active is True
    assert r0.fills == ()
    assert r0.positions_qty == {}

    # Tick 1: Normal -> open +4.5% BTC ($4,500)
    r1 = runner.run_tick(
        ts_utc=_iso_hour(1),
        mids={"BTC": 100_000.0, "ETH": 2_000.0},
        sleeve_signals={"core_carry": {"BTC": 0.15}},  # 0.30 * 0.15 = 0.045
        market_data_ts_utc=_iso_hour(1),
    )
    assert "BTC" in r1.positions_qty
    q_btc_open = r1.positions_qty["BTC"]
    assert q_btc_open > 0.0
    assert "ETH" not in r1.positions_qty

    # Tick 2: HALT active -> try to open ETH (blocked) and reduce BTC from 4.5% to 1.5% (ALLOWED!)
    r2 = runner.run_tick(
        ts_utc=_iso_hour(2),
        mids={"BTC": 100_000.0, "ETH": 2_000.0},
        sleeve_signals={"core_carry": {"BTC": 0.05, "ETH": -0.15}},  # BTC -> 0.015 (reduce), ETH -> -0.045 (open)
        halt_active=True,
        market_data_ts_utc=_iso_hour(2),
    )
    assert r2.halt_active is True
    assert "ETH" not in r2.positions_qty  # opening blocked
    assert len(r2.fills) == 1
    assert r2.fills[0]["symbol"] == "BTC"
    assert r2.fills[0]["reduce_only"] is True
    assert r2.fills[0]["side"] == "sell"
    assert 0.0 < r2.positions_qty["BTC"] < q_btc_open

    # Tick 3: Stale market snapshot (150s > 30s) -> fails closed into halt_active=True + sentinel breach!
    r3 = runner.run_tick(
        ts_utc=_iso_hour(3),
        mids={"BTC": 100_000.0, "ETH": 2_000.0},
        sleeve_signals={"core_carry": {"BTC": 0.15, "ETH": -0.15}},  # trying to increase BTC + open ETH
        snapshot_age_s=150.0,
    )
    assert r3.freshness_ok is False
    assert r3.halt_active is True
    assert r3.fills == ()  # both risk-increasing moves blocked!
    assert "ETH" not in r3.positions_qty
    assert r3.positions_qty["BTC"] == r2.positions_qty["BTC"]
    assert r3.sentinel["level"] == "AUTO_PAUSE_ENTRIES_RECOMMENDED"
    assert any(inc["invariant"] == "feed_staleness" for inc in r3.sentinel["incidents"])


def test_flatten_zeroes_all_positions_and_preserves_telescoping_pnl(tmp_path: Path) -> None:
    cfg = PaperStackConfig(initial_equity_usd=100_000.0, max_coin=0.05, taker_fee_bp=4.5, default_spread_bp=4.0)
    runner = MultiSleevePaperRunner(tmp_path / "flatten_test", config=cfg)

    r0 = runner.run_tick(
        ts_utc=_iso_hour(0),
        mids={"BTC": 50_000.0, "ETH": 2_500.0},
        sleeve_signals={"core_carry": {"BTC": 0.20, "ETH": -0.15}},
        market_data_ts_utc=_iso_hour(0),
    )
    assert set(r0.positions_qty.keys()) == {"BTC", "ETH"}
    f0 = {f["symbol"]: f for f in r0.fills}

    # Tick 1: Prices move and FLATTEN fires -> zero positions, exact telescoping trade PnL
    r1 = runner.run_tick(
        ts_utc=_iso_hour(1),
        mids={"BTC": 51_000.0, "ETH": 2_400.0},
        sleeve_signals={"core_carry": {"BTC": 0.20, "ETH": -0.15}},
        funding_1h={"BTC": 0.0002, "ETH": 0.0001},
        flatten_active=True,
        market_data_ts_utc=_iso_hour(1),
    )
    assert r1.flatten_active is True
    assert r1.positions_qty == {}
    assert r1.positions_usd == {}
    assert r1.post_net_gross == 0.0
    assert r1.net_exposure == 0.0
    assert len(r1.fills) == 2
    assert all(f["reduce_only"] is True for f in r1.fills)

    # Telescoping proof: end_equity - initial_equity == sum(q * (exit_px - entry_px)) + funding - all fees
    f1 = {f["symbol"]: f for f in r1.fills}
    realized_btc = f0["BTC"]["signed_qty"] * (f1["BTC"]["fill_px"] - f0["BTC"]["fill_px"])
    realized_eth = f0["ETH"]["signed_qty"] * (f1["ETH"]["fill_px"] - f0["ETH"]["fill_px"])
    total_fees = r0.taker_fees_usd + r1.taker_fees_usd
    expected_eq = cfg.initial_equity_usd + realized_btc + realized_eth + r1.funding_carry_usd - total_fees
    assert abs(r1.end_equity_usd - expected_eq) <= 1e-4
    assert r1.pnl_identity_holds is True


# --------------------------------------------------------------------------- 6. Fail-closed path & live=True refusal


@pytest.mark.parametrize(
    "bad_path",
    [
        "state/mainnet",
        "state/mainnet/book",
        "STATE/MAINNET/nested",
        "state/paper/../mainnet",
        "state/paper/../mainnet/sub",
    ],
)
def test_state_mainnet_paths_strictly_refused(tmp_path: Path, bad_path: str) -> None:
    with pytest.raises(PermissionError):
        validate_paper_state_dir(bad_path)
    with pytest.raises(PermissionError):
        MultiSleevePaperRunner(bad_path)
    # Also refuse when nested under tmp_path
    nested = tmp_path / bad_path
    with pytest.raises(PermissionError):
        MultiSleevePaperRunner(nested)
    assert not (tmp_path / "state" / "mainnet").exists()


def test_live_mode_strictly_refused_everywhere(tmp_path: Path) -> None:
    with pytest.raises(PermissionError):
        PaperStackConfig(live=True)
    with pytest.raises(PermissionError):
        PaperStackConfig(execution_mode="LIVE_AUTHORIZED")
    with pytest.raises(PermissionError):
        MultiSleevePaperRunner(tmp_path / "paper_ok", live=True)

    runner = MultiSleevePaperRunner(tmp_path / "paper_ok")
    with pytest.raises(PermissionError):
        runner.run_tick(
            ts_utc=_iso_hour(0),
            mids={"BTC": 100_000.0},
            sleeve_signals={"core_carry": {"BTC": 0.10}},
            live=True,
        )

    # Injecting an orchestrator with a LIVE_AUTHORIZED sleeve is also refused
    orch = StrategyStackOrchestrator()
    orch.set_sleeve_mode(
        "core_carry",
        SleeveState.LIVE_AUTHORIZED,
        owner_live_authorization=True,
        security_audit_passed=True,
        risk_gates_passed=True,
    )
    with pytest.raises(PermissionError):
        MultiSleevePaperRunner(tmp_path / "paper_ok2", orchestrator=orch)


# --------------------------------------------------------------------------- 7. Atomic reload across restarts


def test_atomic_state_reload_across_runner_restarts_and_bak_recovery(tmp_path: Path) -> None:
    cfg = PaperStackConfig(initial_equity_usd=200_000.0, max_coin=0.05)
    dir_restart = tmp_path / "restart_run"
    dir_continuous = tmp_path / "continuous_run"

    mids_seq = [
        {"BTC": 80_000.0, "ETH": 3_000.0},
        {"BTC": 80_800.0, "ETH": 2_970.0},
        {"BTC": 81_200.0, "ETH": 3_030.0},
        {"BTC": 80_500.0, "ETH": 3_010.0},
        {"BTC": 81_900.0, "ETH": 3_080.0},
    ]
    sigs = {"core_carry": {"BTC": 0.15, "ETH": -0.15}, "stat_arb_pca": {"BTC": -0.05, "ETH": 0.10}}
    fund = {"BTC": 0.0001, "ETH": 0.00005}

    ref_runner = MultiSleevePaperRunner(dir_continuous, config=cfg)
    ref_results = [
        ref_runner.run_tick(_iso_hour(i), mids_seq[i], sigs, funding_1h=fund, market_data_ts_utc=_iso_hour(i))
        for i in range(5)
    ]

    # Run ticks 0..2, restart runner from disk, then run ticks 3..4
    r_part1 = MultiSleevePaperRunner(dir_restart, config=cfg)
    res_part1 = [
        r_part1.run_tick(_iso_hour(i), mids_seq[i], sigs, funding_1h=fund, market_data_ts_utc=_iso_hour(i))
        for i in range(3)
    ]
    assert (dir_restart / STATE_FILENAME).exists()
    assert (dir_restart / f"{STATE_FILENAME}.bak").exists()
    assert (dir_restart / JOURNAL_FILENAME).exists()

    # Fresh instance loads exact persisted state
    r_part2 = MultiSleevePaperRunner(dir_restart, config=cfg)
    assert r_part2.tick_count == 3
    assert r_part2.equity_usd == r_part1.equity_usd
    assert r_part2.positions_qty == r_part1.positions_qty

    res_part2 = [
        r_part2.run_tick(_iso_hour(i), mids_seq[i], sigs, funding_1h=fund, market_data_ts_utc=_iso_hour(i))
        for i in range(3, 5)
    ]
    combined = res_part1 + res_part2

    for got, exp in zip(combined, ref_results):
        assert got.seq == exp.seq
        assert got.cycle_id == exp.cycle_id
        assert got.end_equity_usd == exp.end_equity_usd
        assert got.positions_qty == exp.positions_qty
        assert got.net_pnl_usd == exp.net_pnl_usd
        assert got.market_regime == exp.market_regime
        assert got.entry_hash == exp.entry_hash

    assert r_part2.verify_journal_chain()["valid"] is True
    assert r_part2.verify_journal_chain()["entries"] == 5

    # Simulate power-cut corruption of primary paper_stack_state.json -> recovers cleanly from .bak!
    (dir_restart / STATE_FILENAME).write_bytes(b"\x00" * 64)
    r_recovered = MultiSleevePaperRunner(dir_restart, config=cfg)
    assert r_recovered.tick_count == 5
    assert r_recovered.equity_usd == r_part2.equity_usd
    assert r_recovered.positions_qty == r_part2.positions_qty


# --------------------------------------------------------------------------- 8. SHA-256 journal verification & tamper detection


def test_sha256_journal_chain_verification_and_tamper_detection(tmp_path: Path) -> None:
    state_dir = tmp_path / "journal_chain"
    runner = MultiSleevePaperRunner(state_dir)
    sigs = {"core_carry": {"BTC": 0.12}}

    ticks = []
    for i in range(4):
        ticks.append(
            runner.run_tick(
                ts_utc=_iso_hour(i),
                mids={"BTC": 90_000.0 + i * 250.0},
                sleeve_signals=sigs,
                funding_1h={"BTC": 0.0001},
                market_data_ts_utc=_iso_hour(i),
            )
        )

    assert ticks[0].prev_hash == GENESIS_HASH
    for i in range(1, 4):
        assert ticks[i].prev_hash == ticks[i - 1].entry_hash

    ok_check = runner.verify_journal_chain()
    assert ok_check["valid"] is True
    assert ok_check["entries"] == 4
    assert ok_check["state_head_matches"] is True
    assert ok_check["errors"] == []

    # Tamper Case 1: Alter a single field in tick 2's payload
    jpath = state_dir / JOURNAL_FILENAME
    orig_lines = jpath.read_text(encoding="utf-8").splitlines()
    rec2 = json.loads(orig_lines[1])
    rec2["payload"]["end_equity_usd"] = rec2["payload"]["end_equity_usd"] + 1.0
    tampered_lines = list(orig_lines)
    tampered_lines[1] = json.dumps(rec2, sort_keys=True, separators=(",", ":"), allow_nan=False)
    jpath.write_text("\n".join(tampered_lines) + "\n", encoding="utf-8")

    bad1 = runner.verify_journal_chain()
    assert bad1["valid"] is False
    assert any("tamper" in err.lower() for err in bad1["errors"])

    # Tamper Case 2: Delete tick 2 (breaks seq contiguity and prev_hash link)
    deleted_lines = [orig_lines[0], orig_lines[2], orig_lines[3]]
    jpath.write_text("\n".join(deleted_lines) + "\n", encoding="utf-8")
    bad2 = runner.verify_journal_chain()
    assert bad2["valid"] is False
    assert any("prev_hash mismatch" in err for err in bad2["errors"])

    # Tamper Case 3: Restore original -> valid again!
    jpath.write_text("\n".join(orig_lines) + "\n", encoding="utf-8")
    restored = runner.verify_journal_chain()
    assert restored["valid"] is True


# --------------------------------------------------------------------------- 9. Strict JSON safety & input guards


def test_strict_json_safety_and_causal_input_validation(tmp_path: Path) -> None:
    runner = MultiSleevePaperRunner(tmp_path / "strict_json")

    # Non-finite mid rejected
    with pytest.raises(ValueError):
        runner.run_tick(_iso_hour(0), {"BTC": float("nan")}, {"core_carry": {"BTC": 0.1}})
    with pytest.raises(ValueError):
        runner.run_tick(_iso_hour(0), {"BTC": float("inf")}, {"core_carry": {"BTC": 0.1}})
    with pytest.raises(ValueError):
        runner.run_tick(_iso_hour(0), {"BTC": -100.0}, {"core_carry": {"BTC": 0.1}})

    # Valid tick 0
    r0 = runner.run_tick(_iso_hour(1), {"BTC": 95_000.0}, {"core_carry": {"BTC": 0.1}}, market_data_ts_utc=_iso_hour(1))
    # Strict JSON round-trip on result, journal lines, state file, and terminal_snapshot
    for obj in (r0.to_dict(), runner.verify_journal_chain(), runner.terminal_snapshot()):
        encoded = json.dumps(obj, allow_nan=False)
        assert "NaN" not in encoded and "Infinity" not in encoded

    # Non-monotonic timestamp rejected fail-closed
    with pytest.raises(ValueError, match="non-monotonic"):
        runner.run_tick(_iso_hour(0), {"BTC": 95_000.0}, {"core_carry": {"BTC": 0.1}})

    # Missing mid for open position rejected fail-closed
    with pytest.raises(ValueError, match="missing mid price"):
        runner.run_tick(_iso_hour(2), {"ETH": 3_000.0}, {"core_carry": {"ETH": 0.1}})

    # Verify disk files parse cleanly with strict constant rejection
    def _no_nan(tok: str) -> None:
        raise ValueError(f"forbidden constant: {tok}")

    state_text = (tmp_path / "strict_json" / STATE_FILENAME).read_text(encoding="utf-8")
    json.loads(state_text, parse_constant=_no_nan)
    for line in (tmp_path / "strict_json" / JOURNAL_FILENAME).read_text(encoding="utf-8").splitlines():
        json.loads(line, parse_constant=_no_nan)


def test_drawdown_hard_stop_triggers_automatic_flatten_and_future_causality(tmp_path: Path) -> None:
    # Drawdown hard stop >= 10% triggers automatic flatten with drawdown_hard_stop_flatten rule
    cfg = PaperStackConfig(
        initial_equity_usd=100_000.0,
        max_coin=0.50,
        max_net=0.50,
        dd_hard_stop=0.10,
    )
    runner = MultiSleevePaperRunner(tmp_path / "dd_hard_stop", config=cfg)
    r0 = runner.run_tick(
        ts_utc=_iso_hour(0),
        mids={"BTC": 100_000.0},
        sleeve_signals={"core_carry": {"BTC": 1.60}},  # 0.30 * 1.60 = 0.48 weight ($48k long)
        market_data_ts_utc=_iso_hour(0),
    )
    assert r0.positions_qty["BTC"] > 0.0

    # 25% crash on a 48% long position -> ~12% drawdown >= 10% hard stop -> automatic flatten
    r1 = runner.run_tick(
        ts_utc=_iso_hour(1),
        mids={"BTC": 75_000.0},
        sleeve_signals={"core_carry": {"BTC": 1.60}},
        market_data_ts_utc=_iso_hour(1),
    )
    assert r1.drawdown_pct >= 0.10
    assert r1.flatten_active is True
    assert r1.positions_qty == {}
    assert any(clip.get("rule") == "drawdown_hard_stop_flatten" for clip in r1.risk_clips)
    assert r1.pnl_identity_holds is True

    # Strict causality: altering future ticks (ticks 3..4) changes nothing on ticks 0..2
    sigs = {"core_carry": {"BTC": 0.15, "ETH": -0.15}}
    prefix_mids = [
        {"BTC": 90_000.0, "ETH": 3_000.0},
        {"BTC": 90_300.0, "ETH": 3_020.0},
        {"BTC": 90_600.0, "ETH": 2_990.0},
    ]
    r_a = MultiSleevePaperRunner(tmp_path / "causal_a")
    r_b = MultiSleevePaperRunner(tmp_path / "causal_b")
    res_a = [r_a.run_tick(_iso_hour(i), prefix_mids[i], sigs, market_data_ts_utc=_iso_hour(i)) for i in range(3)]
    res_b = [r_b.run_tick(_iso_hour(i), prefix_mids[i], sigs, market_data_ts_utc=_iso_hour(i)) for i in range(3)]
    # Divergent futures
    r_a.run_tick(_iso_hour(3), {"BTC": 120_000.0, "ETH": 4_500.0}, sigs, market_data_ts_utc=_iso_hour(3))
    r_b.run_tick(_iso_hour(3), {"BTC": 50_000.0, "ETH": 1_200.0}, sigs, market_data_ts_utc=_iso_hour(3))

    for a, b in zip(res_a, res_b):
        assert a.to_dict() == b.to_dict()

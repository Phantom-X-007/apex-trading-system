"""Offline deterministic tests for apex/desk/intafaced_mm_engine.py.

Covers:
1. Config & SLA validation plus strict paper-only guard.
2. Avellaneda-Stoikov inventory skew exact formula & monotonicity (long lowers both bid and ask).
3. Multi-asset cross-asset beta skew propagation & cross-asset beta hedge signal.
4. Post-only non-crossing invariant & multi-level (L1/L2/L3) tick/lot ladder ordering.
5. ToxicityShield smooth spread widening, one-sided lead-lag pull, VPIN/OFI sweep pull, and full halt.
6. Toxic informed flow loses strictly less with ToxicityShield ON vs OFF.
7. Hard per-asset inventory cap (REDUCE_ONLY), portfolio net delta cap, and portfolio gross cap.
8. Rolling session drawdown halt pulls all quotes immediately (sticky FLATTEN).
9. SLAComplianceTracker exact math (two-sided uptime %, avg spread bp, avg depth USD, pass/fail, rebate tiers).
10. End-to-end simulation with SimulatedIntafacedAdapter, IntafacedVenueAdapter, and standalone model (JSON-safe).
11. Causal invariance / lookahead shuffling test proving quotes at step t are invariant to future tape scrambling.
12. Zero network / zero disk I/O / zero wall-clock static audit.
"""
from __future__ import annotations

import copy
from decimal import Decimal
import inspect
import json
import math
from pathlib import Path
import random
import re

import pytest

from apex.desk import intafaced_adapter as ia
from apex.desk import intafaced_mm_engine as mm
from apex.desk import venue_spine as vs


# ------------------------------------------------------------------------------------------------ helpers
def _make_three_asset_config(**overrides) -> mm.MarketMakerConfig:
    assets = (
        mm.AssetConfig(
            symbol="BTC",
            tick_size=0.1,
            lot_size=0.001,
            min_notional=10.0,
            max_inventory_units=2.0,
            max_inventory_usd=200_000.0,
            base_quote_notional_usd=10_000.0,
            kappa=0.05,
            min_half_spread_bp=2.0,
            maker_fee_bp=0.0,
            default_vol_rel=0.002,
            direct_hedge_band_usd=80_000.0,
        ),
        mm.AssetConfig(
            symbol="ETH",
            tick_size=0.01,
            lot_size=0.01,
            min_notional=10.0,
            max_inventory_units=40.0,
            max_inventory_usd=120_000.0,
            base_quote_notional_usd=10_000.0,
            kappa=1.5,
            min_half_spread_bp=2.5,
            maker_fee_bp=0.0,
            default_vol_rel=0.003,
            direct_hedge_band_usd=60_000.0,
        ),
        mm.AssetConfig(
            symbol="SOL",
            tick_size=0.01,
            lot_size=0.1,
            min_notional=10.0,
            max_inventory_units=400.0,
            max_inventory_usd=80_000.0,
            base_quote_notional_usd=8_000.0,
            kappa=25.0,
            min_half_spread_bp=3.0,
            maker_fee_bp=0.0,
            default_vol_rel=0.004,
            direct_hedge_band_usd=40_000.0,
        ),
    )
    betas = {
        "BTC": {"BTC": 1.0, "ETH": 0.85, "SOL": 0.75},
        "ETH": {"BTC": 0.85, "ETH": 1.0, "SOL": 0.80},
        "SOL": {"BTC": 0.75, "ETH": 0.80, "SOL": 1.0},
    }
    kwargs = dict(
        assets=assets,
        order_path="paper",
        gamma=1e-4,
        tau=1.0,
        beta_matrix=betas,
        hedge_asset="BTC",
        portfolio_beta_hedge_band_usd=25_000.0,
        max_hedge_notional_usd=100_000.0,
        max_portfolio_net_delta_usd=150_000.0,
        max_portfolio_gross_usd=300_000.0,
        initial_equity_usd=500_000.0,
        max_session_drawdown_usd=15_000.0,
        max_session_drawdown_pct=0.05,
    )
    kwargs.update(overrides)
    return mm.MarketMakerConfig(**kwargs)


# ------------------------------------------------------------------------------------------------ 1. Config & SLA validation
def test_config_and_sla_validation_and_paper_only_guard():
    cfg = mm.MarketMakerConfig()
    assert cfg.order_path == "paper"
    assert cfg.symbols == ("BTC", "ETH", "SOL")
    assert cfg.ladder_levels == 3

    with pytest.raises(PermissionError):
        mm.MarketMakerConfig(order_path="live")

    with pytest.raises(ValueError):
        mm.MarketMakerConfig(gamma=0.0)

    with pytest.raises(ValueError):
        mm.MarketMakerConfig(beta_matrix={"BTC": {"ETH": 1.5}})

    with pytest.raises(ValueError):
        mm.AssetConfig(symbol="BTC", tick_size=-0.1, lot_size=0.01)

    with pytest.raises(ValueError):
        mm.SLATarget(min_two_sided_uptime_pct=105.0)

    with pytest.raises(ValueError):
        mm.ToxicityConfig(lead_lag_pull_bp=20.0, lead_lag_full_halt_bp=15.0)


# ------------------------------------------------------------------------------------------------ 2. A-S skew monotonicity
def test_as_inventory_skew_exact_formula_and_monotonicity():
    ac = mm.AssetConfig(
        symbol="ETH",
        tick_size=0.01,
        lot_size=0.01,
        max_inventory_units=20.0,
        max_inventory_usd=100_000.0,
        base_quote_notional_usd=5_000.0,
        kappa=0.5,
        min_half_spread_bp=1.0,
        maker_fee_bp=0.0,
    )
    cfg = mm.MarketMakerConfig(
        assets=(ac,),
        gamma=0.02,
        tau=1.5,
        external_mid_weight=0.0,
        max_portfolio_net_delta_usd=200_000.0,
        max_portfolio_gross_usd=200_000.0,
    )
    quoter = mm.MultiAssetQuoter(cfg)

    mid = 3_000.0
    sigma = 10.0
    m_state = {"ETH": {"mid": mid, "external_mid": mid, "best_bid": 2999.90, "best_ask": 3000.10, "sigma": sigma}}

    # Exact formula check at q = +3.0
    b_pos = quoter.quote_all(m_state, {"ETH": 3.0}, update_shield=False)
    ld = b_pos.ladders["ETH"]
    expected_self_skew = 3.0 * 0.02 * (10.0 ** 2) * 1.5
    expected_res = mid - expected_self_skew
    assert ld.self_skew == pytest.approx(expected_self_skew, rel=1e-12)
    assert ld.cross_skew == pytest.approx(0.0, abs=1e-12)
    assert ld.reservation_price == pytest.approx(expected_res, rel=1e-12)

    # Monotonicity sweep: higher inventory strictly lowers reservation price, and monotonically lowers bids & asks
    invs = [-5.0, -2.0, 0.0, 2.0, 5.0]
    res_prices = []
    l1_bids = []
    l1_asks = []
    for q in invs:
        batch = quoter.quote_all(m_state, {"ETH": q}, update_shield=False)
        ladder = batch.ladders["ETH"]
        assert len(ladder.bids) == 3 and len(ladder.asks) == 3
        res_prices.append(ladder.reservation_price)
        l1_bids.append(ladder.best_bid)
        l1_asks.append(ladder.best_ask)

    assert all(res_prices[i] > res_prices[i + 1] for i in range(len(res_prices) - 1))
    assert all(l1_bids[i] >= l1_bids[i + 1] for i in range(len(l1_bids) - 1))
    assert all(l1_asks[i] >= l1_asks[i + 1] for i in range(len(l1_asks) - 1))
    assert l1_bids[0] > l1_bids[-1]
    assert l1_asks[0] > l1_asks[-1]


# ------------------------------------------------------------------------------------------------ 3. Cross-asset beta skew & hedge
def test_cross_asset_beta_skew_propagation_and_hedge_signal():
    assets = (
        mm.AssetConfig(
            symbol="BTC", tick_size=0.1, lot_size=0.001, max_inventory_units=10.0,
            max_inventory_usd=1_000_000.0, base_quote_notional_usd=10_000.0, kappa=0.05,
        ),
        mm.AssetConfig(
            symbol="ETH", tick_size=0.01, lot_size=0.01, max_inventory_units=100.0,
            max_inventory_usd=500_000.0, base_quote_notional_usd=10_000.0, kappa=1.5,
        ),
        mm.AssetConfig(
            symbol="INV", tick_size=0.01, lot_size=0.1, max_inventory_units=500.0,
            max_inventory_usd=200_000.0, base_quote_notional_usd=5_000.0, kappa=10.0,
        ),
    )
    betas = {
        "BTC": {"BTC": 1.0, "ETH": 0.80, "INV": -0.60},
        "ETH": {"BTC": 0.80, "ETH": 1.0, "INV": -0.50},
        "INV": {"BTC": -0.60, "ETH": -0.50, "INV": 1.0},
    }
    cfg = mm.MarketMakerConfig(
        assets=assets,
        gamma=2e-4,
        tau=2.0,
        beta_matrix=betas,
        hedge_asset="BTC",
        portfolio_beta_hedge_band_usd=20_000.0,
        max_hedge_notional_usd=150_000.0,
        max_portfolio_net_delta_usd=500_000.0,
        max_portfolio_gross_usd=800_000.0,
    )
    quoter = mm.MultiAssetQuoter(cfg)

    mids = {"BTC": 100_000.0, "ETH": 3_000.0, "INV": 100.0}
    sigmas = {"BTC": 200.0, "ETH": 9.0, "INV": 0.4}
    m_state = {
        "BTC": {"mid": 100_000.0, "best_bid": 99_999.0, "best_ask": 100_001.0, "sigma": 200.0},
        "ETH": {"mid": 3_000.0, "best_bid": 2_999.5, "best_ask": 3_000.5, "sigma": 9.0},
        "INV": {"mid": 100.0, "best_bid": 99.95, "best_ask": 100.05, "sigma": 0.4},
    }

    # Zero own inventory in ETH and INV, but long +0.5 BTC ($50k)
    invs = {"BTC": 0.5, "ETH": 0.0, "INV": 0.0}
    batch = quoter.quote_all(m_state, invs, update_shield=False)

    # Exact multi-asset formula verification:
    # r_i = s_i - q_i * gamma * sigma_i^2 * tau - sum_{j!=i} beta_{ij} * q_j * gamma * sigma_i * sigma_j * tau
    expected_eth_cross = 0.80 * 0.5 * 2e-4 * 9.0 * 200.0 * 2.0
    expected_inv_cross = (-0.60) * 0.5 * 2e-4 * 0.4 * 200.0 * 2.0

    assert batch.ladders["ETH"].self_skew == pytest.approx(0.0, abs=1e-12)
    assert batch.ladders["ETH"].cross_skew == pytest.approx(expected_eth_cross, rel=1e-12)
    assert batch.ladders["ETH"].reservation_price == pytest.approx(3_000.0 - expected_eth_cross, rel=1e-12)
    assert batch.ladders["ETH"].reservation_price < 3_000.0  # Positive beta: long BTC lowers ETH reservation

    assert batch.ladders["INV"].cross_skew == pytest.approx(expected_inv_cross, rel=1e-12)
    assert batch.ladders["INV"].reservation_price == pytest.approx(100.0 - expected_inv_cross, rel=1e-12)
    assert batch.ladders["INV"].reservation_price > 100.0  # Negative beta: long BTC raises INV reservation

    # Now hold long ETH (+20 ETH = $60k) with 0 BTC: should trigger SELL BTC cross-asset beta hedge!
    # ret_beta(ETH -> BTC) = 0.80 * (9/3000) / (200/100000) = 0.80 * 0.003 / 0.002 = 1.20
    # beta_delta = 1.20 * 60_000 = 72_000 > band (20_000) -> sell $52_000 worth of BTC (0.520 BTC)
    h_sig = quoter.compute_beta_hedge_signal(mids, sigmas, {"BTC": 0.0, "ETH": 20.0, "INV": 0.0})
    assert h_sig.breached is True
    assert h_sig.portfolio_beta_delta_usd == pytest.approx(72_000.0, rel=1e-9)
    beta_orders = [o for o in h_sig.orders if o.hedge_type == "cross_asset_beta"]
    assert len(beta_orders) == 1
    assert beta_orders[0].symbol == "BTC"
    assert beta_orders[0].side == "sell"
    assert beta_orders[0].qty == pytest.approx(0.52, abs=1e-9)


# ------------------------------------------------------------------------------------------------ 4. Post-only non-crossing
def test_post_only_non_crossing_and_multi_level_ladder_invariants():
    cfg = _make_three_asset_config(
        assets=(
            mm.AssetConfig(
                symbol="ETH", tick_size=0.05, lot_size=0.01, min_notional=10.0,
                max_inventory_units=50.0, max_inventory_usd=200_000.0,
                base_quote_notional_usd=5_000.0, kappa=5.0, min_half_spread_bp=0.5,
            ),
        ),
        hedge_asset="ETH",
        gamma=0.05,
        external_mid_weight=0.5,
    )
    quoter = mm.MultiAssetQuoter(cfg)
    adapter = mm.SimulatedIntafacedAdapter(config=cfg, initial_mids={"ETH": 3_000.0})

    stress_cases = [
        # (mid, best_bid, best_ask, ext_mid, sigma, inventory)
        (3000.00, 2999.95, 3000.05, 3000.00, 1.0, 0.0),
        (3000.00, 2999.95, 3000.05, 3002.00, 5.0, -30.0),  # Extreme short + up external mid pushes bids hard up
        (3000.00, 2999.95, 3000.05, 2998.00, 5.0, 30.0),   # Extreme long + down external mid pushes asks hard down
        (3000.025, 3000.00, 3000.05, 3000.025, 0.2, -10.0),
    ]

    for idx, (mid, bb, ba, ext, sig, inv) in enumerate(stress_cases):
        adapter.sync_market_snapshot("ETH", best_bid=bb, best_ask=ba, now_ms=1_700_000_000_000 + idx * 1_000)
        batch = quoter.quote_all(
            {"ETH": {"mid": mid, "best_bid": bb, "best_ask": ba, "external_mid": ext, "sigma": sig}},
            {"ETH": inv},
            update_shield=False,
        )
        ld = batch.ladders["ETH"]
        assert len(ld.bids) == 3 and len(ld.asks) == 3

        # Post-only non-crossing and strict ladder ordering
        assert ld.best_bid is not None and ld.best_ask is not None
        assert ld.best_bid < ba
        assert ld.best_ask > bb
        assert ld.best_bid < ld.best_ask

        for k in range(len(ld.bids) - 1):
            assert ld.bids[k].price > ld.bids[k + 1].price > 0.0
        for k in range(len(ld.asks) - 1):
            assert ld.asks[k].price < ld.asks[k + 1].price

        # Exact Decimal tick/lot multiples & zero ALO rejections on FakeIntafacedExchange
        posted_cids = []
        for lvl in ld.bids + ld.asks:
            assert ia._is_grid_multiple(lvl.price, 0.05)
            assert ia._is_grid_multiple(lvl.qty, 0.01)
            ok, st, lk = adapter.submit_order(
                f"alo-{idx}", "ETH", lvl.side, lvl.qty, lvl.price,
                reduce_only=False, post_only=True, tif="ALO", leg=f"{lvl.side}-{lvl.level}",
            )
            assert ok is True and st == "open", f"Unexpected ALO reject: {lk}"
            posted_cids.append(lk.client_id)

        for cid in posted_cids:
            assert adapter.cancel(cid) is True


# ------------------------------------------------------------------------------------------------ 5. ToxicityShield
def test_toxicity_shield_lead_lag_widening_one_sided_pull_and_vpin():
    tcfg = mm.ToxicityConfig(
        enabled=True,
        window_size=5,
        min_vpin_volume=10.0,
        lead_lag_pull_bp=10.0,
        lead_lag_full_halt_bp=35.0,
        vpin_pull_threshold=0.70,
        ofi_pull_threshold=0.60,
        full_halt_toxicity=0.90,
        spread_widen_coeff=3.0,
    )
    shield = mm.ToxicityShield(tcfg)

    # Neutral state -> score 0, multiplier 1.0, no pulls
    r0 = shield.update("BTC", internal_mid=100_000.0, external_mid=100_000.0)
    assert r0.toxicity_score == pytest.approx(0.0)
    assert r0.lead_lag_bp == pytest.approx(0.0)
    assert r0.spread_multiplier == pytest.approx(1.0)
    assert r0.pull_bid is False and r0.pull_ask is False and r0.halt_reason is None

    # Moderate positive lead-lag (+6 bp): widens spread smoothly, no pull yet
    r_mod = shield.update("BTC", internal_mid=100_000.0, external_mid=100_060.0)
    assert 0.0 < r_mod.toxicity_score < 1.0
    assert r_mod.lead_lag_bp == pytest.approx(6.0, rel=1e-9)
    assert r_mod.spread_multiplier > 1.0
    assert r_mod.pull_bid is False and r_mod.pull_ask is False and r_mod.halt_reason is None

    # Sudden UP lead-lag jump (+18 bp >= 10 bp): pulls stale ASK only, widens more
    r_up = shield.update("BTC", internal_mid=100_000.0, external_mid=100_180.0)
    assert r_up.lead_lag_bp == pytest.approx(18.0, rel=1e-9)
    assert r_up.spread_multiplier > r_mod.spread_multiplier
    assert r_up.pull_ask is True and r_up.pull_bid is False
    assert r_up.halt_reason is None

    # Sudden DOWN lead-lag jump (-18 bp <= -10 bp): pulls stale BID only
    r_dn = shield.update("BTC", internal_mid=100_000.0, external_mid=99_820.0)
    assert r_dn.lead_lag_bp == pytest.approx(-18.0, rel=1e-9)
    assert r_dn.pull_bid is True and r_dn.pull_ask is False
    assert r_dn.halt_reason is None

    # Extreme lead-lag jump (+40 bp >= 35 bp): pulls BOTH sides with explicit halt_reason
    r_ext = shield.update("BTC", internal_mid=100_000.0, external_mid=100_400.0)
    assert r_ext.toxicity_score == pytest.approx(1.0)
    assert r_ext.pull_bid is True and r_ext.pull_ask is True
    assert r_ext.halt_reason == "lead_lag_extreme_jump"

    # Rolling VPIN + directional OFI sweep on fresh symbol (zero lead-lag, pure aggressive buy flow)
    shield_v = mm.ToxicityShield(tcfg)
    for _ in range(4):
        rv = shield_v.update("ETH", internal_mid=3_000.0, external_mid=3_000.0, buy_volume=5.0, sell_volume=0.2)
    assert rv.vpin > 0.85
    assert rv.signed_imbalance > 0.85
    assert rv.spread_multiplier > 1.0
    assert rv.pull_ask is True and rv.pull_bid is False

    # Fail-closed on NaN price
    r_nan = shield_v.update("ETH", internal_mid=float("nan"), external_mid=3_000.0)
    assert r_nan.pull_bid is True and r_nan.pull_ask is True and r_nan.halt_reason is not None

    # Trade-list input path: aggressive sell sweep pulls BID only, and reset() clears state cleanly
    shield_v.reset("ETH")
    assert shield_v.latest("ETH") is None
    for _ in range(4):
        rv_sell = shield_v.update(
            "ETH",
            internal_mid=3_000.0,
            external_mid=3_000.0,
            trades=[{"side": "sell", "qty": 5.0}, {"side": "buy", "qty": 0.1}],
        )
    assert rv_sell.pull_bid is True and rv_sell.pull_ask is False
    assert rv_sell.signed_imbalance < -0.85


# ------------------------------------------------------------------------------------------------ 6. Toxic flow ON vs OFF
def test_toxic_informed_flow_loses_less_with_shield_on_vs_off():
    """On a tape with repeated lead-lag toxic informed sweeps, ToxicityShield ON outperforms OFF."""
    ac = mm.AssetConfig(
        symbol="ETH",
        tick_size=0.01,
        lot_size=0.01,
        min_notional=10.0,
        max_inventory_units=50.0,
        max_inventory_usd=200_000.0,
        base_quote_notional_usd=6_000.0,
        kappa=2.0,
        min_half_spread_bp=2.0,
        maker_fee_bp=0.0,
        default_vol_rel=0.001,
        direct_hedge_band_usd=100_000.0,
    )
    sla = mm.SLATarget(min_two_sided_uptime_pct=50.0, max_spread_bp=50.0, min_top_depth_usd=1_000.0)

    # Construct deterministic tape with benign flow interspersed with sharp lead-lag informed sweeps:
    # Step k: Binance/HL jumps +22 bp while Intafaced mid is still stale; informed buyer sweeps our resting ask.
    # Step k+1: Intafaced mid catches up +22 bp, inflicting immediate adverse selection loss on unprotected asks!
    tape = []
    mid = 3_000.0
    for step in range(40):
        ts = 1_700_000_000_000 + step * 1_000
        phase = step % 5
        if phase == 1:
            # Upward external jump: external jumps +22 bp, informed buyer attacks Intafaced ask
            ext_mid = mid * 1.0022
            t_flow = [{"side": "buy", "qty": 2.0}]
            bv, sv = 1.5, 0.0
        elif phase == 2:
            # Intafaced catches up to external jump
            mid = mid * 1.0022
            ext_mid = mid
            t_flow = []
            bv, sv = 0.5, 0.5
        elif phase == 3:
            # Downward external jump: external drops -22 bp, informed seller hits Intafaced bid
            ext_mid = mid * 0.9978
            t_flow = [{"side": "sell", "qty": 2.0}]
            bv, sv = 0.0, 1.5
        elif phase == 4:
            # Intafaced catches up down
            mid = mid * 0.9978
            ext_mid = mid
            t_flow = []
            bv, sv = 0.5, 0.5
        else:
            # Benign balanced flow
            ext_mid = mid
            t_flow = [{"side": "buy", "qty": 0.5}, {"side": "sell", "qty": 0.5}]
            bv, sv = 0.5, 0.5

        tape.append(
            {
                "timestamp_ms": ts,
                "assets": {
                    "ETH": {
                        "mid": round(mid, 2),
                        "external_mid": round(ext_mid, 2),
                        "sigma": 1.5,
                        "buy_volume": bv,
                        "sell_volume": sv,
                        "taker_flow": t_flow,
                    }
                },
            }
        )

    cfg_on = mm.MarketMakerConfig(
        assets=(ac,),
        gamma=1e-4,
        portfolio_beta_hedge_band_usd=100_000.0,
        max_portfolio_net_delta_usd=200_000.0,
        max_portfolio_gross_usd=300_000.0,
        toxicity=mm.ToxicityConfig(enabled=True, lead_lag_pull_bp=10.0, lead_lag_full_halt_bp=40.0),
    )
    cfg_off = mm.MarketMakerConfig(
        assets=(ac,),
        gamma=1e-4,
        portfolio_beta_hedge_band_usd=100_000.0,
        max_portfolio_net_delta_usd=200_000.0,
        max_portfolio_gross_usd=300_000.0,
        toxicity=mm.ToxicityConfig(enabled=False, lead_lag_pull_bp=10.0, lead_lag_full_halt_bp=40.0),
    )

    res_on = mm.run_house_mm_simulation(tape, cfg_on, sla)
    res_off = mm.run_house_mm_simulation(tape, cfg_off, sla)

    pnl_on = res_on["pnl_attribution"]["total_pnl_ex_rebates_usd"]
    pnl_off = res_off["pnl_attribution"]["total_pnl_ex_rebates_usd"]
    markout_on = res_on["pnl_attribution"]["adverse_selection_markout_usd"]
    markout_off = res_off["pnl_attribution"]["adverse_selection_markout_usd"]

    assert pnl_on > pnl_off, f"Expected shield ON ({pnl_on}) > OFF ({pnl_off})"
    assert markout_on > markout_off, f"Expected shield ON markout ({markout_on}) > OFF ({markout_off})"
    assert len(res_on["toxicity_trigger_log"]) > 0
    assert res_on["pnl_attribution"]["reconciliation_error_usd"] < 1e-7
    assert res_off["pnl_attribution"]["reconciliation_error_usd"] < 1e-7


# ------------------------------------------------------------------------------------------------ 7. Inventory & portfolio caps
def test_hard_inventory_cap_and_portfolio_delta_gross_caps():
    cfg = _make_three_asset_config(
        max_portfolio_net_delta_usd=90_000.0,
        max_portfolio_gross_usd=140_000.0,
    )
    quoter = mm.MultiAssetQuoter(cfg)
    m_state = {
        "BTC": {"mid": 100_000.0, "best_bid": 99_999.0, "best_ask": 100_001.0, "sigma": 150.0},
        "ETH": {"mid": 3_000.0, "best_bid": 2_999.5, "best_ask": 3_000.5, "sigma": 6.0},
        "SOL": {"mid": 150.0, "best_bid": 149.95, "best_ask": 150.05, "sigma": 0.4},
    }

    # 1) Per-asset long cap breached on SOL (max_inventory_units=400 or max_inventory_usd=80k -> 400 units @ $150 = $60k)
    b_long = quoter.quote_all(m_state, {"BTC": 0.0, "ETH": 0.0, "SOL": 400.0}, update_shield=False)
    sol_ld = b_long.ladders["SOL"]
    assert sol_ld.kill_mode == mm.KillGateMode.REDUCE_ONLY
    assert sol_ld.allow_bid is False and sol_ld.bids == ()
    assert sol_ld.allow_ask is True and len(sol_ld.asks) >= 1
    assert all(lvl.reduce_only is True for lvl in sol_ld.asks)
    assert sum(lvl.qty for lvl in sol_ld.asks) <= 400.0 + 1e-9

    # 2) Per-asset short cap breached on SOL (-400 units)
    b_short = quoter.quote_all(m_state, {"BTC": 0.0, "ETH": 0.0, "SOL": -400.0}, update_shield=False)
    sol_s = b_short.ladders["SOL"]
    assert sol_s.kill_mode == mm.KillGateMode.REDUCE_ONLY
    assert sol_s.allow_ask is False and sol_s.asks == ()
    assert sol_s.allow_bid is True and len(sol_s.bids) >= 1
    assert all(lvl.reduce_only is True for lvl in sol_s.bids)
    assert sum(lvl.qty for lvl in sol_s.bids) <= 400.0 + 1e-9

    # 3) Portfolio net long delta cap breached ($50k BTC + $45k ETH = $95k > $90k cap)
    b_net = quoter.quote_all(m_state, {"BTC": 0.5, "ETH": 15.0, "SOL": 0.0}, update_shield=False)
    assert b_net.kill_mode == mm.KillGateMode.REDUCE_ONLY
    for sym in ("BTC", "ETH", "SOL"):
        assert b_net.ladders[sym].bids == ()
    assert len(b_net.ladders["BTC"].asks) >= 1
    assert len(b_net.ladders["ETH"].asks) >= 1

    # 4) Portfolio gross cap breached ($75k long BTC + $75k short ETH = $150k gross > $140k, net = $0)
    b_gross = quoter.quote_all(m_state, {"BTC": 0.75, "ETH": -25.0, "SOL": 0.0}, update_shield=False)
    assert b_gross.kill_mode == mm.KillGateMode.REDUCE_ONLY
    assert b_gross.ladders["BTC"].bids == () and len(b_gross.ladders["BTC"].asks) >= 1
    assert all(lvl.reduce_only for lvl in b_gross.ladders["BTC"].asks)
    assert b_gross.ladders["ETH"].asks == () and len(b_gross.ladders["ETH"].bids) >= 1
    assert all(lvl.reduce_only for lvl in b_gross.ladders["ETH"].bids)
    # Flat asset quotes neither side while gross cap is breached
    assert b_gross.ladders["SOL"].bids == () and b_gross.ladders["SOL"].asks == ()


# ------------------------------------------------------------------------------------------------ 8. Drawdown halt
def test_drawdown_halt_pulls_all_quotes_immediately_and_is_sticky():
    cfg = _make_three_asset_config(
        initial_equity_usd=100_000.0,
        max_session_drawdown_usd=4_000.0,
        max_session_drawdown_pct=0.05,
    )
    quoter = mm.MultiAssetQuoter(cfg)
    m_state = {
        "BTC": {"mid": 100_000.0, "best_bid": 99_999.0, "best_ask": 100_001.0, "sigma": 150.0},
        "ETH": {"mid": 3_000.0, "best_bid": 2_999.5, "best_ask": 3_000.5, "sigma": 6.0},
        "SOL": {"mid": 150.0, "best_bid": 149.95, "best_ask": 150.05, "sigma": 0.4},
    }
    invs = {"BTC": 0.2, "ETH": -5.0, "SOL": 0.0}

    # Healthy equity -> quoting normally
    b_ok = quoter.quote_all(m_state, invs, current_equity_usd=102_000.0, update_shield=False)
    assert b_ok.kill_mode == mm.KillGateMode.NORMAL
    assert quoter.peak_equity_usd == pytest.approx(102_000.0)
    assert all(len(ld.bids) > 0 and len(ld.asks) > 0 for ld in b_ok.ladders.values())

    # Drawdown of $4,500 from peak $102,000 (>= $4,000 limit) -> immediate FLATTEN, pull ALL quotes
    b_dd = quoter.quote_all(m_state, invs, current_equity_usd=97_500.0, update_shield=False)
    assert b_dd.kill_mode == mm.KillGateMode.FLATTEN
    assert quoter.drawdown_halted is True
    for ld in b_dd.ladders.values():
        assert ld.bids == () and ld.asks == ()
        assert ld.allow_bid is False and ld.allow_ask is False
    flatten_orders = {o.symbol: o for o in b_dd.hedge_signal.orders}
    assert set(flatten_orders.keys()) == {"BTC", "ETH"}
    assert flatten_orders["BTC"].side == "sell" and flatten_orders["BTC"].hedge_type == "flatten"
    assert flatten_orders["ETH"].side == "buy" and flatten_orders["ETH"].hedge_type == "flatten"

    # Sticky halt: even if equity rebounds without operator reset, quotes stay pulled
    b_still = quoter.quote_all(m_state, {"BTC": 0.0, "ETH": 0.0, "SOL": 0.0}, current_equity_usd=103_000.0, update_shield=False)
    assert b_still.kill_mode == mm.KillGateMode.FLATTEN
    assert all(ld.bids == () and ld.asks == () for ld in b_still.ladders.values())

    # Explicit operator reset restores quoting
    quoter.reset_drawdown_halt(new_peak_equity_usd=103_000.0)
    b_resumed = quoter.quote_all(m_state, {"BTC": 0.0, "ETH": 0.0, "SOL": 0.0}, current_equity_usd=103_000.0, update_shield=False)
    assert b_resumed.kill_mode == mm.KillGateMode.NORMAL
    assert all(len(ld.bids) > 0 and len(ld.asks) > 0 for ld in b_resumed.ladders.values())

    # Percentage drawdown breach triggers even when USD cap is higher
    cfg_pct = _make_three_asset_config(
        initial_equity_usd=100_000.0,
        max_session_drawdown_usd=50_000.0,
        max_session_drawdown_pct=0.03,
    )
    q_pct = mm.MultiAssetQuoter(cfg_pct)
    b_pct = q_pct.quote_all(m_state, invs, current_equity_usd=96_500.0, update_shield=False)
    assert b_pct.kill_mode == mm.KillGateMode.FLATTEN
    assert "session_drawdown_pct_breach" in b_pct.halt_reasons
    assert all(ld.bids == () and ld.asks == () for ld in b_pct.ladders.values())


def test_cross_asset_beta_hedge_execution_and_pnl_reconciliation_with_fake_exchange():
    """Verify live external beta hedge execution & exact PnL reconciliation when passing FakeIntafacedExchange."""
    cfg = _make_three_asset_config(
        portfolio_beta_hedge_band_usd=10_000.0,
        max_hedge_notional_usd=100_000.0,
        external_hedge_fee_bp=4.5,
        external_hedge_slippage_bp=2.0,
        toxicity=mm.ToxicityConfig(enabled=False),
    )
    sla = mm.SLATarget(min_two_sided_uptime_pct=50.0, max_spread_bp=50.0, min_top_depth_usd=1_000.0)
    ex = ia.FakeIntafacedExchange(
        instruments=tuple(a.to_instrument_spec() for a in cfg.assets),
        initial_mids={"BTC": 100_000.0, "ETH": 3_000.0, "SOL": 150.0},
        maker_bp=0.0,
    )

    # Heavy client selling on ETH builds large house long ETH -> triggers cross-asset BTC beta hedge!
    tape = []
    for i in range(6):
        tape.append(
            {
                "timestamp_ms": 1_700_000_000_000 + i * 1_000,
                "assets": {
                    "BTC": {"mid": 100_000.0 + i * 25.0, "sigma": 150.0},
                    "ETH": {
                        "mid": 3_000.0 + i * 1.0,
                        "sigma": 9.0,
                        "taker_flow": [{"side": "sell", "qty": 6.0}] if i < 2 else [],
                    },
                    "SOL": {"mid": 150.0, "sigma": 0.4},
                },
            }
        )

    res = mm.run_house_mm_simulation(tape, cfg, sla, adapter=ex)
    assert res["execution_stats"]["total_hedge_orders"] >= 1
    assert res["pnl_attribution"]["hedge_costs_usd"] > 0.0
    assert res["pnl_attribution"]["reconciliation_error_usd"] < 1e-7
    assert res["execution_stats"]["final_positions"]["BTC"] < 0.0  # Sold BTC to beta-hedge long ETH!
    # Strict JSON roundtrip on complete output
    assert json.loads(json.dumps(res, allow_nan=False))["execution_stats"]["total_hedge_orders"] >= 1


def test_drawdown_halt_in_end_to_end_simulation_flattens_and_stops_quoting():
    ac = mm.AssetConfig(
        symbol="BTC", tick_size=0.1, lot_size=0.01, max_inventory_units=5.0,
        max_inventory_usd=500_000.0, base_quote_notional_usd=100_000.0,
        kappa=0.05, min_half_spread_bp=1.0, direct_hedge_band_usd=500_000.0,
    )
    cfg = mm.MarketMakerConfig(
        assets=(ac,),
        initial_equity_usd=100_000.0,
        max_session_drawdown_usd=2_000.0,
        max_session_drawdown_pct=0.05,
        portfolio_beta_hedge_band_usd=500_000.0,
        max_portfolio_net_delta_usd=500_000.0,
        max_portfolio_gross_usd=500_000.0,
        toxicity=mm.ToxicityConfig(enabled=False),
    )
    sla = mm.SLATarget(min_two_sided_uptime_pct=50.0, max_spread_bp=50.0, min_top_depth_usd=1_000.0)

    # Step 0: taker sells 1.0 BTC into our bid -> we are long 1.0 BTC at ~100,000
    # Step 1: BTC crashes to 97,000 (-$3,000 MTM loss >= $2,000 drawdown cap) -> FLATTEN triggers!
    # Step 2..4: no further quotes emitted
    tape = [
        {"timestamp_ms": 1_700_000_000_000, "assets": {"BTC": {"mid": 100_000.0, "sigma": 50.0, "taker_flow": [{"side": "sell", "qty": 1.0}]}}},
        {"timestamp_ms": 1_700_000_001_000, "assets": {"BTC": {"mid": 97_000.0, "sigma": 50.0}}},
        {"timestamp_ms": 1_700_000_002_000, "assets": {"BTC": {"mid": 98_000.0, "sigma": 50.0, "taker_flow": [{"side": "buy", "qty": 1.0}]}}},
        {"timestamp_ms": 1_700_000_003_000, "assets": {"BTC": {"mid": 99_000.0, "sigma": 50.0}}},
    ]
    res = mm.run_house_mm_simulation(tape, cfg, sla)
    assert res["risk_stats"]["drawdown_halted"] is True
    assert res["risk_stats"]["drawdown_halt_step"] == 1
    assert res["execution_stats"]["final_positions"]["BTC"] == pytest.approx(0.0, abs=1e-9)
    for st in res["step_trace"][1:]:
        assert st["kill_mode"] == "FLATTEN"
        assert st["quotes"]["BTC"]["bids"] == []
        assert st["quotes"]["BTC"]["asks"] == []
    assert res["pnl_attribution"]["reconciliation_error_usd"] < 1e-7


# ------------------------------------------------------------------------------------------------ 9. SLA compliance tracker
def test_sla_compliance_tracker_exact_math_and_rebate_tiers():
    target = mm.SLATarget(
        min_two_sided_uptime_pct=90.0,
        max_spread_bp=20.0,
        min_top_depth_usd=5_000.0,
        maker_rebate_tiers=(
            mm.RebateTier(0.0, 0.5, "Tier1"),
            mm.RebateTier(1_000_000.0, 1.0, "Tier2"),
            mm.RebateTier(10_000_000.0, 1.5, "Tier3"),
        ),
        sla_miss_rebate_bp=0.0,
        projection_window_days=1.0,
    )
    tracker = mm.SLAComplianceTracker(target)

    # BTC: 9/10 steps two-sided at exact 10 bp spread (bid=99950, ask=100050 around mid=100000), depth=$8,000;
    # 1 step pulled (ask=None). Maker volume = $1,200,000 -> Tier2 (1.0 bp) -> realized rebate = $120.00!
    for i in range(9):
        tracker.record_step(
            "BTC", mid_px=100_000.0, bid_px=99_950.0, ask_px=100_050.0,
            bid_depth_usd=8_000.0, ask_depth_usd=10_000.0, maker_volume_usd=120_000.0, step_duration_s=1.0,
        )
    tracker.record_step(
        "BTC", mid_px=100_000.0, bid_px=99_950.0, ask_px=None,
        bid_depth_usd=8_000.0, ask_depth_usd=0.0, maker_volume_usd=120_000.0, step_duration_s=1.0,
    )

    # ETH: 10/10 steps two-sided, depth $6,000, BUT spread is 30 bp (> 20 bp max) -> FAILS SLA -> 0 rebate!
    for _ in range(10):
        tracker.record_step(
            "ETH", mid_px=3_000.0, bid_px=2_995.5, ask_px=3_004.5,
            bid_depth_usd=6_000.0, ask_depth_usd=6_000.0, maker_volume_usd=50_000.0, step_duration_s=1.0,
        )

    sc = tracker.scorecard()
    btc = sc["by_symbol"]["BTC"]
    eth = sc["by_symbol"]["ETH"]

    assert btc["two_sided_uptime_pct"] == pytest.approx(90.0, rel=1e-9)
    assert btc["avg_quoted_spread_bp"] == pytest.approx(10.0, rel=1e-9)
    # 9 steps with min_depth 8000 + 1 step with 0 -> avg 7200 >= 5000
    assert btc["avg_depth_usd"] == pytest.approx(7_200.0, rel=1e-9)
    assert btc["sla_passed"] is True
    assert btc["tier_name"] == "Tier2"  # Portfolio total volume $1.7M >= $1M
    assert btc["achieved_rebate_bp"] == pytest.approx(1.0)
    assert btc["realized_rebate_usd"] == pytest.approx(1_200_000.0 * 1.0e-4, rel=1e-9)

    assert eth["two_sided_uptime_pct"] == pytest.approx(100.0)
    assert eth["avg_quoted_spread_bp"] == pytest.approx(30.0, rel=1e-9)
    assert eth["sla_passed"] is False
    assert eth["tier_name"] == "SLA_MISS"
    assert eth["achieved_rebate_bp"] == pytest.approx(0.0)
    assert eth["realized_rebate_usd"] == pytest.approx(0.0)
    assert sc["all_symbols_passed"] is False


# ------------------------------------------------------------------------------------------------ 10. End-to-end simulation
def _build_balanced_multi_asset_tape(steps: int = 24) -> list[dict]:
    tape = []
    mids = {"BTC": 100_000.0, "ETH": 3_000.0, "SOL": 150.0}
    for i in range(steps):
        ts = 1_700_000_000_000 + i * 1_000
        # Mild mean-reverting oscillation
        wave = math.sin(i * 0.5)
        b_mid = round(mids["BTC"] * (1.0 + 0.0003 * wave), 1)
        e_mid = round(mids["ETH"] * (1.0 + 0.0004 * wave), 2)
        s_mid = round(mids["SOL"] * (1.0 + 0.0005 * wave), 2)
        taker_side = "buy" if i % 2 == 0 else "sell"
        tape.append(
            {
                "timestamp_ms": ts,
                "assets": {
                    "BTC": {
                        "mid": b_mid,
                        "external_mid": b_mid,
                        "buy_volume": 0.2,
                        "sell_volume": 0.2,
                        "taker_flow": [{"side": taker_side, "qty": 0.05}],
                    },
                    "ETH": {
                        "mid": e_mid,
                        "external_mid": e_mid,
                        "buy_volume": 2.0,
                        "sell_volume": 2.0,
                        "taker_flow": [{"side": taker_side, "qty": 1.0}],
                    },
                    "SOL": {
                        "mid": s_mid,
                        "external_mid": s_mid,
                        "buy_volume": 15.0,
                        "sell_volume": 15.0,
                        "taker_flow": [{"side": taker_side, "qty": 10.0}],
                    },
                },
            }
        )
    return tape


def test_end_to_end_simulation_with_simulated_intafaced_adapter_and_standalone(tmp_path):
    cfg = _make_three_asset_config()
    sla = mm.SLATarget(min_two_sided_uptime_pct=95.0, max_spread_bp=25.0, min_top_depth_usd=5_000.0)
    tape = _build_balanced_multi_asset_tape(steps=20)

    # 1) End-to-end with SimulatedIntafacedAdapter (zero disk I/O)
    sim_adapter = mm.SimulatedIntafacedAdapter(
        config=cfg,
        initial_mids={"BTC": 100_000.0, "ETH": 3_000.0, "SOL": 150.0},
        maker_bp=0.0,
    )
    assert isinstance(sim_adapter, ia.IntafacedVenueAdapter)
    assert isinstance(sim_adapter, vs.MultiVenueAdapter)
    assert sim_adapter.order_path == "paper"

    res_sim = mm.run_house_mm_simulation(tape, cfg, sla, adapter=sim_adapter)
    assert res_sim["adapter_mode"] == "SimulatedIntafacedAdapter"
    assert res_sim["execution_stats"]["total_steps"] == 20
    assert res_sim["execution_stats"]["total_maker_fills"] == 60  # 3 assets * 20 steps
    assert res_sim["execution_stats"]["rejected_orders"] == 0
    assert res_sim["pnl_attribution"]["spread_capture_usd"] > 0.0
    assert res_sim["pnl_attribution"]["reconciliation_error_usd"] < 1e-7
    assert res_sim["sla_scorecard"]["all_symbols_passed"] is True
    assert res_sim["sla_scorecard"]["portfolio_realized_rebate_usd"] > 0.0
    assert res_sim["risk_stats"]["drawdown_halted"] is False
    # All resting orders cleanly cancelled at end of replay
    assert sim_adapter.open_orders() == []

    # Strict JSON-safety check (forbids NaN / Infinity)
    encoded = json.dumps(res_sim, allow_nan=False)
    decoded = json.loads(encoded)
    assert decoded["execution_stats"]["total_maker_fills"] == 60

    # 2) Standalone mode (adapter=None)
    res_standalone = mm.run_house_mm_simulation(tape, cfg, sla, adapter=None)
    assert res_standalone["adapter_mode"] == "standalone"
    assert res_standalone["execution_stats"]["total_maker_fills"] == 60
    assert res_standalone["pnl_attribution"]["spread_capture_usd"] == pytest.approx(
        res_sim["pnl_attribution"]["spread_capture_usd"], rel=1e-9
    )
    assert res_standalone["pnl_attribution"]["reconciliation_error_usd"] < 1e-7

    # 3) Real IntafacedVenueAdapter + FakeIntafacedExchange + IntafacedSentJournal
    ex = ia.FakeIntafacedExchange(
        instruments=tuple(a.to_instrument_spec() for a in cfg.assets),
        initial_mids={"BTC": 100_000.0, "ETH": 3_000.0, "SOL": 150.0},
        maker_bp=0.0,
    )
    real_adapter = ia.IntafacedVenueAdapter(ex, ia.IntafacedSentJournal(tmp_path / "mm_e2e.jsonl"))
    res_real = mm.run_house_mm_simulation(tape, cfg, sla, adapter=real_adapter)
    assert res_real["execution_stats"]["total_maker_fills"] == 60
    assert res_real["execution_stats"]["rejected_orders"] == 0
    assert res_real["pnl_attribution"]["total_pnl_ex_rebates_usd"] == pytest.approx(
        res_sim["pnl_attribution"]["total_pnl_ex_rebates_usd"], rel=1e-9
    )


# ------------------------------------------------------------------------------------------------ 11. Causal invariance / lookahead shuffling
def test_causal_invariance_and_lookahead_shuffling():
    """Quotes, toxicity readings, hedges, and fills at steps < split MUST be bit-for-bit invariant to future tape scrambling."""
    cfg = _make_three_asset_config(
        portfolio_beta_hedge_band_usd=15_000.0,
        toxicity=mm.ToxicityConfig(enabled=True, lead_lag_pull_bp=12.0, lead_lag_full_halt_bp=35.0),
    )
    sla = mm.SLATarget()

    rng = random.Random(20261122)
    base_tape = []
    mids = {"BTC": 100_000.0, "ETH": 3_000.0, "SOL": 150.0}
    for i in range(30):
        ts = 1_700_000_000_000 + i * 1_000
        step_assets = {}
        for sym in ("BTC", "ETH", "SOL"):
            drift = 1.0 + rng.uniform(-0.0015, 0.0015)
            mids[sym] = round(mids[sym] * drift, 2 if sym != "BTC" else 1)
            ext_shock = 1.0 + (0.0018 if (i % 7 == 3 and sym == "ETH") else rng.uniform(-0.0004, 0.0004))
            step_assets[sym] = {
                "mid": mids[sym],
                "external_mid": round(mids[sym] * ext_shock, 2 if sym != "BTC" else 1),
                "buy_volume": round(rng.uniform(0.1, 3.0), 3),
                "sell_volume": round(rng.uniform(0.1, 3.0), 3),
                "taker_flow": [
                    {
                        "side": "buy" if rng.random() < 0.5 else "sell",
                        "qty": 0.04 if sym == "BTC" else (0.8 if sym == "ETH" else 8.0),
                    }
                ],
            }
        base_tape.append({"timestamp_ms": ts, "assets": step_assets})

    split = 15

    # Perturbation 1: scramble/shuffle future tape[split:]
    shuffled_tail = copy.deepcopy(base_tape[split:])
    rng_shuf = random.Random(999)
    rng_shuf.shuffle(shuffled_tail)
    for k, row in enumerate(shuffled_tail):
        row["timestamp_ms"] = base_tape[split + k]["timestamp_ms"]
    tape_shuffled = copy.deepcopy(base_tape[:split]) + shuffled_tail

    # Perturbation 2: wild future shocks on tape[split:]
    tape_shocked = copy.deepcopy(base_tape)
    for row in tape_shocked[split:]:
        for sym, st in row["assets"].items():
            st["mid"] = round(st["mid"] * 1.45, 2)
            st["external_mid"] = round(st["mid"] * 0.70, 2)
            st["buy_volume"] = 500.0
            st["sell_volume"] = 0.0
            st["taker_flow"] = [{"side": "buy", "qty": 10.0}]

    # Perturbation 3: truncated tape[:split]
    tape_trunc = copy.deepcopy(base_tape[:split])

    # Run BOTH standalone and SimulatedIntafacedAdapter causal checks
    res_base = mm.run_house_mm_simulation(base_tape, cfg, sla)
    res_shuf = mm.run_house_mm_simulation(tape_shuffled, cfg, sla)
    res_shock = mm.run_house_mm_simulation(tape_shocked, cfg, sla)
    res_trunc = mm.run_house_mm_simulation(tape_trunc, cfg, sla)

    assert res_base["step_trace"][:split] == res_shuf["step_trace"][:split]
    assert res_base["step_trace"][:split] == res_shock["step_trace"][:split]
    assert res_base["step_trace"][:split] == res_trunc["step_trace"][:split]

    ad1 = mm.SimulatedIntafacedAdapter(config=cfg, initial_mids={"BTC": 100_000.0, "ETH": 3_000.0, "SOL": 150.0})
    ad2 = mm.SimulatedIntafacedAdapter(config=cfg, initial_mids={"BTC": 100_000.0, "ETH": 3_000.0, "SOL": 150.0})
    res_ad1 = mm.run_house_mm_simulation(base_tape, cfg, sla, adapter=ad1)
    res_ad2 = mm.run_house_mm_simulation(tape_shuffled, cfg, sla, adapter=ad2)
    assert res_ad1["step_trace"][:split] == res_ad2["step_trace"][:split]


# ------------------------------------------------------------------------------------------------ 12. Static zero-I/O & zero-network audit
def test_zero_network_zero_disk_io_static_audit():
    src = Path(inspect.getsourcefile(mm)).read_text(encoding="utf-8")
    for forbidden in (
        "http://",
        "https://",
        "ws://",
        "wss://",
        "import requests",
        "import urllib",
        "import socket",
        "import httpx",
        "import aiohttp",
        "import ccxt",
        "import svc_trade",
        "import exchange_contract",
        "import svc_quant",
        "time.time(",
        "datetime.now(",
        "open(",
        "write_text(",
        "read_text(",
        "os.fsync(",
        "private_key",
        "mnemonic",
        "seed_phrase",
    ):
        assert forbidden not in src, f"Forbidden token in intafaced_mm_engine.py: {forbidden!r}"
    assert re.search(r"0x[0-9a-fA-F]{40,64}", src) is None

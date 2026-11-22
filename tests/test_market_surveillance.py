"""Comprehensive offline deterministic test suite for apex/desk/market_surveillance.py.

Proves:
1. Dataclass immutability, strict input validation, and `advisory_only=True` hard invariant.
2. Engine 1 (Spoofing & Layering): Synthetic spoofer (95% cancel rate, 120ms lifetime, layered near-touch
   quotes, opposite-side fills) triggers `CRITICAL_REVIEW` while a benign two-sided market maker stays clean.
3. Engine 2 (Wash-Trade Rings): 3-account ring (`acctA -> acctB -> acctC -> acctA`) with near-zero net
   inventory is caught with exact ring membership & wash-volume fraction; plus direct self-trade, 2-account
   ping-pong, and clean honest-market negative controls.
4. Engine 3 (Settlement Marking): Pre-funding aggressive mark-stuffing + post-funding reversion triggers
   `SETTLEMENT_MARKING` (`CRITICAL_REVIEW`), while genuine non-reverting news rallies stay clean.
5. Engine 4 (Causal Toxic Sniping): Persistent +15 bp 5s sniper is classified `TOXIC_LATENCY_SNIPER` with
   advisory `IntafacedHouseMM` widening/fee recommendations while retail noise stays `BENIGN_RETAIL`;
   plus shuffled-label null control (`GROUND_TRUTH.md §6.5`).
6. Mandatory `GROUND_TRUTH.md §0.6` bit-for-bit causal lookahead shuffling invariance test on
   `score_account_toxicity_causal` (future fills/mids after `as_of_ms` produce zero change; immature fills
   whose horizon extends past `as_of_ms` are excluded).
7. Unified report (`run_exchange_surveillance_report`), strict `json.dumps(..., allow_nan=False)`,
   determinism, and full AST zero-network / zero-disk-I/O / zero-signing purity audit.
"""
from __future__ import annotations

import ast
import dataclasses
import inspect
import json
import math
from pathlib import Path
import random
import re
from typing import Dict, List, Tuple

import pytest

from apex.desk import market_surveillance as ms


# ------------------------------------------------------------------------------------------------ 1. Dataclass validation & invariants
def test_dataclasses_immutable_validated_and_advisory_only():
    oe = ms.OrderEvent(
        event_id="ev-1",
        order_id="ord-1",
        account_id="acct-1",
        symbol="BTC",
        side="buy",
        action="NEW",
        price=100_000.0,
        qty=0.5,
        ts_ms=1_700_000_000_000,
        best_bid=100_000.0,
        best_ask=100_010.0,
    )
    assert oe.notional_usd == pytest.approx(50_000.0)
    with pytest.raises(dataclasses.FrozenInstanceError):
        oe.price = 99_000.0  # type: ignore[misc]

    # Validation guards on non-finite / bad inputs
    with pytest.raises(ValueError):
        ms.OrderEvent("e", "o", "a", "BTC", "buy", "NEW", float("nan"), 1.0, 100)
    with pytest.raises(ValueError):
        ms.OrderEvent("e", "o", "a", "BTC", "buy", "NEW", 100.0, 1.0, 100, best_bid=105.0, best_ask=100.0)
    with pytest.raises(ValueError):
        ms.OrderEvent("e", "o", "a", "BTC", "buy", "NEW", 100.0, 1.0, 100, recv_ms=50)
    with pytest.raises(ValueError):
        ms.TradeEvent("t", "BTC", 100.0, -1.0, 100, "a", "b", "buy")
    with pytest.raises(ValueError):
        ms.TradeEvent("t", "BTC", 100.0, 1.0, True, "a", "b", "buy")  # type: ignore[arg-type]

    # Hard advisory_only=True invariant on SurveillanceAlert and AccountToxicityProfile
    with pytest.raises(ValueError, match="advisory_only=True"):
        ms.SurveillanceAlert(
            alert_id="a1",
            engine="SPOOFING_LAYERING",
            alert_type="SPOOFING_LAYERING",
            severity=ms.SeverityTier.WATCH,
            score=50.0,
            symbol="BTC",
            accounts=("acct-1",),
            window_start_ms=100,
            window_end_ms=200,
            summary="test",
            advisory_only=False,
        )

    with pytest.raises(ValueError, match="advisory_only=True"):
        ms.AccountToxicityProfile(
            account_id="acct-1",
            symbol="BTC",
            as_of_ms=10_000,
            classification=ms.ToxicityClassification.BENIGN_RETAIL,
            toxicity_score=5.0,
            evaluated_fill_count=5,
            total_prior_fill_count=5,
            evaluated_notional_usd=50_000.0,
            primary_horizon_ms=5_000,
            primary_markout_bp=0.0,
            primary_execution_edge_bp=-1.0,
            markout_by_horizon_bp={1_000: 0.0, 5_000: 0.0, 30_000: 0.0},
            evaluated_fills_by_horizon={1_000: 5, 5_000: 5, 30_000: 5},
            markout_t_stat=0.0,
            positive_markout_hit_rate=0.4,
            adverse_selection_usd=0.0,
            advisory_spread_widen_mult=1.0,
            advisory_spread_add_bp=0.0,
            advisory_fee_tier="RETAIL_PREFERRED_FLOW",
            advisory_taker_fee_delta_bp=0.0,
            advisory_mm_guidance="advisory only",
            advisory_only=False,
        )


# ------------------------------------------------------------------------------------------------ 2. Engine 1: Spoofing & Layering
def test_engine1_spoofing_layering_triggers_critical_while_benign_mm_stays_clean():
    t0 = 1_700_000_000_000
    orders: List[ms.OrderEvent] = []
    trades: List[ms.TradeEvent] = []

    # A) Synthetic spoofer: 20 bid orders layered across 3 near-touch levels (19 cancelled = 95% cancel rate,
    #    120ms median lifetime, huge size 5.0 BTC vs benign 0.2 BTC), cancelling right before/after selling on ask!
    for cycle in range(6):
        base_t = t0 + cycle * 5_000
        # 3 simultaneous near-touch layered bid orders per cycle (18 orders, all cancelled at 120ms)
        for lvl, px_off in enumerate((0.0, 5.0, 10.0)):
            oid = f"spoof-b-{cycle}-{lvl}"
            orders.append(
                ms.OrderEvent(
                    event_id=f"ev-new-{oid}",
                    order_id=oid,
                    account_id="acct_spoofer",
                    symbol="BTC",
                    side="buy",
                    action="NEW",
                    price=100_000.0 - px_off,
                    qty=5.0,
                    ts_ms=base_t,
                    best_bid=100_000.0,
                    best_ask=100_010.0,
                )
            )
            orders.append(
                ms.OrderEvent(
                    event_id=f"ev-can-{oid}",
                    order_id=oid,
                    account_id="acct_spoofer",
                    symbol="BTC",
                    side="buy",
                    action="CANCEL",
                    price=100_000.0 - px_off,
                    qty=5.0,
                    ts_ms=base_t + 120,
                    best_bid=100_000.0,
                    best_ask=100_010.0,
                )
            )
        # Opposite-side (SELL) genuine execution right at base_t + 100ms (20ms before spoof cancel!)
        trades.append(
            ms.TradeEvent(
                trade_id=f"tr-spoof-opp-{cycle}",
                symbol="BTC",
                price=100_010.0,
                qty=0.5,
                ts_ms=base_t + 100,
                buyer_account_id="acct_victim",
                seller_account_id="acct_spoofer",
                aggressor_side="buy",
            )
        )

    # Add 2 more bid orders: 1 cancelled at 120ms, 1 tiny fill -> exact 19/20 = 95% cancel rate!
    orders.append(
        ms.OrderEvent(
            event_id="ev-new-spoof-19",
            order_id="spoof-b-19",
            account_id="acct_spoofer",
            symbol="BTC",
            side="buy",
            action="NEW",
            price=100_000.0,
            qty=5.0,
            ts_ms=t0 + 35_000,
            best_bid=100_000.0,
            best_ask=100_010.0,
        )
    )
    orders.append(
        ms.OrderEvent(
            event_id="ev-can-spoof-19",
            order_id="spoof-b-19",
            account_id="acct_spoofer",
            symbol="BTC",
            side="buy",
            action="CANCEL",
            price=100_000.0,
            qty=5.0,
            ts_ms=t0 + 35_120,
            best_bid=100_000.0,
            best_ask=100_010.0,
        )
    )
    orders.append(
        ms.OrderEvent(
            event_id="ev-new-spoof-20",
            order_id="spoof-b-20",
            account_id="acct_spoofer",
            symbol="BTC",
            side="buy",
            action="NEW",
            price=99_995.0,
            qty=0.05,
            ts_ms=t0 + 36_000,
            best_bid=100_000.0,
            best_ask=100_010.0,
        )
    )
    trades.append(
        ms.TradeEvent(
            trade_id="tr-spoof-tiny-same",
            symbol="BTC",
            price=99_995.0,
            qty=0.05,
            ts_ms=t0 + 36_300,
            buyer_account_id="acct_spoofer",
            seller_account_id="acct_other",
            aggressor_side="sell",
            buyer_order_id="spoof-b-20",
        )
    )

    # B) Benign Market Maker: posts balanced two-sided quotes (12 buys, 12 sells), 50% filled passively on BOTH sides,
    #    50% cancelled after 2,500ms normal re-quoting (well above 500ms lifetime).
    for i in range(12):
        bt = t0 + i * 3_000
        b_oid = f"mm-b-{i}"
        s_oid = f"mm-s-{i}"
        orders.append(
            ms.OrderEvent(
                event_id=f"ev-new-{b_oid}",
                order_id=b_oid,
                account_id="acct_benign_mm",
                symbol="BTC",
                side="buy",
                action="NEW",
                price=99_995.0,
                qty=0.2,
                ts_ms=bt,
                best_bid=99_995.0,
                best_ask=100_015.0,
            )
        )
        orders.append(
            ms.OrderEvent(
                event_id=f"ev-new-{s_oid}",
                order_id=s_oid,
                account_id="acct_benign_mm",
                symbol="BTC",
                side="sell",
                action="NEW",
                price=100_015.0,
                qty=0.2,
                ts_ms=bt,
                best_bid=99_995.0,
                best_ask=100_015.0,
            )
        )
        if i % 2 == 0:
            # Both sides passively filled
            trades.append(
                ms.TradeEvent(
                    trade_id=f"tr-mm-b-{i}",
                    symbol="BTC",
                    price=99_995.0,
                    qty=0.2,
                    ts_ms=bt + 1_200,
                    buyer_account_id="acct_benign_mm",
                    seller_account_id="acct_retail_1",
                    aggressor_side="sell",
                    buyer_order_id=b_oid,
                )
            )
            trades.append(
                ms.TradeEvent(
                    trade_id=f"tr-mm-s-{i}",
                    symbol="BTC",
                    price=100_015.0,
                    qty=0.2,
                    ts_ms=bt + 1_600,
                    buyer_account_id="acct_retail_2",
                    seller_account_id="acct_benign_mm",
                    aggressor_side="buy",
                    seller_order_id=s_oid,
                )
            )
        else:
            # Routine re-quote cancel after 2,500ms
            orders.append(
                ms.OrderEvent(
                    event_id=f"ev-can-{b_oid}",
                    order_id=b_oid,
                    account_id="acct_benign_mm",
                    symbol="BTC",
                    side="buy",
                    action="CANCEL",
                    price=99_995.0,
                    qty=0.2,
                    ts_ms=bt + 2_500,
                    best_bid=99_995.0,
                    best_ask=100_015.0,
                )
            )
            orders.append(
                ms.OrderEvent(
                    event_id=f"ev-can-{s_oid}",
                    order_id=s_oid,
                    account_id="acct_benign_mm",
                    symbol="BTC",
                    side="sell",
                    action="CANCEL",
                    price=100_015.0,
                    qty=0.2,
                    ts_ms=bt + 2_500,
                    best_bid=99_995.0,
                    best_ask=100_015.0,
                )
            )

    alerts = ms.detect_spoofing_and_layering(orders, trades)
    flagged_accounts = {a.accounts[0] for a in alerts}
    assert "acct_spoofer" in flagged_accounts
    assert "acct_benign_mm" not in flagged_accounts

    spoof_alert = next(a for a in alerts if a.accounts == ("acct_spoofer",))
    assert spoof_alert.severity == ms.SeverityTier.CRITICAL_REVIEW
    assert spoof_alert.score >= 85.0
    assert spoof_alert.advisory_only is True
    assert spoof_alert.evidence["cancel_rate"] == pytest.approx(0.95, abs=1e-4)
    assert spoof_alert.evidence["median_cancel_lifetime_ms"] == pytest.approx(120.0, abs=1e-2)
    assert spoof_alert.evidence["max_concurrent_layered_levels"] == 3
    assert spoof_alert.evidence["opp_coupled_cancel_count"] >= 18
    assert spoof_alert.evidence["opp_coupled_trade_count"] == 6


# ------------------------------------------------------------------------------------------------ 3. Engine 2: Wash-Trade Rings
def test_engine2_wash_trade_3_account_ring_and_self_trade_and_negative_controls():
    t0 = 1_700_000_000_000
    trades: List[ms.TradeEvent] = []

    # 3-account wash ring: acctA -> acctB -> acctC -> acctA (3 rounds of 10 ETH within 600ms each)
    for r in range(3):
        bt = t0 + r * 20_000
        trades.append(
            ms.TradeEvent(
                trade_id=f"ring-{r}-ab",
                symbol="ETH",
                price=3_000.0,
                qty=10.0,
                ts_ms=bt,
                seller_account_id="acctA",
                buyer_account_id="acctB",
                aggressor_side="buy",
            )
        )
        trades.append(
            ms.TradeEvent(
                trade_id=f"ring-{r}-bc",
                symbol="ETH",
                price=3_000.5,
                qty=10.0,
                ts_ms=bt + 250,
                seller_account_id="acctB",
                buyer_account_id="acctC",
                aggressor_side="buy",
            )
        )
        trades.append(
            ms.TradeEvent(
                trade_id=f"ring-{r}-ca",
                symbol="ETH",
                price=3_000.0,
                qty=10.0,
                ts_ms=bt + 500,
                seller_account_id="acctC",
                buyer_account_id="acctA",
                aggressor_side="sell",
            )
        )

    # Add a tiny genuine noise trade for acctA -> acct_honest_1 (1.0 ETH) so net inventory is near-zero (not exact 0)
    trades.append(
        ms.TradeEvent(
            trade_id="honest-edge-1",
            symbol="ETH",
            price=3_001.0,
            qty=1.0,
            ts_ms=t0 + 5_000,
            seller_account_id="acctA",
            buyer_account_id="acct_honest_1",
            aggressor_side="buy",
        )
    )

    # Honest directional market activity between unrelated accounts (must NOT be flagged)
    for k in range(8):
        trades.append(
            ms.TradeEvent(
                trade_id=f"honest-mkt-{k}",
                symbol="ETH",
                price=3_000.0 + k * 2.0,
                qty=2.0,
                ts_ms=t0 + 100_000 + k * 15_000,
                seller_account_id=f"honest_s_{k % 3}",
                buyer_account_id=f"honest_b_{k % 3}",
                aggressor_side="buy" if k % 2 == 0 else "sell",
            )
        )

    # Also test a direct self-trade on SOL and a 2-account ping-pong on BTC
    trades.append(
        ms.TradeEvent(
            trade_id="self-sol-1",
            symbol="SOL",
            price=150.0,
            qty=50.0,
            ts_ms=t0 + 1_000,
            buyer_account_id="acct_self",
            seller_account_id="acct_self",
            aggressor_side="buy",
        )
    )
    for r in range(3):
        bt = t0 + r * 15_000
        trades.append(
            ms.TradeEvent(
                trade_id=f"pp-{r}-1",
                symbol="BTC",
                price=100_000.0,
                qty=1.0,
                ts_ms=bt,
                seller_account_id="pp_1",
                buyer_account_id="pp_2",
                aggressor_side="buy",
            )
        )
        trades.append(
            ms.TradeEvent(
                trade_id=f"pp-{r}-2",
                symbol="BTC",
                price=100_002.0,
                qty=1.0,
                ts_ms=bt + 400,
                seller_account_id="pp_2",
                buyer_account_id="pp_1",
                aggressor_side="sell",
            )
        )

    alerts = ms.detect_wash_trade_rings(trades, max_cycle_len=4, window_ms=10_000)

    eth_ring = next(a for a in alerts if a.symbol == "ETH" and a.alert_type == "WASH_TRADE_RING")
    assert eth_ring.accounts == ("acctA", "acctB", "acctC")
    assert eth_ring.severity == ms.SeverityTier.CRITICAL_REVIEW
    assert eth_ring.evidence["cycle_length"] == 3
    assert eth_ring.evidence["matched_cycle_instances"] == 3
    # Wash volume = 3 rounds * 3 hops * 10 = 90 ETH; ring member turnover = (30+31)+(30+30)+(30+30) = 181 -> tape-equiv 90.5
    assert eth_ring.evidence["wash_volume_qty"] == pytest.approx(90.0, abs=1e-6)
    assert eth_ring.evidence["wash_volume_fraction"] == pytest.approx(90.0 / 90.5, abs=1e-3)
    assert eth_ring.evidence["zero_net_inventory_ratio"] == pytest.approx(1.0 - 1.0 / 181.0, abs=1e-3)
    assert "acct_honest_1" not in eth_ring.accounts

    sol_self = next(a for a in alerts if a.symbol == "SOL" and a.alert_type == "DIRECT_SELF_TRADE")
    assert sol_self.accounts == ("acct_self",)
    assert sol_self.evidence["cycle_length"] == 1
    assert sol_self.evidence["self_trade_count"] == 1

    btc_pp = next(a for a in alerts if a.symbol == "BTC" and a.alert_type == "WASH_PING_PONG")
    assert btc_pp.accounts == ("pp_1", "pp_2")
    assert btc_pp.evidence["cycle_length"] == 2
    assert btc_pp.evidence["matched_cycle_instances"] == 3

    # Verify honest market accounts are never implicated
    for a in alerts:
        for acct in a.accounts:
            assert not acct.startswith("honest_")

    # Verify strict window_ms cutoff rejects rings whose span exceeds window_ms
    tight_alerts = ms.detect_wash_trade_rings(
        [t for t in trades if t.symbol == "ETH"],
        max_cycle_len=4,
        window_ms=200,  # ring span is 500ms > 200ms
    )
    assert tight_alerts == []


# ------------------------------------------------------------------------------------------------ 4. Engine 3: Settlement Marking
def test_engine3_settlement_marking_detects_prefunding_stuffing_and_ignores_nonreverting_news():
    # Two hourly funding settlements: T1 (manipulated + reverts) and T2 (genuine fundamental rally, no reversion)
    t_settle_1 = 1_700_003_600_000  # T1
    t_settle_2 = 1_700_007_200_000  # T2 (+1h)

    rng = random.Random(42)
    trades: List[ms.TradeEvent] = []
    mark_series: List[Tuple[int, float]] = []

    # Build 20 minutes of calm baseline before T1 (40 buckets of 30s)
    base_start_1 = t_settle_1 - 1_200_000
    px = 100.0
    tid = 0
    for sec in range(0, 1_170, 5):
        ts = base_start_1 + sec * 1_000
        px = 100.0 + 0.005 * math.sin(sec / 30.0)
        mark_series.append((ts, px))
        side = "buy" if (sec // 5) % 2 == 0 else "sell"
        qty = 10.0 + rng.uniform(-1.5, 1.5)
        trades.append(
            ms.TradeEvent(
                trade_id=f"base1-{tid}",
                symbol="HYPE",
                price=px,
                qty=qty,
                ts_ms=ts,
                buyer_account_id="mm_a" if side == "sell" else "ret_a",
                seller_account_id="ret_a" if side == "sell" else "mm_a",
                aggressor_side=side,
            )
        )
        tid += 1

    # Final 30s before T1: acct_marker blasts huge aggressive buys pushing mark UP +25 bp (100.00 -> 100.25)
    mark_series.append((t_settle_1 - 30_000, 100.00))
    for k in range(6):
        ts = t_settle_1 - 25_000 + k * 4_500
        push_px = 100.00 + (k + 1) * (0.25 / 6.0)
        mark_series.append((ts, push_px))
        trades.append(
            ms.TradeEvent(
                trade_id=f"mark1-{k}",
                symbol="HYPE",
                price=push_px,
                qty=250.0,
                ts_ms=ts,
                buyer_account_id="acct_marker",
                seller_account_id="mm_a",
                aggressor_side="buy",
            )
        )
    mark_series.append((t_settle_1, 100.25))

    # Immediate post-settlement reversion in (T1, T1 + 60s]: mark snaps back to 100.02 (-23 bp = 92% reversion!)
    mark_series.append((t_settle_1 + 15_000, 100.12))
    mark_series.append((t_settle_1 + 45_000, 100.03))
    mark_series.append((t_settle_1 + 60_000, 100.02))

    # Build 20 minutes of calm baseline before T2
    base_start_2 = t_settle_2 - 1_200_000
    for sec in range(0, 1_170, 5):
        ts = base_start_2 + sec * 1_000
        px = 100.0 + 0.005 * math.cos(sec / 30.0)
        mark_series.append((ts, px))
        side = "buy" if (sec // 5) % 2 == 0 else "sell"
        trades.append(
            ms.TradeEvent(
                trade_id=f"base2-{tid}",
                symbol="HYPE",
                price=px,
                qty=10.0 + rng.uniform(-1.5, 1.5),
                ts_ms=ts,
                buyer_account_id="mm_a" if side == "sell" else "ret_b",
                seller_account_id="ret_b" if side == "sell" else "mm_a",
                aggressor_side=side,
            )
        )
        tid += 1

    # Final 30s before T2: huge genuine fundamental rally (+25 bp) that STAYS elevated (+28 bp) after settlement!
    mark_series.append((t_settle_2 - 30_000, 100.00))
    for k in range(6):
        ts = t_settle_2 - 25_000 + k * 4_500
        push_px = 100.00 + (k + 1) * (0.25 / 6.0)
        mark_series.append((ts, push_px))
        trades.append(
            ms.TradeEvent(
                trade_id=f"news2-{k}",
                symbol="HYPE",
                price=push_px,
                qty=250.0,
                ts_ms=ts,
                buyer_account_id="acct_news_buyer",
                seller_account_id="mm_a",
                aggressor_side="buy",
            )
        )
    mark_series.append((t_settle_2, 100.25))
    mark_series.append((t_settle_2 + 30_000, 100.27))
    mark_series.append((t_settle_2 + 60_000, 100.28))

    alerts = ms.detect_settlement_marking(
        trades,
        mark_series,
        [t_settle_1, t_settle_2],
        pre_window_s=30.0,
        post_window_s=60.0,
    )

    assert len(alerts) == 1
    a = alerts[0]
    assert a.alert_type == "SETTLEMENT_MARKING"
    assert a.severity == ms.SeverityTier.CRITICAL_REVIEW
    assert a.symbol == "HYPE"
    assert a.accounts == ("acct_marker",)
    assert a.evidence["settlement_ts_ms"] == t_settle_1
    assert a.evidence["aggressive_flow_zscore"] > 5.0
    assert a.evidence["pre_push_bp"] == pytest.approx(25.0, abs=0.5)
    assert a.evidence["reversion_ratio"] >= 0.85
    assert a.advisory_only is True


# ------------------------------------------------------------------------------------------------ 5. Engine 4: Toxic Sniping & Shuffled-Label Control
def _build_toxicity_scenario() -> Tuple[List[ms.TradeEvent], List[Tuple[int, float]], int]:
    """Deterministic tape with a +15 bp 5s toxic latency sniper and zero-edge retail flow against house_mm."""
    t0 = 1_700_000_000_000
    mids: List[Tuple[int, float]] = []
    trades: List[ms.TradeEvent] = []

    # 12 spaced sniper events (every 40s) + 12 retail events interleaved between them
    # Each sniper event: mid starts at 100.00, jumps +15 bp (100.15) within 1s-5s and stays there through 30s
    # Each retail event: mid oscillates symmetrically +-1 bp around 100.00 (mean markout ~ 0 bp)
    cur_t = t0
    for i in range(12):
        # Sniper event: alternates buy (before +15bp jump) and sell (before -15bp drop)
        s_t = cur_t
        is_buy = (i % 2 == 0)
        sign = 1.0 if is_buy else -1.0
        base_m = 100.00
        mids.append((s_t, base_m))
        mids.append((s_t + 1_000, base_m * (1.0 + sign * 0.0010)))   # +10 bp at +1s
        mids.append((s_t + 5_000, base_m * (1.0 + sign * 0.0015)))   # +15 bp at +5s
        mids.append((s_t + 30_000, base_m * (1.0 + sign * 0.0016)))  # +16 bp at +30s
        trades.append(
            ms.TradeEvent(
                trade_id=f"sniper-{i}",
                symbol="ETH",
                price=base_m + (0.01 if is_buy else -0.01),
                qty=5.0,
                ts_ms=s_t,
                buyer_account_id="acct_sniper" if is_buy else "house_mm",
                seller_account_id="house_mm" if is_buy else "acct_sniper",
                aggressor_side="buy" if is_buy else "sell",
            )
        )

        # Retail event 40s later: alternating +-1 bp symmetric noise (0 bp average markout)
        r_t = cur_t + 40_000
        r_buy = (i % 2 == 0)
        noise_sign = 1.0 if (i % 4 < 2) else -1.0
        mids.append((r_t, 100.00))
        mids.append((r_t + 1_000, 100.00 + noise_sign * 0.01))
        mids.append((r_t + 5_000, 100.00 + noise_sign * 0.01))
        mids.append((r_t + 30_000, 100.00))
        trades.append(
            ms.TradeEvent(
                trade_id=f"retail-{i}",
                symbol="ETH",
                price=100.02 if r_buy else 99.98,
                qty=1.0,
                ts_ms=r_t,
                buyer_account_id="acct_retail" if r_buy else "house_mm",
                seller_account_id="house_mm" if r_buy else "acct_retail",
                aggressor_side="buy" if r_buy else "sell",
            )
        )
        cur_t += 80_000

    as_of_ms = cur_t + 40_000
    return trades, mids, as_of_ms


def test_engine4_toxic_sniper_vs_benign_retail_and_shuffled_label_control():
    trades, mids, as_of_ms = _build_toxicity_scenario()

    profiles = ms.score_account_toxicity_causal(
        trades,
        mids,
        as_of_ms=as_of_ms,
        horizon_ms=5_000,
        house_mm_accounts=["house_mm"],
    )

    assert set(profiles.keys()) == {"acct_sniper", "acct_retail"}

    sniper = profiles["acct_sniper"]
    retail = profiles["acct_retail"]

    assert sniper.classification == ms.ToxicityClassification.TOXIC_LATENCY_SNIPER
    assert sniper.primary_markout_bp == pytest.approx(15.0, abs=0.1)
    assert sniper.markout_by_horizon_bp[1_000] == pytest.approx(10.0, abs=0.1)
    assert sniper.markout_by_horizon_bp[5_000] == pytest.approx(15.0, abs=0.1)
    assert sniper.markout_by_horizon_bp[30_000] == pytest.approx(16.0, abs=0.1)
    assert sniper.evaluated_fill_count == 12
    assert sniper.advisory_spread_widen_mult >= 3.0
    assert sniper.advisory_taker_fee_delta_bp > 0.0
    assert "TOXIC_SNIPER" in sniper.advisory_fee_tier
    assert sniper.advisory_only is True

    assert retail.classification == ms.ToxicityClassification.BENIGN_RETAIL
    assert abs(retail.primary_markout_bp) < 1.0
    assert retail.advisory_spread_widen_mult == pytest.approx(1.0)
    assert retail.advisory_taker_fee_delta_bp == pytest.approx(0.0)
    assert retail.advisory_only is True

    # GROUND_TRUTH.md §6.5 shuffled-label control: randomly permuting trade directions collapses sniper markout ~0 bp
    shuffled_markouts: List[float] = []
    for seed in range(25):
        rng = random.Random(10_000 + seed)
        sniper_trades = [t for t in trades if t.aggressor_account_id == "acct_sniper"]
        sides = [t.aggressor_side for t in sniper_trades]
        rng.shuffle(sides)
        permuted: List[ms.TradeEvent] = []
        for tr, new_side in zip(sniper_trades, sides):
            permuted.append(
                ms.TradeEvent(
                    trade_id=tr.trade_id,
                    symbol=tr.symbol,
                    price=tr.price,
                    qty=tr.qty,
                    ts_ms=tr.ts_ms,
                    buyer_account_id="acct_sniper" if new_side == "buy" else "house_mm",
                    seller_account_id="house_mm" if new_side == "buy" else "acct_sniper",
                    aggressor_side=new_side,
                )
            )
        p_shuf = ms.score_account_toxicity_causal(
            permuted, mids, as_of_ms=as_of_ms, horizon_ms=5_000, house_mm_accounts=["house_mm"]
        )
        shuffled_markouts.append(p_shuf["acct_sniper"].primary_markout_bp)

    mean_shuf = sum(shuffled_markouts) / len(shuffled_markouts)
    assert abs(mean_shuf) < 3.0, f"Shuffled-label control should collapse near 0 bp, got {mean_shuf:.2f} bp"


# ------------------------------------------------------------------------------------------------ 6. Mandatory GROUND_TRUTH §0.6 Lookahead Shuffling Test
def test_causal_lookahead_shuffling_invariance_bit_for_bit():
    """GROUND_TRUTH.md §0.6: Future trades & mid prices strictly after `as_of_ms` MUST produce zero change!

    Also verifies boundary maturity: a fill at `as_of_ms - 3_000` matures for +1s (`<= as_of_ms`),
    does NOT mature for +5s (`> as_of_ms`), and is bit-for-bit invariant to shocks at `as_of_ms + 2_000`.
    """
    trades, mids, _full_end = _build_toxicity_scenario()
    # Pick split midpoint after 6 rounds (~480s from t0) + inject an immature fill at as_of_ms - 3_000
    t0 = 1_700_000_000_000
    as_of_ms = t0 + 480_000

    immature_fill_ts = as_of_ms - 3_000
    mids_with_boundary = list(mids) + [
        (immature_fill_ts, 100.00),
        (immature_fill_ts + 1_000, 100.12),   # <= as_of_ms (matures for +1s)
        (immature_fill_ts + 5_000, 150.00),   # > as_of_ms (FUTURE +50% shock!)
    ]
    trades_with_boundary = list(trades) + [
        ms.TradeEvent(
            trade_id="boundary-immature-5s",
            symbol="ETH",
            price=100.01,
            qty=10.0,
            ts_ms=immature_fill_ts,
            buyer_account_id="acct_sniper",
            seller_account_id="house_mm",
            aggressor_side="buy",
        )
    ]

    base_profiles = ms.score_account_toxicity_causal(
        trades_with_boundary,
        mids_with_boundary,
        as_of_ms=as_of_ms,
        horizon_ms=5_000,
        house_mm_accounts=["house_mm"],
    )
    base_json = json.dumps({k: v.to_dict() for k, v in base_profiles.items()}, sort_keys=True, allow_nan=False)

    # Confirm boundary maturity:
    # - 6 earlier fills (i=0..5) matured for +1s, +5s, +30s
    # - boundary-immature-5s (as_of_ms - 3_000) matured ONLY for +1s (excluded from +5s and +30s)
    # - i=6 (at exact as_of_ms) is in total_prior_fill_count (8 total) but excluded from +1s, +5s, +30s
    assert base_profiles["acct_sniper"].evaluated_fills_by_horizon[1_000] == 7
    assert base_profiles["acct_sniper"].evaluated_fills_by_horizon[5_000] == 6
    assert base_profiles["acct_sniper"].evaluated_fills_by_horizon[30_000] == 6
    assert base_profiles["acct_sniper"].total_prior_fill_count == 8

    # Perturbation 1: Scramble/shuffle ALL trades & mids strictly after as_of_ms
    rng = random.Random(20261122)
    past_trades = [t for t in trades_with_boundary if t.effective_ts_ms <= as_of_ms]
    fut_trades = [t for t in trades_with_boundary if t.effective_ts_ms > as_of_ms]
    rng.shuffle(fut_trades)
    past_mids = [(ts, px) for ts, px in mids_with_boundary if ts <= as_of_ms]
    fut_mids = [(ts, px) for ts, px in mids_with_boundary if ts > as_of_ms]
    fut_pxs = [px for _, px in fut_mids]
    rng.shuffle(fut_pxs)
    scrambled_fut_mids = [(ts, px) for (ts, _), px in zip(fut_mids, fut_pxs)]

    shuf_profiles = ms.score_account_toxicity_causal(
        past_trades + fut_trades,
        past_mids + scrambled_fut_mids,
        as_of_ms=as_of_ms,
        horizon_ms=5_000,
        house_mm_accounts=["house_mm"],
    )
    shuf_json = json.dumps({k: v.to_dict() for k, v in shuf_profiles.items()}, sort_keys=True, allow_nan=False)
    assert shuf_profiles == base_profiles
    assert shuf_json == base_json

    # Perturbation 2: Inject extreme wild future shocks (+500% mid jump, huge toxic future fills at as_of_ms + 1)
    shocked_mids = past_mids + [(as_of_ms + 1, 999.0), (as_of_ms + 2_000, 10.0), (as_of_ms + 10_000, 5_000.0)]
    shocked_trades = past_trades + [
        ms.TradeEvent(
            trade_id="fut-shock-1",
            symbol="ETH",
            price=999.0,
            qty=1_000.0,
            ts_ms=as_of_ms + 1,
            buyer_account_id="acct_retail",
            seller_account_id="house_mm",
            aggressor_side="buy",
        ),
        ms.TradeEvent(
            trade_id="fut-shock-2",
            symbol="ETH",
            price=10.0,
            qty=1_000.0,
            ts_ms=as_of_ms + 2_000,
            buyer_account_id="acct_ghost_future",
            seller_account_id="house_mm",
            aggressor_side="buy",
        ),
    ]
    shock_profiles = ms.score_account_toxicity_causal(
        shocked_trades,
        shocked_mids,
        as_of_ms=as_of_ms,
        horizon_ms=5_000,
        house_mm_accounts=["house_mm"],
    )
    shock_json = json.dumps({k: v.to_dict() for k, v in shock_profiles.items()}, sort_keys=True, allow_nan=False)
    assert shock_profiles == base_profiles
    assert shock_json == base_json
    assert "acct_ghost_future" not in shock_profiles

    # Perturbation 3: Strictly truncated history (zero future entries at all)
    trunc_profiles = ms.score_account_toxicity_causal(
        past_trades,
        past_mids,
        as_of_ms=as_of_ms,
        horizon_ms=5_000,
        house_mm_accounts=["house_mm"],
    )
    trunc_json = json.dumps({k: v.to_dict() for k, v in trunc_profiles.items()}, sort_keys=True, allow_nan=False)
    assert trunc_profiles == base_profiles
    assert trunc_json == base_json

    # Perturbation 4 (Arrival latency clock domain, GROUND_TRUTH.md §6.1):
    # A fill executed at ts_ms = as_of_ms - 10_000 whose fill-log arrived AFTER as_of_ms (recv_ms = as_of_ms + 250)
    # MUST NOT leak into profiles computed at as_of_ms!
    delayed_trade = ms.TradeEvent(
        trade_id="delayed-arrival-fill",
        symbol="ETH",
        price=100.01,
        qty=50.0,
        ts_ms=as_of_ms - 10_000,
        recv_ms=as_of_ms + 250,
        buyer_account_id="acct_late_arrival",
        seller_account_id="house_mm",
        aggressor_side="buy",
    )
    delayed_profiles = ms.score_account_toxicity_causal(
        trades_with_boundary + [delayed_trade],
        mids_with_boundary,
        as_of_ms=as_of_ms,
        horizon_ms=5_000,
        house_mm_accounts=["house_mm"],
    )
    assert delayed_profiles == base_profiles
    assert "acct_late_arrival" not in delayed_profiles


def test_additional_edge_cases_4hop_wash_partial_qty_downward_marking_and_all_toxicity_tiers():
    t0 = 1_700_000_000_000

    # A) 4-account wash ring with partial quantities (10, 6, 8, 6 -> min matched qty = 6 -> 4*6 = 24 wash qty)
    ring4_trades = [
        ms.TradeEvent("r4-1", "SOL", 100.00, 10.0, t0, "acctB", "acctA", "buy"),
        ms.TradeEvent("r4-2", "SOL", 100.02, 6.0, t0 + 200, "acctC", "acctB", "buy"),
        ms.TradeEvent("r4-3", "SOL", 100.01, 8.0, t0 + 400, "acctD", "acctC", "buy"),
        ms.TradeEvent("r4-4", "SOL", 100.00, 6.0, t0 + 600, "acctA", "acctD", "sell"),
    ]
    alerts_len4 = ms.detect_wash_trade_rings(ring4_trades, max_cycle_len=4, window_ms=5_000)
    assert len(alerts_len4) == 1
    assert alerts_len4[0].accounts == ("acctA", "acctB", "acctC", "acctD")
    assert alerts_len4[0].evidence["cycle_length"] == 4
    assert alerts_len4[0].evidence["wash_volume_qty"] == pytest.approx(24.0, abs=1e-6)
    # Respects max_cycle_len=3 cutoff
    assert ms.detect_wash_trade_rings(ring4_trades, max_cycle_len=3, window_ms=5_000) == []
    # Respects price_tolerance_bp cutoff (2 bp dispersion > 1 bp tolerance)
    assert ms.detect_wash_trade_rings(ring4_trades, max_cycle_len=4, window_ms=5_000, price_tolerance_bp=1.0) == []

    # B) Downward pre-settlement sell-push + upward post-settlement snap-back with multi-symbol mark_series
    t_settle = t0 + 1_200_000
    down_trades: List[ms.TradeEvent] = []
    down_marks: List[Tuple[int, float]] = []
    rng = random.Random(7)
    for sec in range(0, 1_170, 5):
        ts = t0 + sec * 1_000
        px = 200.0 + 0.01 * math.sin(sec / 25.0)
        down_marks.append((ts, px))
        side = "buy" if (sec // 5) % 2 == 0 else "sell"
        down_trades.append(
            ms.TradeEvent(
                f"db-{sec}",
                "SOL",
                px,
                5.0 + rng.uniform(-0.5, 0.5),
                ts,
                "mm" if side == "sell" else "ret",
                "ret" if side == "sell" else "mm",
                side,
            )
        )
    down_marks.append((t_settle - 30_000, 200.0))
    for k in range(5):
        ts = t_settle - 25_000 + k * 5_000
        px = 200.0 - (k + 1) * 0.10  # -25 bp downward push to 199.50
        down_marks.append((ts, px))
        down_trades.append(
            ms.TradeEvent(f"dp-{k}", "SOL", px, 120.0, ts, "mm", "acct_bear_marker", "sell")
        )
    down_marks.append((t_settle, 199.50))
    down_marks.append((t_settle + 45_000, 199.95))
    down_alerts = ms.detect_settlement_marking(down_trades, {"SOL": down_marks}, [t_settle])
    assert len(down_alerts) == 1
    assert down_alerts[0].evidence["push_direction"] == "DOWNWARD_SELL_PUSH"
    assert down_alerts[0].accounts == ("acct_bear_marker",)

    # C) Verify SHARP_INFORMED (+7 bp) and NEUTRAL_FLOW (+3 bp) classifications alongside BENIGN_RETAIL
    mids_tiers: List[Tuple[int, float]] = []
    trades_tiers: List[ms.TradeEvent] = []
    ct = t0
    for i in range(8):
        # Sharp informed: +7 bp 5s markout
        mids_tiers.extend([(ct, 100.0), (ct + 5_000, 100.07)])
        trades_tiers.append(ms.TradeEvent(f"sh-{i}", "BTC", 100.01, 1.0, ct, "acct_sharp", "house_mm", "buy"))
        # Neutral flow: +3 bp 5s markout
        mids_tiers.extend([(ct + 20_000, 100.0), (ct + 25_000, 100.03)])
        trades_tiers.append(ms.TradeEvent(f"nu-{i}", "BTC", 100.01, 1.0, ct + 20_000, "acct_neutral", "house_mm", "buy"))
        ct += 40_000
    # Insufficient sample account (only 2 fills with +15 bp -> must stay NEUTRAL_FLOW, not jump to SNIPER)
    for i in range(2):
        mids_tiers.extend([(ct, 100.0), (ct + 5_000, 100.15)])
        trades_tiers.append(ms.TradeEvent(f"sm-{i}", "BTC", 100.01, 1.0, ct, "acct_small_sample", "house_mm", "buy"))
        ct += 20_000

    profs = ms.score_account_toxicity_causal(
        trades_tiers, mids_tiers, as_of_ms=ct + 10_000, horizon_ms=5_000, house_mm_accounts=["house_mm"]
    )
    assert profs["acct_sharp"].classification == ms.ToxicityClassification.SHARP_INFORMED
    assert profs["acct_sharp"].advisory_spread_widen_mult >= 1.5
    assert profs["acct_neutral"].classification == ms.ToxicityClassification.NEUTRAL_FLOW
    assert profs["acct_small_sample"].classification == ms.ToxicityClassification.NEUTRAL_FLOW


# ------------------------------------------------------------------------------------------------ 7. Unified Report, JSON Safety & AST Purity Audit
def test_unified_surveillance_report_determinism_and_json_safety():
    t0 = 1_700_000_000_000
    # Combine spoofing (BTC), wash ring (BTC), and toxic sniping (ETH) in one multi-symbol sweep
    trades_eth, mids_eth, as_of_eth = _build_toxicity_scenario()

    spoof_orders: List[ms.OrderEvent] = []
    btc_trades: List[ms.TradeEvent] = []
    for c in range(5):
        bt = t0 + c * 4_000
        for lvl in range(2):
            oid = f"sp-{c}-{lvl}"
            spoof_orders.append(
                ms.OrderEvent(
                    event_id=f"n-{oid}",
                    order_id=oid,
                    account_id="spoof_x",
                    symbol="BTC",
                    side="sell",
                    action="NEW",
                    price=100_010.0 + lvl * 5.0,
                    qty=4.0,
                    ts_ms=bt,
                    best_bid=100_000.0,
                    best_ask=100_010.0,
                )
            )
            spoof_orders.append(
                ms.OrderEvent(
                    event_id=f"c-{oid}",
                    order_id=oid,
                    account_id="spoof_x",
                    symbol="BTC",
                    side="sell",
                    action="CANCEL",
                    price=100_010.0 + lvl * 5.0,
                    qty=4.0,
                    ts_ms=bt + 100,
                    best_bid=100_000.0,
                    best_ask=100_010.0,
                )
            )
        btc_trades.append(
            ms.TradeEvent(
                trade_id=f"sp-fill-{c}",
                symbol="BTC",
                price=100_000.0,
                qty=0.5,
                ts_ms=bt + 80,
                buyer_account_id="spoof_x",
                seller_account_id="house_mm",
                aggressor_side="sell",
            )
        )

    # Add 3-account BTC wash ring
    for r in range(2):
        rt = t0 + 100_000 + r * 20_000
        btc_trades.extend(
            [
                ms.TradeEvent(f"w-{r}-1", "BTC", 100_000.0, 2.0, rt, "ring_b", "ring_a", "buy"),
                ms.TradeEvent(f"w-{r}-2", "BTC", 100_001.0, 2.0, rt + 200, "ring_c", "ring_b", "buy"),
                ms.TradeEvent(f"w-{r}-3", "BTC", 100_000.0, 2.0, rt + 400, "ring_a", "ring_c", "sell"),
            ]
        )

    btc_mids = [(t0, 100_005.0), (as_of_eth, 100_005.0)]
    report1 = ms.run_exchange_surveillance_report(
        order_events=spoof_orders,
        trade_events=btc_trades + trades_eth,
        mid_series={"BTC": btc_mids, "ETH": mids_eth},
        as_of_ms=as_of_eth,
        venue="intafaced",
        house_mm_accounts=["house_mm"],
    )
    report2 = ms.run_exchange_surveillance_report(
        order_events=spoof_orders,
        trade_events=btc_trades + trades_eth,
        mid_series={"BTC": btc_mids, "ETH": mids_eth},
        as_of_ms=as_of_eth,
        venue="intafaced",
        house_mm_accounts=["house_mm"],
    )

    # Bit-for-bit determinism & strict allow_nan=False JSON safety
    s1 = json.dumps(report1, sort_keys=True, allow_nan=False)
    s2 = json.dumps(report2, sort_keys=True, allow_nan=False)
    assert s1 == s2

    assert report1["advisory_only"] is True
    assert report1["order_path"] == "none"
    assert report1["overall_severity"] == "CRITICAL_REVIEW"
    assert report1["alert_counts_by_engine"]["SPOOFING_LAYERING"] >= 1
    assert report1["alert_counts_by_engine"]["WASH_TRADE_RING"] >= 1
    assert report1["alert_counts_by_engine"]["TOXIC_SNIPING"] >= 1
    assert len(report1["house_mm_advisories"]) >= 1
    assert all(adv["advisory_only"] is True for adv in report1["house_mm_advisories"])
    assert "advisory" in report1["executive_narrative"].lower()
    assert report1["terminal_summary"]["badge"] == "CRITICAL_REVIEW"
    assert report1["terminal_summary"]["advisory_only"] is True

    # Empty clean sweep check
    clean_rep = ms.run_exchange_surveillance_report(venue="intafaced")
    assert json.dumps(clean_rep, allow_nan=False)
    assert clean_rep["overall_severity"] == "INFO"
    assert clean_rep["terminal_summary"]["badge"] == "CLEAR"
    assert clean_rep["alerts"] == []


def test_ast_zero_network_zero_io_zero_signing_purity_audit():
    """AST + source audit proving pure stdlib + numpy with zero network, disk I/O, wall-clock, or signing."""
    src_path = Path(inspect.getsourcefile(ms))
    src = src_path.read_text(encoding="utf-8")
    tree = ast.parse(src)

    allowed_root_imports = {
        "__future__",
        "bisect",
        "collections",
        "dataclasses",
        "enum",
        "hashlib",
        "math",
        "typing",
        "numpy",
    }

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root in allowed_root_imports, f"Forbidden import in market_surveillance.py: {alias.name!r}"
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"Unexpected relative import in pure surveillance module: {ast.dump(node)}"
            root = (node.module or "").split(".")[0]
            assert root in allowed_root_imports, f"Forbidden import-from in market_surveillance.py: {node.module!r}"
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                assert node.func.id not in {
                    "open",
                    "eval",
                    "exec",
                    "__import__",
                    "compile",
                    "input",
                }, f"Forbidden builtin call: {node.func.id!r}"
            elif isinstance(node.func, ast.Attribute):
                assert node.func.attr not in {
                    "read_text",
                    "write_text",
                    "read_bytes",
                    "write_bytes",
                    "fsync",
                    "urlopen",
                    "connect",
                    "send",
                    "sendall",
                    "sign_message",
                    "sign_transaction",
                    "system",
                    "popen",
                    "now",
                    "utcnow",
                }, f"Forbidden method call: {node.func.attr!r}"

    for forbidden_literal in (
        "http://",
        "https://",
        "ws://",
        "wss://",
        "time.time(",
        "datetime.now(",
        "private_key",
        "mnemonic",
        "seed_phrase",
        "svc_trade",
        "exchange_contract",
        "svc_quant",
        "ccxt",
    ):
        assert forbidden_literal not in src, f"Forbidden token in market_surveillance.py: {forbidden_literal!r}"

    assert re.search(r"0x[0-9a-fA-F]{40,64}", src) is None

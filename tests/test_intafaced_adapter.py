"""Offline deterministic tests for apex/desk/intafaced_adapter.py.

Verifies:
1. Avellaneda-Stoikov reservation skew pulls inventory back to 0 under random flow (plus formula & skew clamp).
2. Informed-flow toxicity gate smoothly widens spread, then pulls both quotes past `toxic_cutoff`.
3. Post-only ALO quotes NEVER cross the touch after exact Decimal tick rounding (and simulator rejects crossing ALO).
4. Idempotent cloid retry + SentJournal persistence + lookup-before-resend prevent double fills under timeout/crash/reconnect.
5. VenueHealth.HALTED and DEGRADED block openings while always allowing reductions, cancels, and flattens.
6. External hedge plan matches exact excess inventory across Hyperliquid/CEXs and respects venue caps & health.
7. Failure modes: sequence gaps, out-of-order fill deduplication, partial fills during cancel/replace, stale books, 429s,
   torn journal tails, foreign fills, causal lookahead invariance, read-only desk_snapshot(), and zero live endpoints/keys.
"""
from __future__ import annotations

import inspect
import math
import random
import re
from decimal import Decimal
from pathlib import Path

import pytest

from apex.desk import intafaced_adapter as ia
from apex.desk import venue_spine as vs


# ------------------------------------------------------------------------------------------------ 1. A-S reservation skew
def test_as_reservation_formula_and_inventory_skew_clamp():
    mm = ia.IntafacedHouseMM(symbol="ETH", max_skew_frac=0.05)

    # Exact A-S reservation formula r = mid - q * gamma * sigma^2 when external_mid == mid
    q = mm.compute_quotes(
        mid=100.0,
        sigma=1.0,
        inventory=2.0,
        max_inventory=10.0,
        gamma=0.1,
        kappa=1.5,
        toxic_score=0.0,
        external_mid=100.0,
        fee_bp=0.0,
        tick_size=0.01,
    )
    expected_r = 100.0 - 2.0 * 0.1 * (1.0 ** 2)
    expected_half = 0.5 * 0.1 * (1.0 ** 2) + (1.0 / 0.1) * math.log(1.0 + 0.1 / 1.5)
    assert q.reservation == pytest.approx(expected_r, rel=1e-12)
    assert q.half_spread == pytest.approx(expected_half, rel=1e-12)
    assert q.skew_clamped is False
    assert q.bid is not None and q.ask is not None and q.bid < q.ask

    # Extreme sigma triggers inventory-skew clamp so reservation stays bounded & positive
    q_extreme = mm.compute_quotes(
        mid=100.0,
        sigma=50.0,
        inventory=5.0,
        max_inventory=10.0,
        gamma=0.2,
        kappa=1.5,
        toxic_score=0.0,
        external_mid=100.0,
        fee_bp=1.0,
        tick_size=0.01,
    )
    assert q_extreme.skew_clamped is True
    assert q_extreme.skew == pytest.approx(5.0, rel=1e-12)  # 5% of 100.0
    assert q_extreme.reservation == pytest.approx(95.0, rel=1e-12)

    # At max_inventory (+10): bid is suppressed (ask-only reducing side)
    q_max_long = mm.compute_quotes(
        mid=100.0, sigma=1.0, inventory=10.0, max_inventory=10.0,
        gamma=0.1, kappa=1.5, toxic_score=0.0, external_mid=100.0, fee_bp=1.0, tick_size=0.01,
    )
    assert q_max_long.bid is None and q_max_long.ask is not None
    assert q_max_long.allow_bid is False and q_max_long.allow_ask is True

    # At -max_inventory (-10): ask is suppressed (bid-only reducing side)
    q_max_short = mm.compute_quotes(
        mid=100.0, sigma=1.0, inventory=-10.0, max_inventory=10.0,
        gamma=0.1, kappa=1.5, toxic_score=0.0, external_mid=100.0, fee_bp=1.0, tick_size=0.01,
    )
    assert q_max_short.bid is not None and q_max_short.ask is None
    assert q_max_short.allow_bid is True and q_max_short.allow_ask is False


def test_as_reservation_skew_pulls_inventory_back_to_zero_under_random_flow():
    """Under symmetric Poisson taker arrivals lambda(delta) = A * exp(-kappa * delta), A-S skew pulls inventory back to 0."""
    mm = ia.IntafacedHouseMM(symbol="ETH")
    mid = 100.0
    sigma = 1.0
    gamma = 0.2
    kappa = 1.5
    max_inv = 10.0
    tick = 0.01

    def simulate_path(start_inv: float, *, use_as_skew: bool, seed: int, steps: int = 350) -> list[float]:
        rng = random.Random(seed)
        inv = start_inv
        path = [inv]
        for _ in range(steps):
            q = mm.compute_quotes(
                mid=mid,
                sigma=sigma,
                inventory=inv if use_as_skew else 0.0,
                max_inventory=max_inv,
                gamma=gamma,
                kappa=kappa,
                toxic_score=0.0,
                external_mid=mid,
                fee_bp=0.0,
                tick_size=tick,
                best_bid=99.99,
                best_ask=100.01,
            )
            # Symmetric random taker arrival intensity decaying with distance from mid
            p_hit_bid = (0.45 * math.exp(-kappa * max(0.0, mid - q.bid))) if q.bid is not None else 0.0
            p_lift_ask = (0.45 * math.exp(-kappa * max(0.0, q.ask - mid))) if q.ask is not None else 0.0
            if rng.random() < p_hit_bid and inv < max_inv:
                inv += 1.0
            if rng.random() < p_lift_ask and inv > -max_inv:
                inv -= 1.0
            path.append(inv)
        return path

    # Starting from +7 and -7, A-S pulls inventory firmly back toward 0 across deterministic seeds
    for start in (7.0, -7.0):
        end_invs = [simulate_path(start, use_as_skew=True, seed=100 + s)[-1] for s in range(10)]
        assert abs(sum(end_invs) / len(end_invs)) < 2.0
        assert max(abs(x) for x in end_invs) < abs(start)

    # Starting from flat, A-S achieves strictly lower RMS inventory than unskewed symmetric quoting
    as_path = simulate_path(0.0, use_as_skew=True, seed=77, steps=600)
    flat_path = simulate_path(0.0, use_as_skew=False, seed=77, steps=600)
    rms_as = math.sqrt(sum(x * x for x in as_path) / len(as_path))
    rms_flat = math.sqrt(sum(x * x for x in flat_path) / len(flat_path))
    assert rms_as < rms_flat


# ------------------------------------------------------------------------------------------------ 2. Toxicity gate
def test_toxicity_gate_widens_then_pulls_quotes():
    mm = ia.IntafacedHouseMM(symbol="BTC", toxic_cutoff=0.75, toxic_widen_mult=2.5)
    spreads = []
    for tox in (0.0, 0.2, 0.45, 0.70):
        q = mm.compute_quotes(
            mid=50_000.0,
            sigma=25.0,
            inventory=0.0,
            max_inventory=2.0,
            gamma=0.01,
            kappa=0.05,
            toxic_score=tox,
            external_mid=50_000.0,
            fee_bp=1.5,
            tick_size=0.5,
        )
        assert q.toxic_halted is False
        assert q.bid is not None and q.ask is not None
        spreads.append(q.ask - q.bid)

    assert spreads[0] < spreads[1] < spreads[2] < spreads[3]

    # At and above cutoff (and NaN): full quote pullback
    for bad_tox in (0.75, 1.1, float("nan")):
        q_halt = mm.compute_quotes(
            mid=50_000.0,
            sigma=25.0,
            inventory=0.0,
            max_inventory=2.0,
            gamma=0.01,
            kappa=0.05,
            toxic_score=bad_tox,
            external_mid=50_000.0,
            fee_bp=1.5,
            tick_size=0.5,
        )
        assert q_halt.toxic_halted is True
        assert q_halt.bid is None and q_halt.ask is None
        assert q_halt.allow_bid is False and q_halt.allow_ask is False
        assert q_halt.reason == "toxic_pullback"

    snap = mm.desk_snapshot()
    assert snap["toxic_halted"] is True
    assert snap["quotes"]["bid"] is None and snap["quotes"]["ask"] is None


# ------------------------------------------------------------------------------------------------ 3. ALO touch safety
def test_alo_post_only_never_crosses_touch_after_tick_rounding(tmp_path):
    spec = vs.InstrumentSpec(ia.INTAFACED_VENUE_NAME, "ETH", tick_size=0.05, lot_size=0.01, min_notional=10.0)
    ex = ia.FakeIntafacedExchange(instruments=[spec], initial_mids={"ETH": 3000.0}, half_spread_ticks=1)
    journal = ia.IntafacedSentJournal(tmp_path / "alo_sent.jsonl")
    adapter = ia.IntafacedVenueAdapter(ex, journal)
    mm = ia.IntafacedHouseMM(symbol="ETH")

    # 1) Direct crossing ALO MUST be rejected by FakeIntafacedExchange
    book = ex.get_book("ETH")
    ok_cross, st_cross, lk_cross = adapter.submit_order(
        "cyc-cross", "ETH", "buy", 0.1, book.best_ask, reduce_only=False, post_only=True, tif="ALO", leg="bad-bid"
    )
    assert ok_cross is False and st_cross == "rejected"
    assert lk_cross is not None and lk_cross.detail == "alo_would_cross_touch"

    # 2) Sweep extreme inventory skews, external-mid jumps, tiny spreads, and various tick sizes
    cases = [
        (3000.0, 2999.95, 3000.05, 0.05, 1.5, -8.0, 3020.0),
        (3000.0, 2999.95, 3000.05, 0.05, 1.5, 8.0, 2980.0),
        (3000.025, 3000.00, 3000.05, 0.05, 5.0, -9.5, 3050.0),
        (3000.025, 3000.00, 3000.05, 0.05, 5.0, 9.5, 2950.0),
    ]
    for idx, (mid, bb, ba, tk, sig, inv, ext_mid) in enumerate(cases):
        ex.set_book_touch("ETH", bb, ba)
        # Test both WITH explicit BBO and WITHOUT explicit BBO (tightest-book bound)
        for pass_bbo in (True, False):
            q = mm.compute_quotes(
                mid=mid,
                sigma=sig,
                inventory=inv,
                max_inventory=10.0,
                gamma=0.5,
                kappa=2.0,
                toxic_score=0.1,
                external_mid=ext_mid,
                fee_bp=1.0,
                tick_size=tk,
                best_bid=bb if pass_bbo else None,
                best_ask=ba if pass_bbo else None,
            )
            assert q.bid is not None and q.ask is not None
            assert q.bid < q.ask
            assert Decimal(str(q.bid)) <= Decimal(str(ba)) - Decimal(str(tk))
            assert Decimal(str(q.ask)) >= Decimal(str(bb)) + Decimal(str(tk))
            assert ia._is_grid_multiple(q.bid, tk)
            assert ia._is_grid_multiple(q.ask, tk)

            # Submitting both sides as ALO post-only succeeds and never gets alo_would_cross_touch
            ok_b, st_b, lk_b = adapter.submit_order(
                f"cyc-{idx}-{pass_bbo}", "ETH", "buy", 0.1, q.bid, post_only=True, tif="ALO", leg="bid"
            )
            ok_a, st_a, lk_a = adapter.submit_order(
                f"cyc-{idx}-{pass_bbo}", "ETH", "sell", 0.1, q.ask, post_only=True, tif="ALO", leg="ask"
            )
            assert ok_b is True and st_b == "open", lk_b
            assert ok_a is True and st_a == "open", lk_a
            assert adapter.cancel(lk_b.client_id) is True
            assert adapter.cancel(lk_a.client_id) is True


# ------------------------------------------------------------------------------------------------ 4. Idempotent cloid retry & crash recovery
def test_idempotent_cloid_retry_prevents_double_fills_under_timeout_and_reconnect(tmp_path):
    journal_path = tmp_path / "intafaced_sent.jsonl"
    ex = ia.FakeIntafacedExchange(initial_mids={"BTC": 100_000.0})
    journal = ia.IntafacedSentJournal(journal_path)
    adapter = ia.IntafacedVenueAdapter(ex, journal)

    # Inject ambiguous timeout: exchange executes the IOC buy, THEN connection times out before response
    ex.fault_timeout_after_execute_next = True
    ok1, st1, lk1 = adapter.submit_order(
        cycle_id="cyc-timeout-1", coin="BTC", side="buy", qty=0.05, limit_px=100_500.0, reduce_only=False, tif="IOC", leg="l0"
    )
    assert ok1 is False and st1 == "submit_uncertain_TimeoutError" and lk1 is None
    assert adapter.health() == vs.VenueHealth.DEGRADED

    # Journal persisted intent -> unknown; blind retry on SAME adapter is strictly blocked
    ok_retry, st_retry, _ = adapter.submit_order(
        cycle_id="cyc-timeout-1", coin="BTC", side="buy", qty=0.05, limit_px=100_500.0, reduce_only=False, tif="IOC", leg="l0"
    )
    assert ok_retry is False and st_retry == "openings_blocked_venue_degraded"
    assert ex.place_order_calls == 1

    # Simulate process crash & restart with fresh adapter reading same durable SentJournal
    adapter2 = ia.IntafacedVenueAdapter(ex, ia.IntafacedSentJournal(journal_path))
    ok_after_crash, st_after_crash, _ = adapter2.submit_order(
        cycle_id="cyc-timeout-1", coin="BTC", side="buy", qty=0.05, limit_px=100_500.0, reduce_only=False, tif="IOC", leg="l0"
    )
    assert ok_after_crash is False and st_after_crash == "unknown_outcome_lookup_required"
    assert ex.place_order_calls == 1

    # Also verify direct venue_spine.submit_idempotent refuses blind resend
    ok_spine, st_spine, _ = vs.submit_idempotent(
        adapter2, adapter2.journal, "cyc-timeout-1", "BTC", "buy", 0.05, 100_500.0, reduce_only=False, leg="l0"
    )
    assert ok_spine is False and st_spine == "unknown_outcome_lookup_required"
    assert ex.place_order_calls == 1

    # Reconcile via lookup resolves the unknown intent to filled with zero double fills
    resolved = adapter2.reconcile_unknown()
    assert len(resolved) == 1
    assert resolved[0].status == "filled" and resolved[0].filled_qty == pytest.approx(0.05)
    assert adapter2.journal.pending_unknown(ia.INTAFACED_VENUE_NAME) == []
    assert ex.get_positions()["BTC"] == pytest.approx(0.05)
    assert len(ex.list_fills()) == 1

    # Even if an identical cloid hits FakeIntafacedExchange directly, exchange deduplicates without double-filling
    cid = adapter2.client_id("cyc-timeout-1", "BTC", "l0")
    replay = ex.place_order(cid, "BTC", "buy", 0.05, 100_500.0, reduce_only=False, tif="IOC")
    assert replay.idempotent_replay is True and replay.filled_qty == pytest.approx(0.05)
    assert ex.get_positions()["BTC"] == pytest.approx(0.05)
    assert len(ex.list_fills()) == 1


# ------------------------------------------------------------------------------------------------ 5. VenueHealth gating
def test_venue_health_halted_and_degraded_block_openings_but_allow_reductions_and_cancels(tmp_path):
    ex = ia.FakeIntafacedExchange(initial_mids={"ETH": 3_000.0})
    journal = ia.IntafacedSentJournal(tmp_path / "health_sent.jsonl")
    adapter = ia.IntafacedVenueAdapter(ex, journal)

    # Establish an initial long position of +1.0 ETH and a resting ALO bid while UP
    ok_init, st_init, _ = adapter.submit_order(
        "cyc-init", "ETH", "buy", 1.0, 3_050.0, reduce_only=False, tif="IOC", leg="open"
    )
    assert ok_init is True and st_init == "filled"
    ok_rest, st_rest, lk_rest = adapter.submit_order(
        "cyc-rest", "ETH", "buy", 0.5, 2_990.0, reduce_only=False, post_only=True, tif="ALO", leg="rest"
    )
    assert ok_rest is True and st_rest == "open" and lk_rest is not None

    # Halt adapter (cancels open resting orders and blocks all new openings)
    halt_res = adapter.halt("operator_emergency_stop")
    assert halt_res["halted"] is True
    assert lk_rest.client_id in halt_res["cancelled"]
    assert adapter.health() == vs.VenueHealth.HALTED

    # Opening while HALTED MUST be blocked without touching exchange
    calls_before = ex.place_order_calls
    ok_open, why_open, _ = adapter.submit_order(
        "cyc-blocked", "ETH", "buy", 0.5, 3_050.0, reduce_only=False, tif="IOC", leg="add"
    )
    assert ok_open is False and why_open == "openings_blocked_venue_halted"
    assert ex.place_order_calls == calls_before

    # Reduction (reduce_only=True) while HALTED MUST be allowed and succeed
    ok_red, st_red, lk_red = adapter.submit_order(
        "cyc-reduce", "ETH", "sell", 0.4, 2_950.0, reduce_only=True, tif="IOC", leg="cut1"
    )
    assert ok_red is True and st_red == "filled" and lk_red is not None and lk_red.filled_qty == pytest.approx(0.4)
    assert ex.get_positions()["ETH"] == pytest.approx(0.6)

    # Resting reduce-only order while HALTED can also be cancelled while HALTED
    ok_rrest, _, lk_rrest = adapter.submit_order(
        "cyc-rrest", "ETH", "sell", 0.2, 3_020.0, reduce_only=True, post_only=True, tif="ALO", leg="rrest"
    )
    assert ok_rrest is True and lk_rrest is not None
    assert adapter.cancel(lk_rrest.client_id) is True

    # CrossVenueRiskBook.fanout_flatten closes remaining 0.6 ETH cleanly while HALTED
    fanout = vs.CrossVenueRiskBook.fanout_flatten([adapter], "global_kill")
    assert fanout["intafaced"]["ok"] is True
    assert fanout["intafaced"]["result"]["status"] == "flattened"
    assert ex.get_positions() == {}


# ------------------------------------------------------------------------------------------------ 6. External hedge sizing & desk_snapshot
def test_external_hedge_plan_matches_excess_inventory_and_desk_snapshot(tmp_path):
    mm = ia.IntafacedHouseMM(symbol="BTC", insurance_fund_usd=250_000.0)
    venues = [
        ia.ExternalVenueCapacity("hyperliquid", max_notional_usd=10_000.0, fee_bp=4.5, health=vs.VenueHealth.UP, priority=0),
        ia.ExternalVenueCapacity("binance", max_notional_usd=20_000.0, fee_bp=5.0, health=vs.VenueHealth.UP, priority=1),
        ia.ExternalVenueCapacity("okx", max_notional_usd=50_000.0, fee_bp=5.0, health=vs.VenueHealth.HALTED, priority=0),
    ]

    # Inside hedge band -> zero orders, zero gap
    p_in = mm.external_hedge_plan(net_client_inventory=8_000.0, hedge_band=10_000.0, external_venues=venues, max_hedge_notional=50_000.0)
    assert p_in.breached is False and p_in.orders == () and p_in.planned_notional_usd == 0.0 and p_in.hedge_gap_usd == 0.0

    # Clients net long +25,000 vs band 10,000 -> house is short -> BUY exact excess 15,000 across UP venues (skip HALTED okx)
    p_buy = mm.external_hedge_plan(net_client_inventory=25_000.0, hedge_band=10_000.0, external_venues=venues, max_hedge_notional=50_000.0)
    assert p_buy.breached is True
    assert p_buy.excess_notional_usd == pytest.approx(15_000.0)
    assert p_buy.planned_notional_usd == pytest.approx(15_000.0)
    assert p_buy.hedge_gap_usd == pytest.approx(0.0)
    assert [o.venue for o in p_buy.orders] == ["hyperliquid", "binance"]
    assert all(o.side == "buy" for o in p_buy.orders)
    assert p_buy.orders[0].notional_usd == pytest.approx(10_000.0)
    assert p_buy.orders[1].notional_usd == pytest.approx(5_000.0)
    assert dict(p_buy.skipped_venues)["okx"] == "openings_blocked_venue_halted"

    # Clients net short -45,000 vs band 10,000 -> excess 35,000, capped by max_hedge_notional 22,000 -> SELL 22,000, gap 13,000
    p_sell = mm.external_hedge_plan(
        net_client_inventory={"BTC": -45_000.0},
        hedge_band=10_000.0,
        external_venues=venues,
        max_hedge_notional=22_000.0,
    )
    assert p_sell.excess_notional_usd == pytest.approx(35_000.0)
    assert p_sell.planned_notional_usd == pytest.approx(22_000.0)
    assert p_sell.hedge_gap_usd == pytest.approx(13_000.0)
    assert all(o.side == "sell" for o in p_sell.orders)
    assert sum(o.notional_usd for o in p_sell.orders) == pytest.approx(22_000.0)

    # Record quotes, fills, external hedges and verify desk_snapshot telemetry contract
    mm.compute_quotes(
        mid=100_000.0, sigma=50.0, inventory=0.2, max_inventory=2.0,
        gamma=0.01, kappa=0.05, toxic_score=0.1, external_mid=100_000.0, fee_bp=1.0, tick_size=0.5,
    )
    mm.record_fill("buy", fill_px=99_980.0, qty=0.1, ref_mid=100_000.0, fee_bp=1.0)
    mm.record_external_hedge("hyperliquid", "BTC", -22_000.0)

    ex = ia.FakeIntafacedExchange()
    ad = ia.IntafacedVenueAdapter(ex, ia.IntafacedSentJournal(tmp_path / "snap.jsonl"))
    snap = mm.desk_snapshot(adapter=ad)

    required_keys = {"net_exposure", "quotes", "hedge_gap", "spread_capture_bp", "toxic_halted", "health_state"}
    assert required_keys <= set(snap.keys())
    assert snap["order_path"] == "paper"
    assert snap["read_only"] is True
    assert snap["health_state"] == "up"
    assert snap["toxic_halted"] is False
    assert snap["hedge_gap"] == pytest.approx(13_000.0)
    assert snap["net_exposure"] == pytest.approx(23_000.0)  # house long +45,000 + external short -22,000
    assert snap["spread_capture_bp"] == pytest.approx(1.0)  # +2.0 bp spread - 1.0 bp maker fee
    assert snap["insurance_guardrail"]["status"] == "ok"

    # Mutating returned snapshot must NOT mutate internal engine telemetry
    snap["quotes"]["bid"] = -999.0
    snap["external_hedges"]["hyperliquid"]["BTC"] = 0.0
    snap2 = mm.desk_snapshot(adapter=ad)
    assert snap2["quotes"]["bid"] != -999.0
    assert snap2["external_hedges"]["hyperliquid"]["BTC"] == pytest.approx(-22_000.0)


# ------------------------------------------------------------------------------------------------ 7. Failure modes & safety
def test_failure_modes_seq_gap_partial_fill_cancel_stale_book_429_torn_journal_and_foreign_fill(tmp_path):
    jpath = tmp_path / "faults.jsonl"
    ex = ia.FakeIntafacedExchange(initial_mids={"ETH": 3_000.0}, level_qty=2.0)
    journal = ia.IntafacedSentJournal(jpath)
    adapter = ia.IntafacedVenueAdapter(ex, journal, max_book_age_ms=2_000)

    # Sequence gap degrades venue until resync_and_recover()
    adapter.read_book_checked("ETH")
    assert adapter.health() == vs.VenueHealth.UP
    ex.inject_sequence_gap(skip=7)
    adapter.read_book_checked("ETH")
    assert adapter.health() == vs.VenueHealth.DEGRADED
    assert adapter.resync_and_recover(["ETH"]) is True
    assert adapter.health() == vs.VenueHealth.UP

    # Partial fill during cancel/replace + out-of-order fill deduplication
    ok, st, lk = adapter.submit_order(
        "cyc-pf", "ETH", "buy", 1.0, 2_999.0, reduce_only=False, post_only=True, tif="ALO", leg="bid0"
    )
    assert ok is True and st == "open" and lk is not None
    # Incoming client seller hits 0.4 of our 1.0 resting bid right before cancel arrives
    fills1 = ex.apply_taker_flow("ETH", taker_side="sell", qty=0.4, limit_px=2_999.0)
    assert len(fills1) == 1 and fills1[0]["qty"] == pytest.approx(0.4)
    assert adapter.cancel(lk.client_id) is True
    assert adapter.lookup(lk.client_id).filled_qty == pytest.approx(0.4)
    assert adapter.lookup(lk.client_id).status == "cancelled"

    # Out-of-order fills returned reversed are deduplicated strictly by fill_id
    ex.fault_out_of_order_fills = True
    seen1 = adapter.fills(since_ms=0)
    seen2 = adapter.fills(since_ms=0)
    assert len(seen1) == 1 and seen2 == []

    # Stale book degrades health
    ex.fault_freeze_book_ms = ex.now_ms
    ex.advance_time(5_000)
    adapter.read_book_checked("ETH")
    assert adapter.health() == vs.VenueHealth.DEGRADED
    ex.fault_freeze_book_ms = None
    ex.advance_time(100)
    assert adapter.resync_and_recover(["ETH"]) is True

    # HTTP 429 degrades venue and engages backoff for openings; after resync, old leg is closed and new leg succeeds
    ex.fault_rate_limit_next = True
    ok_429, st_429, _ = adapter.submit_order(
        "cyc-429", "ETH", "buy", 0.1, 2_990.0, reduce_only=False, post_only=True, tif="ALO", leg="r0"
    )
    assert ok_429 is False and st_429 == "submit_uncertain_RateLimitError"
    assert adapter.health() == vs.VenueHealth.DEGRADED
    ex.advance_time(2_000)
    assert adapter.resync_and_recover(["ETH"]) is True
    ok_reuse, st_reuse, _ = adapter.submit_order(
        "cyc-429", "ETH", "buy", 0.1, 2_990.0, reduce_only=False, post_only=True, tif="ALO", leg="r0"
    )
    assert ok_reuse is False and st_reuse == "id_already_used_not_found_use_new_leg_suffix"
    ok_newleg, st_newleg, lk_newleg = adapter.submit_order(
        "cyc-429", "ETH", "buy", 0.1, 2_990.0, reduce_only=False, post_only=True, tif="ALO", leg="r1"
    )
    assert ok_newleg is True and st_newleg == "open" and lk_newleg is not None
    assert adapter.cancel(lk_newleg.client_id) is True

    # Crossed BBO fails closed without quoting
    q_crossed = ia.IntafacedHouseMM(symbol="ETH").compute_quotes(
        mid=3_000.0, sigma=1.0, inventory=0.0, max_inventory=5.0,
        gamma=0.1, kappa=1.5, toxic_score=0.0, external_mid=3_000.0, fee_bp=1.0, tick_size=0.01,
        best_bid=3_001.0, best_ask=3_000.0,
    )
    assert q_crossed.bid is None and q_crossed.ask is None and q_crossed.reason == "invalid_or_crossed_book"

    # Torn trailing line in SentJournal is safely ignored
    with open(jpath, "ab") as fh:
        fh.write(b'{"venue":"intafaced","client_id":"ifx-deadbeef')  # truncated without newline
    assert adapter.journal.latest_by_id()  # parses all intact prior lines cleanly

    # Foreign fill (outside our cloid namespace) triggers immediate HALTED state
    ex.inject_foreign_fill("ETH", "buy", 0.5, 3_000.0, cloid="rogue-loop-99")
    adapter.fills(since_ms=0)
    assert adapter.health() == vs.VenueHealth.HALTED


def test_end_to_end_house_mm_simulator_loop_and_hedge_telemetry(tmp_path):
    """End-to-end deterministic loop wiring FakeIntafacedExchange + IntafacedVenueAdapter + IntafacedHouseMM."""
    spec = vs.InstrumentSpec(ia.INTAFACED_VENUE_NAME, "ETH", tick_size=0.01, lot_size=0.05, min_notional=10.0)
    ex = ia.FakeIntafacedExchange(instruments=[spec], initial_mids={"ETH": 3_000.0}, half_spread_ticks=2, maker_bp=1.0)
    adapter = ia.IntafacedVenueAdapter(ex, ia.IntafacedSentJournal(tmp_path / "e2e.jsonl"))
    mm = ia.IntafacedHouseMM(symbol="ETH", insurance_fund_usd=100_000.0)

    for step in range(4):
        book = adapter.read_book_checked("ETH")
        mid = 0.5 * (book.best_bid + book.best_ask)
        inv = ex.get_positions().get("ETH", 0.0)
        q = mm.compute_quotes(
            mid=mid, sigma=1.5, inventory=inv, max_inventory=2.0,
            gamma=0.1, kappa=1.5, toxic_score=0.05, external_mid=mid, fee_bp=1.0, tick_size=0.01,
            best_bid=book.best_bid, best_ask=book.best_ask,
        )
        assert q.bid is not None and q.ask is not None
        ok_b, _, lk_b = adapter.submit_order(f"e2e-{step}", "ETH", "buy", 0.25, q.bid, post_only=True, tif="ALO", leg="b")
        ok_a, _, lk_a = adapter.submit_order(f"e2e-{step}", "ETH", "sell", 0.25, q.ask, post_only=True, tif="ALO", leg="a")
        assert ok_b and ok_a and lk_b is not None and lk_a is not None

        # Client sells into our bid on even steps, buys our ask on odd steps
        taker_side = "sell" if step % 2 == 0 else "buy"
        fills = ex.apply_taker_flow("ETH", taker_side=taker_side, qty=0.25)
        assert len(fills) == 1
        for f in adapter.fills(since_ms=0):
            mm.record_fill(f["side"], f["px"], f["qty"], ref_mid=mid, fee_bp=1.0)

        adapter.cancel(lk_b.client_id)
        adapter.cancel(lk_a.client_id)
        ex.advance_time(500)

    # After 2 buys and 2 sells of 0.25 ETH, house is flat and captured positive maker spread net of 1 bp fee
    assert ex.get_positions() == {}
    plan = mm.external_hedge_plan(
        net_client_inventory={"ETH": 0.0},
        hedge_band=5_000.0,
        external_venues=["hyperliquid", "binance"],
        max_hedge_notional=25_000.0,
    )
    assert plan.breached is False
    snap = mm.desk_snapshot(adapter=adapter)
    assert snap["fills_count"] == 4
    assert snap["spread_capture_bp"] > 0.0
    assert snap["health_state"] == "up"
    assert snap["net_exposure"] == pytest.approx(0.0)


def test_causal_lookahead_invariance():
    """Mutating future market states leaves all earlier compute_quotes and external_hedge_plan outputs bit-for-bit identical."""
    mids = [100.0, 100.5, 99.8, 101.2, 102.0, 98.5]
    sigmas = [0.8, 0.9, 1.1, 1.0, 1.4, 2.0]
    invs = [0.0, 1.0, 2.0, -1.0, -3.0, 4.0]
    tox = [0.0, 0.1, 0.3, 0.8, 0.2, 0.0]

    def run_series(m_seq, s_seq, i_seq, t_seq):
        mm = ia.IntafacedHouseMM(symbol="ETH")
        out_q = []
        out_h = []
        for m, s, inv, tx in zip(m_seq, s_seq, i_seq, t_seq):
            out_q.append(mm.compute_quotes(m, s, inv, 10.0, 0.1, 1.5, tx, m, 1.0, 0.01))
            out_h.append(mm.external_hedge_plan(inv * 1_000.0, 1_500.0, ["hyperliquid", "binance"], 10_000.0))
        return out_q, out_h

    q1, h1 = run_series(mids, sigmas, invs, tox)
    # Heavily perturb everything from index 3 onward
    q2, h2 = run_series(
        mids[:3] + [500.0, 10.0, 999.0],
        sigmas[:3] + [25.0, 0.01, 90.0],
        invs[:3] + [9.9, -9.9, 0.0],
        tox[:3] + [0.99, 0.0, 5.0],
    )
    assert q1[:3] == q2[:3]
    assert h1[:3] == h2[:3]


def test_zero_live_endpoints_keys_and_paper_default_guard(tmp_path):
    # 1) Default order_path is paper; live mode strictly requires explicit opt-in
    ex = ia.FakeIntafacedExchange()
    journal = ia.IntafacedSentJournal(tmp_path / "guard.jsonl")
    ad = ia.IntafacedVenueAdapter(ex, journal)
    assert ad.order_path == "paper"
    assert isinstance(ad, vs.MultiVenueAdapter)
    assert isinstance(ex, ia.IntafacedTransport)

    with pytest.raises(PermissionError):
        ia.IntafacedVenueAdapter(ex, journal, order_path="live")

    class _DummyLiveTransport(ia.FakeIntafacedExchange):
        is_live = True

    with pytest.raises(PermissionError):
        ia.IntafacedVenueAdapter(_DummyLiveTransport(), journal, order_path="paper")

    # 2) Insurance guardrail escalates warn_throttle -> halt_openings
    assert ia.check_insurance_guardrail(100_000.0, 100_000.0, 0.0).status == "ok"           # 5x coverage
    assert ia.check_insurance_guardrail(30_000.0, 100_000.0, 0.0).status == "warn_throttle"  # 1.5x coverage
    assert ia.check_insurance_guardrail(10_000.0, 100_000.0, 0.0).status == "halt_openings"  # 0.5x coverage

    # 3) Static source inspection: zero live URLs, zero network libraries, zero external Intafaced imports, zero private keys
    src = Path(inspect.getsourcefile(ia)).read_text(encoding="utf-8")
    for forbidden in (
        "http://",
        "https://",
        "ws://",
        "wss://",
        "api.hyperliquid",
        "import requests",
        "import urllib",
        "import socket",
        "import ccxt",
        "import httpx",
        "import aiohttp",
        "import svc_trade",
        "import exchange_contract",
        "import svc_quant",
        "private_key",
        "mnemonic",
        "seed_phrase",
    ):
        assert forbidden not in src, f"forbidden live/external token found in intafaced_adapter.py: {forbidden!r}"

    # No raw 64-hex private key literals or 40-hex wallet addresses
    assert re.search(r"0x[0-9a-fA-F]{40,64}", src) is None

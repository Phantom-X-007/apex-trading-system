"""Comprehensive offline verification suite for APEX Wave 16B Engine #2:
Runner Leader-Lease Fencing Boundary & Exact-Target-Book Capacity Acceptance Harness.
"""
from __future__ import annotations

import ast
from dataclasses import replace
from decimal import Decimal
import json
from pathlib import Path
import sys

import pytest

from apex.desk import fencing_capacity_harness as fch
from apex.desk.fencing_capacity_harness import (
    CANONICAL_AUM_LADDER,
    CANONICAL_BOOKS,
    EXECUTION_MODE,
    SCHEMA_VERSION,
    FencedExecutionBoundary,
    FencedOrderRequest,
    LogicalIntentJournalEntry,
    MarketLiquiditySpec,
    SharedIntentJournal,
    assert_no_secrets,
    build_fencing_capacity_summary,
    canonical_market_liquidity,
    canonical_target_books,
    canonicalize_symbol,
    derive_cloid,
    derive_logical_order_id,
    evaluate_book_capacity_acceptance,
    partition_drill_replay,
    to_strict_json,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
ENGINE_PATH = REPO_ROOT / "apex" / "desk" / "fencing_capacity_harness.py"


# ---------------------------------------------------------------------------
# 1. Network-Partition Dual-Leader Fencing Drill & Audit Chain Integrity
# ---------------------------------------------------------------------------


def test_partition_drill_zero_stale_leader_orders_and_clean_standby() -> None:
    report = FencedExecutionBoundary.partition_drill_replay()
    report_via_fn = partition_drill_replay()

    # Exact bit-for-bit determinism across repeated runs (zero ambient clock / RNG).
    assert report == report_via_fn
    assert report.drill_passed is True
    assert report.primary_initial_token == 1
    assert report.standby_promoted_token == 2
    assert report.standby_promoted_token > report.primary_initial_token

    # Pre-partition primary worked cleanly; post-partition displaced primary has ZERO accepted orders.
    assert report.pre_partition_primary_accepted == 2
    assert report.stale_leader_attempted_orders >= 9
    assert report.stale_leader_accepted_orders == 0
    assert report.dual_writer_split_brain_orders == 0
    assert report.stale_leader_rejected_orders == report.stale_leader_attempted_orders
    assert report.stale_leader_rejection_rate_pct == Decimal("100.00")

    # Promoted standby executes opening orders cleanly, idempotency rejects duplicates,
    # HALT blocks opening orders, and emergency FLATTEN reductions remain unblockable.
    assert report.standby_opening_accepted == 3
    assert report.duplicate_cloid_rejected == 1
    assert report.standby_halt_blocked_opening == 1
    assert report.standby_emergency_flatten_accepted == 2

    # Tamper-evident hash chain verified end-to-end.
    assert report.audit_chain_valid is True
    assert report.audit_chain_status == "AUDIT_CHAIN_VERIFIED"
    assert len(report.audit_chain_head_sha256) == 64
    assert report.rejection_reason_counts["FENCING_TOKEN_STALE"] >= 6
    assert report.rejection_reason_counts["LEASE_EXPIRED"] >= 1
    assert report.rejection_reason_counts["CLOCK_SKEW_GUARD_EXCEEDED"] >= 1
    assert report.rejection_reason_counts["RUNNER_ID_MISMATCH"] >= 1
    assert report.rejection_reason_counts["FENCING_TOKEN_FUTURE"] >= 1
    assert report.rejection_reason_counts["DUPLICATE_CLOID_REJECTED"] == 1
    assert report.rejection_reason_counts["BOUNDARY_HALTED"] == 1

    # Constitutional safety flags.
    assert report.execution_mode == "PAPER_SHADOW_ONLY"
    assert report.live_order_capable is False
    assert report.fee_schedule_verified is False


def test_boundary_audit_chain_detects_tampering() -> None:
    b = FencedExecutionBoundary()
    b.grant_lease(leader_id="primary", fencing_token=1, issued_at_ms=10_000, lease_expiry_ms=40_000)
    r1 = b.submit_order(FencedOrderRequest("primary", 1, "BTC", "BUY", Decimal("5000")), now_ms=11_000)
    assert r1.accepted is True
    assert b.verify_audit_chain() == (True, "AUDIT_CHAIN_VERIFIED")

    receipts = list(b.audit_receipts())
    tampered = list(receipts)
    tampered[-1] = replace(receipts[-1], notional_usd=Decimal("99999.00"))
    ok, msg = b.verify_audit_chain(tampered)
    assert ok is False
    assert "RECEIPT_HASH_MISMATCH" in msg

    # Broken chain link also detected.
    broken_link = list(receipts)
    broken_link[-1] = replace(receipts[-1], prev_receipt_sha256="f" * 64)
    ok2, msg2 = b.verify_audit_chain(broken_link)
    assert ok2 is False
    assert "PREV_HASH_MISMATCH" in msg2


# ---------------------------------------------------------------------------
# 2. Fencing Boundary Fail-Closed Edge Cases (Expiry, Skew, Clock, Monotonicity)
# ---------------------------------------------------------------------------


def test_expired_lease_skew_guard_and_revocation_fail_closed() -> None:
    b = FencedExecutionBoundary(clock_skew_guard_ms=1_000)
    # No lease yet -> hard reject.
    no_lease = b.submit_order(FencedOrderRequest("pc-primary", 1, "BTC", "BUY", Decimal("1000")), now_ms=1_000)
    assert no_lease.accepted is False
    assert no_lease.reason == "NO_ACTIVE_LEASE"

    b.grant_lease(leader_id="pc-primary", fencing_token=1, issued_at_ms=10_000, lease_expiry_ms=20_000)

    # Just before safe_until_ms (19_000) -> accepted.
    ok_rec = b.submit_order(FencedOrderRequest("pc-primary", 1, "BTC", "BUY", Decimal("1000"), cycle_tag="c1"), now_ms=18_999)
    assert ok_rec.accepted is True

    # Inside clock-skew dead-band [19_000, 20_000) -> rejected CLOCK_SKEW_GUARD_EXCEEDED.
    skew_rec = b.submit_order(FencedOrderRequest("pc-primary", 1, "BTC", "BUY", Decimal("1000"), cycle_tag="c2"), now_ms=19_000)
    assert skew_rec.accepted is False
    assert skew_rec.reason == "CLOCK_SKEW_GUARD_EXCEEDED"

    # Exactly at expiry and past expiry -> rejected LEASE_EXPIRED.
    exp_exact = b.submit_order(FencedOrderRequest("pc-primary", 1, "BTC", "BUY", Decimal("1000"), cycle_tag="c3"), now_ms=20_000)
    assert exp_exact.accepted is False
    assert exp_exact.reason == "LEASE_EXPIRED"

    exp_after = b.submit_order(FencedOrderRequest("pc-primary", 1, "BTC", "BUY", Decimal("1000"), cycle_tag="c4"), now_ms=25_000)
    assert exp_after.accepted is False
    assert exp_after.reason == "LEASE_EXPIRED"

    # Rejected orders MUST NOT have advanced last_observed_now_ms past 18_999 (blocks fast-clock DoS).
    assert b.last_observed_now_ms == 18_999

    # Promote standby after expiry -> token 2; then revoke token 2 -> LEASE_REVOKED.
    b.grant_lease(leader_id="tokyo-standby", fencing_token=2, issued_at_ms=20_000, lease_expiry_ms=50_000)
    b.revoke_lease(now_ms=22_000, reason="MANUAL_MAINTENANCE", expected_token=2)
    rev_rec = b.submit_order(FencedOrderRequest("tokyo-standby", 2, "ETH", "SELL", Decimal("1000"), cycle_tag="c5"), now_ms=22_500)
    assert rev_rec.accepted is False
    assert rev_rec.reason == "LEASE_REVOKED"

    # Retired token 2 can NEVER be re-granted.
    with pytest.raises(ValueError, match="NON_MONOTONIC_FENCING_TOKEN"):
        b.grant_lease(leader_id="tokyo-standby", fencing_token=2, issued_at_ms=23_000, lease_expiry_ms=60_000)


def test_clock_inversion_non_monotonic_token_and_mutual_exclusion() -> None:
    b = FencedExecutionBoundary()
    b.grant_lease(leader_id="leader-a", fencing_token=5, issued_at_ms=100_000, lease_expiry_ms=200_000)

    # Mutual exclusion: leader-b cannot pre-empt an active unexpired lease even with higher token.
    with pytest.raises(ValueError, match="LEASE_HELD_BY_ACTIVE_LEADER"):
        b.grant_lease(leader_id="leader-b", fencing_token=6, issued_at_ms=150_000, lease_expiry_ms=250_000)

    # Non-monotonic tokens rejected fail-closed.
    for bad_tok in (5, 4, 0, -1):
        with pytest.raises(ValueError, match="NON_MONOTONIC_FENCING_TOKEN"):
            b.grant_lease(leader_id="leader-b", fencing_token=bad_tok, issued_at_ms=200_000, lease_expiry_ms=300_000)

    # Advance monotonic clock with valid order at 120_000.
    ok = b.submit_order(FencedOrderRequest("leader-a", 5, "BTC", "BUY", Decimal("2500"), cycle_tag="t1"), now_ms=120_000)
    assert ok.accepted is True
    assert b.last_observed_now_ms == 120_000

    # Clock inversion (now_ms < last_observed_now_ms) fails closed on submit_order.
    inv = b.submit_order(FencedOrderRequest("leader-a", 5, "BTC", "BUY", Decimal("2500"), cycle_tag="t2"), now_ms=119_999)
    assert inv.accepted is False
    assert inv.reason == "CLOCK_REGRESSION_DETECTED"

    # Clock inversion before lease issued_at_ms fails closed too.
    inv2 = b.submit_order(FencedOrderRequest("leader-a", 5, "BTC", "BUY", Decimal("2500"), cycle_tag="t3"), now_ms=99_999)
    assert inv2.accepted is False
    assert inv2.reason == "CLOCK_REGRESSION_DETECTED"

    # Clock inversion fails closed on renew / revoke / grant.
    with pytest.raises(ValueError, match="CLOCK_REGRESSION_DETECTED"):
        b.renew_lease(leader_id="leader-a", fencing_token=5, now_ms=115_000, new_expiry_ms=250_000)
    with pytest.raises(ValueError, match="CLOCK_REGRESSION_DETECTED"):
        b.revoke_lease(now_ms=115_000)

    # Valid renewal preserves fencing_token and extends expiry.
    renewed = b.renew_lease(leader_id="leader-a", fencing_token=5, now_ms=130_000, new_expiry_ms=260_000)
    assert renewed.fencing_token == 5
    assert renewed.lease_expiry_ms == 260_000
    assert renewed.renewal_count == 1

    # Emergency HALT & unblockable FLATTEN from active leader, then clear_halt.
    halt = b.trigger_emergency_halt(runner_id="leader-a", fencing_token=5, now_ms=131_000)
    assert halt.accepted is True
    assert b.halted is True

    # Stale leader cannot clear halt or submit flatten.
    bad_clear = b.clear_halt(runner_id="leader-a", fencing_token=4, now_ms=132_000)
    assert bad_clear.accepted is False
    assert bad_clear.reason == "FENCING_TOKEN_STALE"

    blocked_open = b.submit_order(FencedOrderRequest("leader-a", 5, "ETH", "BUY", Decimal("1500"), "OPEN", cycle_tag="o1"), now_ms=132_000)
    assert blocked_open.accepted is False
    assert blocked_open.reason == "BOUNDARY_HALTED"

    unblocked_flat = b.submit_order(
        FencedOrderRequest("leader-a", 5, "BTC", "SELL", Decimal("2500"), "EMERGENCY_FLATTEN", is_reduction=True, cycle_tag="f1"),
        now_ms=132_500,
    )
    assert unblocked_flat.accepted is True
    assert unblocked_flat.bypassed_halt_for_reduction is True
    assert unblocked_flat.reason == "EMERGENCY_REDUCTION_UNBLOCKABLE_UNDER_HALT"

    resumed = b.clear_halt(runner_id="leader-a", fencing_token=5, now_ms=133_000)
    assert resumed.accepted is True
    assert b.halted is False


def test_nan_inf_and_bool_inputs_fail_closed() -> None:
    # FencedOrderRequest rejects NaN, +/-Inf, bool, zero, and negative notionals and bool tokens.
    for bad_notional in (float("nan"), float("inf"), float("-inf"), Decimal("NaN"), Decimal("Infinity"), True, False, 0, -100, "NaN", "Inf"):
        with pytest.raises(ValueError):
            FencedOrderRequest("runner", 1, "BTC", "BUY", bad_notional)  # type: ignore[arg-type]

    for bad_tok in (True, False, 1.5, float("nan"), "1"):
        with pytest.raises(ValueError):
            FencedOrderRequest("runner", bad_tok, "BTC", "BUY", Decimal("100"))  # type: ignore[arg-type]

    # Boundary rejects bool/float/negative timestamps & guards.
    with pytest.raises(ValueError):
        FencedExecutionBoundary(clock_skew_guard_ms=True)  # type: ignore[arg-type]

    b = FencedExecutionBoundary()
    with pytest.raises(ValueError):
        b.grant_lease(leader_id="r1", fencing_token=True, issued_at_ms=10, lease_expiry_ms=20)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        b.grant_lease(leader_id="r1", fencing_token=1, issued_at_ms=False, lease_expiry_ms=20)  # type: ignore[arg-type]

    b.grant_lease(leader_id="r1", fencing_token=1, issued_at_ms=10, lease_expiry_ms=100)
    req = FencedOrderRequest("r1", 1, "BTC", "BUY", Decimal("100"))
    for bad_now in (True, False, -1, 50.5, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            b.submit_order(req, now_ms=bad_now)  # type: ignore[arg-type]

    # Capacity harness rejects NaN / Inf / bool in weights, liquidity specs, and AUM ladder.
    liq = canonical_market_liquidity()
    for bad_w in (float("nan"), float("inf"), float("-inf"), Decimal("NaN"), True, False):
        with pytest.raises(ValueError):
            evaluate_book_capacity_acceptance("bad", {"BTC": bad_w}, liq)  # type: ignore[dict-item]

    for bad_aum in (float("nan"), float("inf"), Decimal("NaN"), True, False, 0, -5000):
        with pytest.raises(ValueError):
            evaluate_book_capacity_acceptance("bad", {"BTC": Decimal("0.5")}, liq, aum_ladder=[bad_aum])  # type: ignore[list-item]

    for bad_depth in (float("nan"), float("inf"), Decimal("-1"), Decimal("0"), True):
        with pytest.raises(ValueError):
            MarketLiquiditySpec("BTC", bad_depth, Decimal("1000000"), Decimal("1.0"))  # type: ignore[arg-type]

    # Zero half_spread_bp forbidden (no mid fills).
    with pytest.raises(ValueError):
        MarketLiquiditySpec("BTC", Decimal("1000000"), Decimal("100000000"), Decimal("0"))


# ---------------------------------------------------------------------------
# 3. Exact-Target-Book Paired Entry + Crash-Flatten Capacity Acceptance Tests
# ---------------------------------------------------------------------------


def test_stack_core_vs_hl_core_and_all_four_canonical_books_distinct_capacity() -> None:
    books = canonical_target_books()
    liq = canonical_market_liquidity()

    reports = {
        name: evaluate_book_capacity_acceptance(name, books[name], liq, CANONICAL_AUM_LADDER)
        for name in CANONICAL_BOOKS
    }

    hl = reports["hl_core"]
    sc = reports["stack_core"]
    pc = reports["pilot_core"]
    pv3 = reports["apex_prime_v3"]

    # Exact Decimal types on capacity & cost outputs.
    for rep in reports.values():
        assert isinstance(rep.max_accepted_aum_usd, Decimal)
        assert isinstance(rep.analytical_ceiling_aum_usd, Decimal)
        assert rep.paired_cost_strictly_monotonic is True
        assert len(rep.tiers) == 9
        assert [t.aum_usd for t in rep.tiers] == list(CANONICAL_AUM_LADDER)

    # Distinct exact max_accepted_aum_usd across all 4 books (proving single $250k baseline is wrong).
    assert hl.includes_hype_hedge is True
    assert sc.includes_hype_hedge is False
    assert pc.includes_hype_hedge is False
    assert pv3.includes_hype_hedge is False

    assert hl.max_accepted_aum_usd == Decimal("250000.00")
    assert sc.max_accepted_aum_usd == Decimal("500000.00")
    assert pc.max_accepted_aum_usd == Decimal("1000000.00")
    assert pv3.max_accepted_aum_usd == Decimal("5000000.00")
    assert hl.max_accepted_aum_usd < sc.max_accepted_aum_usd < pc.max_accepted_aum_usd < pv3.max_accepted_aum_usd

    # Verify hl_core vs stack_core distinct exact depth/ADV breach profiles at $500k and $1M.
    hl_500k = next(t for t in hl.tiers if t.aum_usd == Decimal("500000.00"))
    sc_500k = next(t for t in sc.tiers if t.aum_usd == Decimal("500000.00"))
    hl_1m = next(t for t in hl.tiers if t.aum_usd == Decimal("1000000.00"))
    sc_1m = next(t for t in sc.tiers if t.aum_usd == Decimal("1000000.00"))

    # hl_core fails at $500k due to HYPE hedge (@107 and HYPE perp) depth breaches (docs/HL_EDGE.md:4796).
    assert hl_500k.accepted is False
    assert hl_500k.depth_breach_count == 2
    assert set(hl_500k.depth_breach_legs) == {"@107", "HYPE"}
    assert hl_500k.adv_breach_count == 0
    assert hl.bottleneck_coin == "@107"
    assert hl.bottleneck_reason == "DEPTH_CEILING"

    # stack_core (no HYPE hedge) passes $500k cleanly with 0 depth & 0 ADV breaches!
    assert sc_500k.accepted is True
    assert sc_500k.depth_breach_count == 0
    assert sc_500k.adv_breach_count == 0

    # At $1M, both breach TRX > 1% ADV, while hl_core ALSO carries the 2 HYPE depth breaches.
    assert hl_1m.adv_breach_count == 1
    assert hl_1m.adv_breach_legs == ("TRX",)
    assert sc_1m.accepted is False
    assert sc_1m.adv_breach_count == 1
    assert sc_1m.adv_breach_legs == ("TRX",)
    assert sc.bottleneck_coin == "TRX"
    assert sc.bottleneck_reason == "ADV_1PCT_CAP"

    # pilot_core honors strict 5% per-coin cap and breaches at $5M.
    assert pc.max_single_leg_weight == Decimal("0.050000")
    assert pc.first_adv_breach_aum_usd == Decimal("5000000.00")

    # apex_prime_v3 scales to $5M on top majors and breaches AAVE depth at $10M.
    assert pv3.first_depth_breach_aum_usd == Decimal("10000000.00")
    assert pv3.bottleneck_coin == "AAVE"
    assert pv3.bottleneck_reason == "DEPTH_CEILING"

    # Strict monotonicity of entry, crash-reduction, and paired round-trip costs across AUM ladder.
    for rep in reports.values():
        for prev_t, cur_t in zip(rep.tiers, rep.tiers[1:]):
            assert cur_t.entry_slippage_bp > prev_t.entry_slippage_bp
            assert cur_t.crash_reduction_slippage_bp > prev_t.crash_reduction_slippage_bp
            assert cur_t.paired_round_trip_cost_bp > prev_t.paired_round_trip_cost_bp
            assert cur_t.paired_cost_usd > prev_t.paired_cost_usd
        for tier in rep.tiers:
            assert tier.entry_slippage_bp > Decimal("0")
            assert tier.crash_reduction_slippage_bp > tier.entry_slippage_bp
            assert tier.paired_round_trip_cost_bp > tier.paired_slippage_bp


def test_exact_decimal_paired_entry_and_crash_flatten_math() -> None:
    """Hand-verify exact Decimal ROUND_HALF_UP entry & 3x-spread / depth/5 crash math."""
    spec = MarketLiquiditySpec(
        symbol="TEST",
        depth_usd=Decimal("100000"),
        adv_usd=Decimal("10000000"),  # 1% ADV = $100,000
        half_spread_bp=Decimal("2.0"),
        taker_fee_bp=Decimal("4.5"),
        daily_vol=Decimal("0.04"),
    )
    aum = Decimal("50000")
    weight = Decimal("0.50")  # notional = $25,000

    rep = evaluate_book_capacity_acceptance(
        "synthetic_single",
        {"TEST": weight},
        {"TEST": spec},
        aum_ladder=[aum, Decimal("250000")],  # $250k -> notional $125k > depth $100k & > 1% ADV $100k
    )

    t0 = rep.tiers[0]
    leg = t0.legs[0]

    # Exact manual derivation:
    # notional = 25_000, u_entry = 0.25, p_adv = 0.0025 -> sqrt(p_adv) = 0.05 (exact!)
    # crash_depth = 100_000 / 5 = 20_000 -> u_crash = 25_000 / 20_000 = 1.25 (> 1 -> overflow = 0.25)
    # entry_slip = 2.0 + 1.5 * 2.0 * 0.25 + 0.10 * 0.04 * 0.05 * 10_000 + 0 = 2.0 + 0.75 + 2.0 = 4.7500 bp
    # crash_slip = (3 * 2.0) + 1.5 * 6.0 * 1.25 + 0.10 * (2 * 0.04) * 0.05 * 10_000 + 25.0 * 0.25
    #            = 6.0 + 11.25 + 4.0 + 6.25 = 27.5000 bp
    # paired_slip = 32.2500 bp; paired_total = 32.25 + 9.0 = 41.2500 bp
    # paired_cost_usd = 25_000 * 41.25 / 10_000 = $103.125 -> ROUND_HALF_UP -> $103.13
    assert leg.notional_usd == Decimal("25000.00")
    assert leg.crash_depth_usd == Decimal("20000.00")
    assert leg.depth_utilization == Decimal("0.250000")
    assert leg.crash_depth_utilization == Decimal("1.250000")
    assert leg.adv_share == Decimal("0.002500")
    assert leg.entry_slippage_bp == Decimal("4.7500")
    assert leg.crash_reduction_slippage_bp == Decimal("27.5000")
    assert leg.paired_slippage_bp == Decimal("32.2500")
    assert leg.paired_round_trip_cost_bp == Decimal("41.2500")
    assert leg.paired_cost_usd == Decimal("103.13")
    assert leg.depth_breach is False
    assert leg.adv_breach is False
    assert leg.crash_depth_breach is True

    # Second rung ($250k -> notional $125k) breaches BOTH depth and 1% ADV.
    t1 = rep.tiers[1]
    assert t1.accepted is False
    assert t1.depth_breach_count == 1
    assert t1.adv_breach_count == 1
    assert "DEPTH_BREACH" in t1.rejection_reasons
    assert "ADV_1PCT_BREACH" in t1.rejection_reasons
    assert rep.max_accepted_aum_usd == Decimal("50000.00")
    assert rep.analytical_ceiling_aum_usd == Decimal("200000.00")


def test_missing_market_liquidity_and_unsorted_ladder_fail_closed() -> None:
    liq = canonical_market_liquidity()
    # Missing coin fails closed with max_accepted_aum_usd == 0.00.
    rep = evaluate_book_capacity_acceptance(
        "missing_coin_book",
        {"BTC": Decimal("0.5"), "UNLISTED_TOKEN": Decimal("-0.5")},
        liq,
        aum_ladder=[Decimal("5000"), Decimal("25000")],
    )
    assert rep.max_accepted_aum_usd == Decimal("0.00")
    assert rep.bottleneck_coin == "UNLISTED_TOKEN"
    assert rep.bottleneck_reason == "MISSING_MARKET_LIQUIDITY"
    assert all(not t.accepted and "MISSING_MARKET_LIQUIDITY" in t.rejection_reasons for t in rep.tiers)

    # Non-ascending / duplicate AUM ladder rejected.
    with pytest.raises(ValueError, match="strictly ascending"):
        evaluate_book_capacity_acceptance("dup", {"BTC": Decimal("0.5")}, liq, aum_ladder=[Decimal("50000"), Decimal("50000")])
    with pytest.raises(ValueError, match="strictly ascending"):
        evaluate_book_capacity_acceptance("desc", {"BTC": Decimal("0.5")}, liq, aum_ladder=[Decimal("50000"), Decimal("25000")])


def test_dict_market_specs_paired_cost_cap_and_min_notional_tracking() -> None:
    # Plain dict liquidity mapping works, detects dust legs (< $10), and enforces max_paired_cost_bp.
    raw_liq = {
        "BTC": {"depth_usd": "1000000", "adv_usd": "500000000", "half_spread_bp": "1.0", "taker_fee_bp": "4.5"},
        "TINY": {"depth_usd": "100000", "adv_usd": "10000000", "half_spread_bp": "2.0", "taker_fee_bp": "4.5"},
    }
    rep = evaluate_book_capacity_acceptance(
        "dict_book",
        {"BTC": Decimal("0.50"), "TINY": Decimal("0.001")},  # at $5k -> TINY = $5 < $10 min_order_usd
        raw_liq,
        aum_ladder=[Decimal("5000"), Decimal("50000")],
        max_paired_cost_bp=Decimal("16.00"),
    )
    assert rep.tiers[0].below_min_notional_legs == ("TINY",)
    assert rep.tiers[0].accepted is True
    # Tight paired cost cap triggers PAIRED_COST_EXCEEDED even before depth/ADV breach.
    tight = evaluate_book_capacity_acceptance(
        "tight_cost_book",
        {"TINY": Decimal("0.50")},
        raw_liq,
        aum_ladder=[Decimal("5000"), Decimal("50000")],
        max_paired_cost_bp=Decimal("25.00"),
    )
    assert tight.tiers[0].accepted is True
    assert tight.tiers[1].accepted is False
    assert "PAIRED_COST_EXCEEDED" in tight.tiers[1].rejection_reasons
    assert tight.max_accepted_aum_usd == Decimal("5000.00")

    # Non-bool is_top_10 fails closed.
    with pytest.raises(ValueError, match="is_top_10"):
        evaluate_book_capacity_acceptance(
            "bad_flag",
            {"BTC": Decimal("0.50")},
            {"BTC": {"depth_usd": "1000000", "adv_usd": "500000000", "is_top_10": "yes"}},
        )


# ---------------------------------------------------------------------------
# 4. Summary Payload, Strict RFC-8259 JSON, PermissionError(live=True), Security & AST Purity
# ---------------------------------------------------------------------------


def test_build_fencing_capacity_summary_strict_json_and_determinism() -> None:
    s1 = build_fencing_capacity_summary()
    s2 = build_fencing_capacity_summary()

    assert s1 == s2
    assert s1["schema_version"] == SCHEMA_VERSION
    assert s1["execution_mode"] == EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert s1["paper_shadow_only"] is True
    assert s1["live_order_capable"] is False
    assert s1["fee_schedule_verified"] is False
    assert s1["is_live_data"] is False
    assert s1["live_claims"] is False
    assert len(s1["summary_sha256"]) == 64

    # All 4 canonical books present.
    assert set(s1["books"].keys()) == set(CANONICAL_BOOKS)
    assert [row["book_name"] for row in s1["capacity_comparison"]] == list(CANONICAL_BOOKS)
    assert s1["fencing_partition_drill"]["drill_passed"] is True
    assert s1["fencing_partition_drill"]["stale_leader_accepted_orders"] == 0

    # Strict RFC-8259 JSON round-trip (allow_nan=False).
    raw = json.dumps(s1, allow_nan=False, sort_keys=True)
    parsed = json.loads(raw)
    assert parsed["summary_sha256"] == s1["summary_sha256"]
    assert "NaN" not in raw and "Infinity" not in raw

    # to_strict_json rejects NaN / Inf and normalizes -0.0.
    assert to_strict_json({"z": -0.0}) == '{"z":0.0}'
    for bad in (float("nan"), float("inf"), float("-inf"), Decimal("NaN"), Decimal("-Infinity")):
        with pytest.raises(ValueError):
            to_strict_json({"bad": bad})


def test_live_true_raises_permission_error_everywhere() -> None:
    with pytest.raises(PermissionError):
        FencedExecutionBoundary(live=True)
    with pytest.raises(PermissionError):
        FencedExecutionBoundary(live="yes")  # type: ignore[arg-type]

    b = FencedExecutionBoundary()
    with pytest.raises(PermissionError):
        b.grant_lease(leader_id="p", fencing_token=1, issued_at_ms=10, lease_expiry_ms=100, live=True)

    b.grant_lease(leader_id="p", fencing_token=1, issued_at_ms=10, lease_expiry_ms=100)
    with pytest.raises(PermissionError):
        b.renew_lease(leader_id="p", fencing_token=1, now_ms=20, new_expiry_ms=200, live=True)
    with pytest.raises(PermissionError):
        b.revoke_lease(now_ms=20, live=True)
    with pytest.raises(PermissionError):
        b.trigger_emergency_halt(runner_id="p", fencing_token=1, now_ms=20, live=True)
    with pytest.raises(PermissionError):
        b.clear_halt(runner_id="p", fencing_token=1, now_ms=20, live=True)
    with pytest.raises(PermissionError):
        b.submit_order(FencedOrderRequest("p", 1, "BTC", "BUY", Decimal("100")), now_ms=20, live=True)
    with pytest.raises(PermissionError):
        FencedExecutionBoundary.partition_drill_replay(live=True)
    with pytest.raises(PermissionError):
        partition_drill_replay(live=True)
    with pytest.raises(PermissionError):
        evaluate_book_capacity_acceptance("hl_core", canonical_target_books()["hl_core"], canonical_market_liquidity(), live=True)
    with pytest.raises(PermissionError):
        build_fencing_capacity_summary(live=True)


def test_assert_no_secrets_rejects_secret_keys_without_echoing_values() -> None:
    sentinel = "SUPER_SECRET_SENTINEL_DO_NOT_ECHO_9911"
    for key in ("private_key", "api_secret", "mnemonic", "walletSeed", "HL_MAINNET_AGENT_KEY", "passphrase"):
        with pytest.raises(ValueError) as exc_info:
            assert_no_secrets({"nested": {key: sentinel}})
        assert sentinel not in str(exc_info.value)


def test_ast_pure_stdlib_zero_io_zero_network_zero_wallclock() -> None:
    """Static AST audit enforcing pure stdlib, zero network, zero disk I/O, zero ambient clock."""
    src = ENGINE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(ENGINE_PATH))

    forbidden_modules = {
        # Third-party / signing / live execution
        "numpy", "pandas", "scipy", "ccxt", "requests", "httpx", "aiohttp",
        "eth_account", "web3", "hyperliquid", "solana", "solders", "yaml",
        # Disk I/O, OS, subprocess, network, ambient wall-clock, RNG
        "os", "pathlib", "io", "shutil", "tempfile", "glob", "sqlite3",
        "socket", "ssl", "http", "urllib", "ftplib", "smtplib", "subprocess",
        "time", "datetime", "random", "secrets", "pickle", "marshal", "ctypes",
    }

    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                imported_roots.add(root)
                assert root not in forbidden_modules, f"Forbidden import: {alias.name}"
                assert root in sys.stdlib_module_names, f"Non-stdlib import: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module != "apex.trials":
            assert node.level == 0, "Relative imports forbidden in pure-stdlib standalone engine"
            assert node.module is not None
            root = node.module.split(".")[0]
            imported_roots.add(root)
            assert root not in forbidden_modules, f"Forbidden import-from: {node.module}"
            assert root in sys.stdlib_module_names, f"Non-stdlib import-from: {node.module}"
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                assert node.func.id not in {"open", "eval", "exec", "__import__", "compile"}, (
                    f"Forbidden builtin call: {node.func.id}"
                )

    assert imported_roots <= {"__future__", "dataclasses", "decimal", "hashlib", "json", "math", "re", "typing"}
    assert fch.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert fch.LIVE_ORDER_CAPABLE is False
    assert fch.FEE_SCHEDULE_VERIFIED is False
    assert fch.PAPER_SHADOW_ONLY is True


# ---------------------------------------------------------------------------
# 5. Wave 16 Adversarial Audit Regression Probes (Bugs #10 & #21)
# ---------------------------------------------------------------------------


def test_audit_bug10_logical_order_dedupe_across_failover_and_uncertain_reconciliation() -> None:
    """Audit Bug #10: Failover to standby at higher epoch MUST NOT re-accept the same logical order."""
    t0 = 1_700_000_000_000
    ttl = 30_000

    # Verify cloid & logical_order_id are completely decoupled from runner_id & fencing_token.
    req_primary = FencedOrderRequest(
        "pc-primary",
        1,
        "BTC",
        "BUY",
        Decimal("15000.00"),
        "OPEN",
        cycle_tag="cycle-btc-failover",
        book_id="stack_core",
        leg_id="btc-long",
    )
    req_standby = FencedOrderRequest(
        "tokyo-vps-standby",
        2,
        "BTC",
        "BUY",
        Decimal("15000.00"),
        "OPEN",
        cycle_tag="cycle-btc-failover",
        book_id="stack_core",
        leg_id="btc-long",
    )
    assert req_primary.logical_order_id == req_standby.logical_order_id
    assert req_primary.cloid == req_standby.cloid
    assert derive_cloid("pc-primary", 1, "BTC", "BUY", Decimal("15000.00"), "OPEN", "cycle-btc-failover") == (
        derive_cloid("tokyo-vps-standby", 99, "btc-perp", "BUY", Decimal("15000.00"), "OPEN", "cycle-btc-failover")
    )
    assert derive_logical_order_id(
        book_id="stack_core",
        cycle_tag="cycle-btc-failover",
        symbol="BTC",
        side="BUY",
        notional_usd=Decimal("15000.00"),
        intent="OPEN",
        leg_id="btc-long",
    ) == req_primary.logical_order_id

    # Probe 10a: Same boundary failover — Primary accepts BTC buy; Standby retries exact same logical buy -> REJECTED!
    b = FencedExecutionBoundary()
    b.grant_lease(leader_id="pc-primary", fencing_token=1, issued_at_ms=t0, lease_expiry_ms=t0 + ttl)
    r_prim = b.submit_order(req_primary, now_ms=t0 + 2_000)
    assert r_prim.accepted is True
    assert r_prim.status == "ACCEPTED_PAPER_SHADOW"

    # Failover to standby at higher fencing epoch (token=2).
    b.grant_lease(
        leader_id="tokyo-vps-standby",
        fencing_token=2,
        issued_at_ms=t0 + ttl,
        lease_expiry_ms=t0 + 2 * ttl,
    )
    r_standby_dup = b.submit_order(req_standby, now_ms=t0 + ttl + 1_000)
    assert r_standby_dup.accepted is False
    assert r_standby_dup.status == "REJECTED"
    assert r_standby_dup.reason == "DUPLICATE_LOGICAL_ORDER_ACROSS_FAILOVER"

    # Even if Standby fabricates a brand-new cloid and uses alias "btc-perp", logical_order_id STILL blocks it!
    req_standby_new_cloid = FencedOrderRequest(
        "tokyo-vps-standby",
        2,
        "btc-perp",
        "BUY",
        Decimal("15000.00"),
        "OPEN",
        cloid="0x" + "e" * 32,
        cycle_tag="cycle-btc-failover",
        book_id="stack_core",
        leg_id="btc-long",
    )
    r_standby_alias = b.submit_order(req_standby_new_cloid, now_ms=t0 + ttl + 1_500)
    assert r_standby_alias.accepted is False
    assert r_standby_alias.reason == "DUPLICATE_LOGICAL_ORDER_ACROSS_FAILOVER"

    # Probe 10b: Separate Standby boundary initialized from replicated SharedIntentJournal snapshot -> REJECTED!
    replicated_snapshot = b.export_intent_journal()
    standby_boundary = FencedExecutionBoundary(intent_journal=replicated_snapshot)
    standby_boundary.grant_lease(
        leader_id="tokyo-vps-standby",
        fencing_token=2,
        issued_at_ms=t0 + ttl,
        lease_expiry_ms=t0 + 2 * ttl,
    )
    r_rep_dup = standby_boundary.submit_order(req_standby, now_ms=t0 + ttl + 2_000)
    assert r_rep_dup.accepted is False
    assert r_rep_dup.reason == "DUPLICATE_LOGICAL_ORDER_ACROSS_FAILOVER"

    # Probe 10c: Uncertain intent persisted in shared journal blocks Standby retry until explicit reconciliation!
    shared_journal = SharedIntentJournal()
    b_prim = FencedExecutionBoundary(intent_journal=shared_journal)
    b_prim.grant_lease(leader_id="pc-primary", fencing_token=1, issued_at_ms=t0, lease_expiry_ms=t0 + ttl)

    uncertain_eth_prim = FencedOrderRequest(
        "pc-primary",
        1,
        "ETH",
        "SELL",
        Decimal("9000.00"),
        "OPEN",
        cycle_tag="cycle-eth-uncertain",
        book_id="stack_core",
    )
    r_unc = b_prim.submit_order(uncertain_eth_prim, now_ms=t0 + 5_000, uncertain=True)
    assert r_unc.accepted is True
    assert r_unc.status == "UNCERTAIN_INTENT_RECORDED"
    assert shared_journal.get(uncertain_eth_prim.logical_order_id).status == "UNCERTAIN"  # type: ignore[union-attr]

    # Failover to Standby instance sharing the replicated journal.
    b_stby = FencedExecutionBoundary(intent_journal=shared_journal)
    b_stby.grant_lease(
        leader_id="tokyo-vps-standby",
        fencing_token=2,
        issued_at_ms=t0 + ttl,
        lease_expiry_ms=t0 + 2 * ttl,
    )
    uncertain_eth_stby = FencedOrderRequest(
        "tokyo-vps-standby",
        2,
        "ETH",
        "SELL",
        Decimal("9000.00"),
        "OPEN",
        cycle_tag="cycle-eth-uncertain",
        book_id="stack_core",
    )

    # Retry BEFORE reconciliation -> deterministically blocked!
    r_blocked_unc = b_stby.submit_order(uncertain_eth_stby, now_ms=t0 + ttl + 1_000)
    assert r_blocked_unc.accepted is False
    assert r_blocked_unc.reason == "UNCERTAIN_LOGICAL_INTENT_RECONCILIATION_REQUIRED"

    # Stale primary cannot reconcile uncertain intent on standby's boundary!
    r_stale_rec = b_stby.reconcile_uncertain_intent(
        logical_order_id=uncertain_eth_prim.logical_order_id,  # type: ignore[arg-type]
        runner_id="pc-primary",
        fencing_token=1,
        now_ms=t0 + ttl + 1_200,
        outcome="CONFIRMED_ABSENT",
        reconciliation_ref="rest-seq-10",
    )
    assert r_stale_rec.accepted is False
    assert r_stale_rec.reason == "FENCING_TOKEN_STALE"

    # Active fenced standby reconciles as CONFIRMED_ABSENT -> unlocks single retry!
    r_rec_absent = b_stby.reconcile_uncertain_intent(
        logical_order_id=uncertain_eth_prim.logical_order_id,  # type: ignore[arg-type]
        runner_id="tokyo-vps-standby",
        fencing_token=2,
        now_ms=t0 + ttl + 1_500,
        outcome="CONFIRMED_ABSENT",
        reconciliation_ref="rest-seq-11",
    )
    assert r_rec_absent.accepted is True
    assert r_rec_absent.status == "INTENT_RECONCILED_ABSENT"

    r_retry_ok = b_stby.submit_order(uncertain_eth_stby, now_ms=t0 + ttl + 2_000)
    assert r_retry_ok.accepted is True
    assert r_retry_ok.status == "ACCEPTED_PAPER_SHADOW"

    # Subsequent duplicate retry after acceptance is permanently blocked!
    r_retry_dup = b_stby.submit_order(uncertain_eth_stby, now_ms=t0 + ttl + 2_500)
    assert r_retry_dup.accepted is False
    assert r_retry_dup.reason == "DUPLICATE_CLOID_REJECTED"

    # Probe 10d: Uncertain intent reconciled as CONFIRMED_OPEN_OR_FILLED seals logical ID permanently!
    uncertain_sol_stby = FencedOrderRequest(
        "tokyo-vps-standby",
        2,
        "SOL",
        "BUY",
        Decimal("6000.00"),
        "OPEN",
        cycle_tag="cycle-sol-uncertain",
        book_id="stack_core",
    )
    b_stby.record_uncertain_intent(uncertain_sol_stby, now_ms=t0 + ttl + 3_000)
    r_rec_live = b_stby.reconcile_uncertain_intent(
        logical_order_id=uncertain_sol_stby.logical_order_id,  # type: ignore[arg-type]
        runner_id="tokyo-vps-standby",
        fencing_token=2,
        now_ms=t0 + ttl + 3_500,
        outcome="CONFIRMED_OPEN_OR_FILLED",
        reconciliation_ref="rest-seq-12",
    )
    assert r_rec_live.accepted is True
    assert r_rec_live.status == "INTENT_RECONCILED_LIVE_OR_FILLED"
    r_sol_sealed = b_stby.submit_order(uncertain_sol_stby, now_ms=t0 + ttl + 4_000)
    assert r_sol_sealed.accepted is False
    assert r_sol_sealed.reason == "DUPLICATE_CLOID_REJECTED"

    # Constitutional live=True guard on new methods + full audit chain verification.
    with pytest.raises(PermissionError):
        b_stby.record_uncertain_intent(uncertain_sol_stby, now_ms=t0 + ttl + 4_100, live=True)
    with pytest.raises(PermissionError):
        b_stby.reconcile_uncertain_intent(
            logical_order_id=uncertain_sol_stby.logical_order_id,  # type: ignore[arg-type]
            runner_id="tokyo-vps-standby",
            fencing_token=2,
            now_ms=t0 + ttl + 4_100,
            outcome="CONFIRMED_ABSENT",
            reconciliation_ref="ref",
            live=True,
        )
    assert b.verify_audit_chain() == (True, "AUDIT_CHAIN_VERIFIED")
    assert b_stby.verify_audit_chain() == (True, "AUDIT_CHAIN_VERIFIED")
    # Verify partition drill also proves cross-failover logical dedupe.
    drill = partition_drill_replay()
    assert drill.failover_duplicate_logical_order_rejected == 1
    assert drill.rejection_reason_counts["DUPLICATE_LOGICAL_ORDER_ACROSS_FAILOVER"] == 1


def test_audit_bug21_market_spec_symbol_mismatch_and_canonicalization_collisions_rejected() -> None:
    """Audit Bug #21: Reject MarketLiquiditySpec symbol mismatch & post-normalization collisions."""
    eth_spec = MarketLiquiditySpec(
        symbol="ETH",
        depth_usd=Decimal("8500000"),
        adv_usd=Decimal("1500000000"),
        half_spread_bp=Decimal("0.50"),
    )
    btc_spec = MarketLiquiditySpec(
        symbol="BTC",
        depth_usd=Decimal("12000000"),
        adv_usd=Decimal("2500000000"),
        half_spread_bp=Decimal("0.40"),
    )

    # Probe 21a: Exact audit probe — ETH MarketLiquiditySpec keyed under "BTC" MUST be rejected!
    with pytest.raises(ValueError, match="MARKET_SPEC_SYMBOL_MISMATCH"):
        evaluate_book_capacity_acceptance(
            "mismatched_btc_book",
            {"BTC": Decimal("0.50")},
            {"BTC": eth_spec},
            aum_ladder=[Decimal("5000"), Decimal("50000")],
        )

    # Probe 21b: Dict spec with conflicting inner "symbol": "ETH" keyed under "BTC" -> REJECTED!
    with pytest.raises(ValueError, match="MARKET_SPEC_SYMBOL_MISMATCH"):
        evaluate_book_capacity_acceptance(
            "mismatched_dict_book",
            {"BTC": Decimal("0.50")},
            {
                "BTC": {
                    "symbol": "ETH",
                    "depth_usd": "8500000",
                    "adv_usd": "1500000000",
                    "half_spread_bp": "0.50",
                }
            },
            aum_ladder=[Decimal("5000")],
        )

    # Probe 21c: Even an unreferenced mismatched entry in market_depth_and_adv fails closed!
    with pytest.raises(ValueError, match="MARKET_SPEC_SYMBOL_MISMATCH"):
        evaluate_book_capacity_acceptance(
            "extra_mismatched_market",
            {"BTC": Decimal("0.50")},
            {"BTC": btc_spec, "SOL": eth_spec},
            aum_ladder=[Decimal("5000")],
        )

    # Probe 21d: Post-normalization collisions in market_depth_and_adv -> REJECTED!
    with pytest.raises(ValueError, match="SYMBOL_CANONICALIZATION_COLLISION"):
        evaluate_book_capacity_acceptance(
            "market_case_collision",
            {"BTC": Decimal("0.50")},
            {"BTC": btc_spec, "btc": btc_spec},
            aum_ladder=[Decimal("5000")],
        )
    with pytest.raises(ValueError, match="SYMBOL_CANONICALIZATION_COLLISION"):
        evaluate_book_capacity_acceptance(
            "market_alias_collision",
            {"BTC": Decimal("0.50")},
            {
                "BTC": btc_spec,
                "BTC-PERP": MarketLiquiditySpec(
                    "BTC-PERP", Decimal("12000000"), Decimal("2500000000"), Decimal("0.40")
                ),
            },
            aum_ladder=[Decimal("5000")],
        )

    # Probe 21e: Post-normalization collisions in target_weights (even with 0 weight) -> REJECTED!
    with pytest.raises(ValueError, match="SYMBOL_CANONICALIZATION_COLLISION"):
        evaluate_book_capacity_acceptance(
            "target_alias_collision",
            {"BTC": Decimal("0.50"), "btc-perp": Decimal("0.10")},
            {"BTC": btc_spec},
            aum_ladder=[Decimal("5000")],
        )
    with pytest.raises(ValueError, match="SYMBOL_CANONICALIZATION_COLLISION"):
        evaluate_book_capacity_acceptance(
            "target_zero_collision",
            {"BTC": Decimal("0.50"), "btc": Decimal("0")},
            {"BTC": btc_spec},
            aum_ladder=[Decimal("5000")],
        )

    # Probe 21f: Venue-supported canonicalization agrees cleanly when symbols represent same market!
    assert canonicalize_symbol("btc-perp", venue="hyperliquid") == "BTC"
    assert canonicalize_symbol("BTC/USDC:USDC", venue="hyperliquid") == "BTC"
    assert canonicalize_symbol("BTCUSDT", venue="binance") == "BTC"
    assert canonicalize_symbol("BTC-USDT-SWAP", venue="okx") == "BTC"
    assert canonicalize_symbol("BTC-PERPETUAL", venue="deribit") == "BTC"
    assert canonicalize_symbol("@107", venue="hyperliquid") == "@107"
    assert canonicalize_symbol("XYZ:nvda-perp", venue="hyperliquid") == "xyz:NVDA"

    rep_canon = evaluate_book_capacity_acceptance(
        "canonicalized_btc_book",
        {"btc-perp": Decimal("0.50")},
        {
            "BTC/USDC:USDC": MarketLiquiditySpec(
                "BTC-PERP",
                Decimal("12000000"),
                Decimal("2500000000"),
                Decimal("0.40"),
            )
        },
        aum_ladder=[Decimal("5000"), Decimal("50000")],
    )
    assert rep_canon.max_accepted_aum_usd == Decimal("50000.00")
    assert rep_canon.tiers[0].legs[0].symbol == "BTC"

    # Binance collision & mismatch check:
    bn_btc = MarketLiquiditySpec("BTCUSDT", Decimal("20000000"), Decimal("5000000000"), Decimal("0.30"), venue="binance")
    bn_eth = MarketLiquiditySpec("ETHUSDT", Decimal("15000000"), Decimal("3000000000"), Decimal("0.40"), venue="binance")
    with pytest.raises(ValueError, match="MARKET_SPEC_SYMBOL_MISMATCH"):
        evaluate_book_capacity_acceptance(
            "binance_mismatch",
            {"BTCUSDT": Decimal("0.50")},
            {"BTCUSDT": bn_eth},
            aum_ladder=[Decimal("5000")],
            venue="binance",
        )
    with pytest.raises(ValueError, match="SYMBOL_CANONICALIZATION_COLLISION"):
        evaluate_book_capacity_acceptance(
            "binance_collision",
            {"BTCUSDT": Decimal("0.50")},
            {"BTC": bn_btc, "BTCUSDT": bn_btc},
            aum_ladder=[Decimal("5000")],
            venue="binance",
        )

    # Probe 21g: Unsupported venue fails closed.
    with pytest.raises(ValueError, match="UNSUPPORTED_VENUE"):
        canonicalize_symbol("BTC", venue="unknown_venue")


# ---------------------------------------------------------------------------
# 6. Wave 16 Audit B2 Regression Probes (#10 & #21)
# ---------------------------------------------------------------------------


def test_audit_b2_bug10_failover_mismatched_caller_logical_order_id_rejected() -> None:
    """Audit B2 #10: Primary BTC buy -> failover standby btc-perp with fresh caller logical_order_id MUST reject."""
    t0 = 1_700_000_000_000
    ttl = 30_000

    b = FencedExecutionBoundary()
    b.grant_lease(leader_id="pc-primary", fencing_token=1, issued_at_ms=t0, lease_expiry_ms=t0 + ttl)

    req_primary = FencedOrderRequest(
        "pc-primary",
        1,
        "BTC",
        "BUY",
        Decimal("15000.00"),
        "OPEN",
        cycle_tag="cycle-b2-10",
        book_id="stack_core",
        leg_id="leg-btc-1",
    )
    r_prim = b.submit_order(req_primary, now_ms=t0 + 1_000)
    assert r_prim.accepted is True
    assert r_prim.status == "ACCEPTED_PAPER_SHADOW"

    # Failover to standby at monotonic fencing_token=2
    b.grant_lease(
        leader_id="tokyo-vps-standby",
        fencing_token=2,
        issued_at_ms=t0 + ttl,
        lease_expiry_ms=t0 + 2 * ttl,
    )

    # Repro: Same (book, cycle, leg, side, notional) with alias "btc-perp" AND fresh caller logical_order_id!
    req_standby_forged_lid = FencedOrderRequest(
        "tokyo-vps-standby",
        2,
        "btc-perp",
        "BUY",
        Decimal("15000.00"),
        "OPEN",
        cycle_tag="cycle-b2-10",
        book_id="stack_core",
        leg_id="leg-btc-1",
        logical_order_id="0x" + "a" * 32,
        cloid="0x" + "b" * 32,
    )
    assert req_standby_forged_lid.symbol == "BTC"
    assert req_standby_forged_lid.canonical_logical_order_id == req_primary.logical_order_id
    r_forged = b.submit_order(req_standby_forged_lid, now_ms=t0 + ttl + 1_000)
    assert r_forged.accepted is False
    assert r_forged.status == "REJECTED"
    assert r_forged.reason == "LOGICAL_ORDER_ID_MISMATCH"

    # Same alias "btc-perp" with matching canonical logical_order_id -> rejected as failover duplicate!
    req_standby_exact_lid = FencedOrderRequest(
        "tokyo-vps-standby",
        2,
        "btc-perp",
        "BUY",
        Decimal("15000.00"),
        "OPEN",
        cycle_tag="cycle-b2-10",
        book_id="stack_core",
        leg_id="leg-btc-1",
        logical_order_id=req_primary.logical_order_id,
        cloid="0x" + "c" * 32,
    )
    r_dup = b.submit_order(req_standby_exact_lid, now_ms=t0 + ttl + 1_500)
    assert r_dup.accepted is False
    assert r_dup.status == "REJECTED"
    assert r_dup.reason == "DUPLICATE_LOGICAL_ORDER_ACROSS_FAILOVER"

    # Even a brand-new order with mismatched caller logical_order_id fails closed on both submit & uncertain!
    req_brand_new_bad = FencedOrderRequest(
        "tokyo-vps-standby",
        2,
        "ETH-PERP",
        "SELL",
        Decimal("8000.00"),
        "OPEN",
        cycle_tag="cycle-b2-10-eth",
        book_id="stack_core",
        logical_order_id="0x" + "d" * 32,
    )
    r_new_bad = b.submit_order(req_brand_new_bad, now_ms=t0 + ttl + 2_000)
    assert r_new_bad.accepted is False
    assert r_new_bad.reason == "LOGICAL_ORDER_ID_MISMATCH"
    r_unc_bad = b.record_uncertain_intent(req_brand_new_bad, now_ms=t0 + ttl + 2_100)
    assert r_unc_bad.accepted is False
    assert r_unc_bad.reason == "LOGICAL_ORDER_ID_MISMATCH"

    # Shared intent journal still holds ONLY the primary's single accepted order!
    assert len(b.intent_journal) == 1
    assert b.verify_audit_chain() == (True, "AUDIT_CHAIN_VERIFIED")


def test_audit_b2_bug21_idempotent_canonicalization_rejects_repeated_suffixes() -> None:
    """Audit B2 #21: Repeated/malformed suffixes (BTC-PERP-PERP, ETH-USD-USD) MUST fail closed with ValueError."""
    for bad_sym, venue in (
        ("BTC-PERP-PERP", "hyperliquid"),
        ("ETH-USD-USD", "hyperliquid"),
        ("BTC-USDT-SWAP-PERP", "okx"),
        ("xyz:NVDA-PERP-PERP", "hyperliquid"),
        ("BTCUSDTUSDT", "binance"),
        ("BTC-PERP/USDC:USDC", "hyperliquid"),
        ("BTC--PERP", "hyperliquid"),
        ("-PERP", "hyperliquid"),
    ):
        with pytest.raises(ValueError, match="INVALID_SYMBOL"):
            canonicalize_symbol(bad_sym, venue=venue)

    # Exact Audit B2 #21 repro: keys "BTC" (spec symbol="BTC-PERP-PERP") & "BTC-PERP" (spec symbol="BTC")
    with pytest.raises(ValueError, match="INVALID_SYMBOL"):
        evaluate_book_capacity_acceptance(
            "repeated_suffix_dict_collision",
            {"BTC": Decimal("0.50")},
            {
                "BTC": {
                    "symbol": "BTC-PERP-PERP",
                    "depth_usd": "12000000",
                    "adv_usd": "2500000000",
                    "half_spread_bp": "0.40",
                },
                "BTC-PERP": {
                    "symbol": "BTC",
                    "depth_usd": "12000000",
                    "adv_usd": "2500000000",
                    "half_spread_bp": "0.40",
                },
            },
            aum_ladder=[Decimal("5000")],
        )

    with pytest.raises(ValueError, match="INVALID_SYMBOL"):
        MarketLiquiditySpec(
            symbol="BTC-PERP-PERP",
            depth_usd=Decimal("12000000"),
            adv_usd=Decimal("2500000000"),
            half_spread_bp=Decimal("0.40"),
        )

    # Defense-in-depth: even a tampered MarketLiquiditySpec whose internal symbol is non-canonical fails closed!
    tampered_spec = MarketLiquiditySpec(
        symbol="BTC",
        depth_usd=Decimal("12000000"),
        adv_usd=Decimal("2500000000"),
        half_spread_bp=Decimal("0.40"),
    )
    object.__setattr__(tampered_spec, "symbol", "BTC-PERP")
    btc_spec = MarketLiquiditySpec(
        symbol="BTC",
        depth_usd=Decimal("12000000"),
        adv_usd=Decimal("2500000000"),
        half_spread_bp=Decimal("0.40"),
    )
    with pytest.raises(ValueError, match="MARKET_SPEC_SYMBOL_MISMATCH"):
        evaluate_book_capacity_acceptance(
            "tampered_spec_collision",
            {"BTC": Decimal("0.50")},
            {"BTC": tampered_spec, "BTC-PERP": btc_spec},
            aum_ladder=[Decimal("5000")],
        )

    # Valid canonicalization remains strictly idempotent: canon(canon(s)) == canon(s)
    for ok_sym, venue in (
        ("BTC", "hyperliquid"),
        ("btc-perp", "hyperliquid"),
        ("BTC/USDC:USDC", "hyperliquid"),
        ("@107", "hyperliquid"),
        ("XYZ:nvda-perp", "hyperliquid"),
        ("BTCUSDT", "binance"),
        ("BTC-USDT-SWAP", "okx"),
    ):
        c1 = canonicalize_symbol(ok_sym, venue=venue)
        c2 = canonicalize_symbol(c1, venue=venue)
        assert c1 == c2


def test_audit_b3_bug10_imported_legacy_uncertain_intent_blocks_canonical_retry() -> None:
    """Audit B3 #10: Imported legacy UNCERTAIN intent with caller-supplied ID/CLOID MUST block canonical retry."""
    t0 = 1_763_000_000_000
    ttl = 10_000
    legacy_entry = LogicalIntentJournalEntry(
        logical_order_id="0x" + "9" * 32,  # Legacy non-canonical caller-supplied ID from d867fda0
        cloid="0x" + "8" * 32,
        book_id="stack_core",
        cycle_tag="cycle-legacy-import-1",
        leg_id="leg-a",
        symbol="BTC-PERP",
        side="BUY",
        notional_usd=Decimal("10000.00"),
        intent="OPEN",
        is_reduction=False,
        leader_id="primary-old",
        fencing_token=1,
        status="UNCERTAIN",
        recorded_at_ms=t0,
        updated_at_ms=t0 + 100,
        reason="LEGACY_GATEWAY_TIMEOUT",
    )
    imported_journal = SharedIntentJournal.from_snapshot([legacy_entry])
    standby = FencedExecutionBoundary(intent_journal=imported_journal, live=False)
    standby.grant_lease(
        leader_id="standby-new",
        fencing_token=2,
        issued_at_ms=t0 + ttl + 100,
        lease_expiry_ms=t0 + 2 * ttl + 100,
    )

    # Standby retries the EXACT same logical intent using canonical defaults -> MUST BE BLOCKED!
    retry_req = FencedOrderRequest(
        "standby-new",
        2,
        "BTC",
        "BUY",
        Decimal("10000.00"),
        "OPEN",
        cycle_tag="cycle-legacy-import-1",
        book_id="stack_core",
        leg_id="leg-a",
    )
    res_retry = standby.submit_order(retry_req, now_ms=t0 + ttl + 500)
    assert res_retry.accepted is False
    assert res_retry.status == "REJECTED"
    assert res_retry.reason == "UNCERTAIN_LOGICAL_INTENT_RECONCILIATION_REQUIRED"

    # Imported entry with uncanonicalizable/ambiguous symbol MUST quarantine fail-closed!
    ambig_entry = LogicalIntentJournalEntry(
        logical_order_id="0x" + "7" * 32,
        cloid="0x" + "6" * 32,
        book_id="stack_core",
        cycle_tag="cycle-ambig",
        leg_id="",
        symbol="BTC-PERP-PERP",
        side="BUY",
        notional_usd=Decimal("5000.00"),
        intent="OPEN",
        is_reduction=False,
        leader_id="primary-old",
        fencing_token=1,
        status="UNCERTAIN",
        recorded_at_ms=t0,
        updated_at_ms=t0 + 100,
        reason="AMBIGUOUS_LEGACY_SYMBOL",
    )
    quarantined_boundary = FencedExecutionBoundary(intent_journal=[ambig_entry], live=False)
    quarantined_boundary.grant_lease(
        leader_id="standby-q",
        fencing_token=2,
        issued_at_ms=t0 + ttl + 100,
        lease_expiry_ms=t0 + 2 * ttl + 100,
    )
    res_q = quarantined_boundary.submit_order(
        FencedOrderRequest("standby-q", 2, "ETH", "BUY", Decimal("2500.00"), "OPEN", cycle_tag="cycle-q"),
        now_ms=t0 + ttl + 200,
    )
    assert res_q.accepted is False
    assert res_q.reason == "QUARANTINED_LEGACY_INTENT_RECONCILIATION_REQUIRED"


def test_audit_b3_bug21_non_usd_slash_pair_rejects_repeated_suffixes() -> None:
    """Audit B3 #21: Non-USD slash pairs MUST validate both components against repeated/stacked suffixes."""
    for bad_pair in ("BTC-PERP-PERP/ETH", "ETH/BTC-PERP-PERP", "BTC-PERP/ETH", "ETH/BTC-USD-USD"):
        with pytest.raises(ValueError, match="INVALID_SYMBOL"):
            canonicalize_symbol(bad_pair, venue="hyperliquid")
    assert canonicalize_symbol("ETH/BTC", venue="hyperliquid") == "ETH/BTC"
    assert canonicalize_symbol(canonicalize_symbol("ETH/BTC", venue="hyperliquid"), venue="hyperliquid") == "ETH/BTC"


def test_audit_b4_bug10_quarantined_legacy_entry_never_blocks_unrelated_authorized_reduction() -> None:
    """Audit B4 #10: An imported ACCEPTED entry for BTC-PERP-PERP MUST NOT block a standby's unrelated ETH FLATTEN."""
    t0 = 1_763_000_000_000
    ttl = 10_000
    ambig_entry = LogicalIntentJournalEntry(
        logical_order_id="0x" + "5" * 32,
        cloid="0x" + "4" * 32,
        book_id="stack_core",
        cycle_tag="cycle-legacy-btc",
        leg_id="",
        symbol="BTC-PERP-PERP",
        side="BUY",
        notional_usd=Decimal("5000.00"),
        intent="OPEN",
        is_reduction=False,
        leader_id="primary-old",
        fencing_token=1,
        status="ACCEPTED",
        recorded_at_ms=t0,
        updated_at_ms=t0 + 100,
        reason="LEGACY_ACCEPTED",
    )
    boundary = FencedExecutionBoundary(intent_journal=[ambig_entry], live=False)
    boundary.grant_lease(
        leader_id="standby-live",
        fencing_token=2,
        issued_at_ms=t0 + ttl + 100,
        lease_expiry_ms=t0 + 2 * ttl + 100,
    )
    # Non-reduction opening remains quarantined fail-closed
    res_open = boundary.submit_order(
        FencedOrderRequest("standby-live", 2, "ETH", "BUY", Decimal("2500.00"), "OPEN", cycle_tag="c-open"),
        now_ms=t0 + ttl + 200,
    )
    assert res_open.accepted is False
    assert res_open.reason == "QUARANTINED_LEGACY_INTENT_RECONCILIATION_REQUIRED"

    # Unrelated authorized ETH FLATTEN (risk reduction) MUST succeed!
    res_flatten = boundary.submit_order(
        FencedOrderRequest("standby-live", 2, "ETH", "SELL", Decimal("3000.00"), "FLATTEN", cycle_tag="c-flat"),
        now_ms=t0 + ttl + 250,
    )
    assert res_flatten.accepted is True
    assert res_flatten.status == "ACCEPTED_PAPER_SHADOW"

    # Audit B5 #10: Lowercase legacy UNCERTAIN BTC-PERP-PERP flatten blocks matching BTC retry
    # while allowing an unrelated ETH flatten with IDENTICAL book/cycle/side/size!
    lc_btc_flatten = LogicalIntentJournalEntry(
        logical_order_id="0x" + "3" * 32,
        cloid="0x" + "2" * 32,
        book_id="stack_core",
        cycle_tag="cycle-b5-shared",
        leg_id="",
        symbol="BTC-PERP-PERP",
        side="sell",
        notional_usd=Decimal("4000.00"),
        intent="flatten",
        is_reduction=True,
        leader_id="primary-old",
        fencing_token=1,
        status="UNCERTAIN",
        recorded_at_ms=t0,
        updated_at_ms=t0 + 100,
        reason="LEGACY_LOWERCASE_FLATTEN",
    )
    b2 = FencedExecutionBoundary(intent_journal=[lc_btc_flatten], live=False)
    b2.grant_lease(
        leader_id="standby-live",
        fencing_token=2,
        issued_at_ms=t0 + ttl + 100,
        lease_expiry_ms=t0 + 2 * ttl + 100,
    )
    # Matching BTC flatten retry MUST be quarantined!
    res_btc_retry = b2.submit_order(
        FencedOrderRequest(
            "standby-live", 2, "BTC", "SELL", Decimal("4000.00"), "FLATTEN",
            cycle_tag="cycle-b5-shared", book_id="stack_core",
        ),
        now_ms=t0 + ttl + 300,
    )
    assert res_btc_retry.accepted is False
    assert res_btc_retry.reason == "QUARANTINED_LEGACY_INTENT_RECONCILIATION_REQUIRED"

    # Unrelated ETH flatten with IDENTICAL book/cycle/side/size MUST succeed!
    res_eth_same_cycle = b2.submit_order(
        FencedOrderRequest(
            "standby-live", 2, "ETH", "SELL", Decimal("4000.00"), "FLATTEN",
            cycle_tag="cycle-b5-shared", book_id="stack_core",
        ),
        now_ms=t0 + ttl + 350,
    )
    assert res_eth_same_cycle.accepted is True
    assert res_eth_same_cycle.status == "ACCEPTED_PAPER_SHADOW"

    # Audit B6 #10: Venue-specific quote rules (Hyperliquid keeps USDC in BTCUSDC) + unbounded suffix stripping!
    hl_btcusdc_entry = LogicalIntentJournalEntry(
        logical_order_id="0x" + "1" * 32,
        cloid="0x" + "a" * 32,
        book_id="stack_core",
        cycle_tag="cycle-b6-quote",
        leg_id="",
        symbol="BTCUSDC-PERP-PERP",
        side="sell",
        notional_usd=Decimal("4000.00"),
        intent="flatten",
        is_reduction=True,
        leader_id="primary-old",
        fencing_token=1,
        status="UNCERTAIN",
        recorded_at_ms=t0,
        updated_at_ms=t0 + 100,
        reason="LEGACY_HL_BTCUSDC",
    )
    b3 = FencedExecutionBoundary(intent_journal=[hl_btcusdc_entry], live=False)
    b3.grant_lease(leader_id="standby-live", fencing_token=2, issued_at_ms=t0 + ttl + 100, lease_expiry_ms=t0 + 2 * ttl + 100)
    # Matching Hyperliquid BTCUSDC retry MUST be quarantined
    r_btcusdc = b3.submit_order(
        FencedOrderRequest("standby-live", 2, "BTCUSDC", "SELL", Decimal("4000.00"), "FLATTEN", cycle_tag="cycle-b6-quote", book_id="stack_core"),
        now_ms=t0 + ttl + 300,
    )
    assert r_btcusdc.accepted is False
    assert r_btcusdc.reason == "QUARANTINED_LEGACY_INTENT_RECONCILIATION_REQUIRED"
    # Unrelated Hyperliquid BTC flatten MUST succeed!
    r_btc_unrel = b3.submit_order(
        FencedOrderRequest("standby-live", 2, "BTC", "SELL", Decimal("4000.00"), "FLATTEN", cycle_tag="cycle-b6-quote", book_id="stack_core"),
        now_ms=t0 + ttl + 350,
    )
    assert r_btc_unrel.accepted is True

    # Six stacked `-PERP` suffixes MUST stabilize to BTC and quarantine the BTC retry!
    six_perp = LogicalIntentJournalEntry(
        logical_order_id="0x" + "b" * 32,
        cloid="0x" + "c" * 32,
        book_id="stack_core",
        cycle_tag="cycle-b6-six",
        leg_id="",
        symbol="BTC-PERP-PERP-PERP-PERP-PERP-PERP",
        side="sell",
        notional_usd=Decimal("4000.00"),
        intent="flatten",
        is_reduction=True,
        leader_id="primary-old",
        fencing_token=1,
        status="UNCERTAIN",
        recorded_at_ms=t0,
        updated_at_ms=t0 + 100,
        reason="LEGACY_SIX_PERP",
    )
    b4 = FencedExecutionBoundary(intent_journal=[six_perp], live=False)
    b4.grant_lease(leader_id="standby-live", fencing_token=2, issued_at_ms=t0 + ttl + 100, lease_expiry_ms=t0 + 2 * ttl + 100)
    r_six = b4.submit_order(
        FencedOrderRequest("standby-live", 2, "BTC", "SELL", Decimal("4000.00"), "FLATTEN", cycle_tag="cycle-b6-six", book_id="stack_core"),
        now_ms=t0 + ttl + 300,
    )
    assert r_six.accepted is False
    assert r_six.reason == "QUARANTINED_LEGACY_INTENT_RECONCILIATION_REQUIRED"

    # Binance slash-form legacy `BTCUSDC-PERP-PERP/USDT` quarantines matching Binance `BTC` flatten!
    bn_slash = LogicalIntentJournalEntry(
        logical_order_id="0x" + "d" * 32,
        cloid="0x" + "e" * 32,
        book_id="stack_core",
        cycle_tag="cycle-b7-bn",
        leg_id="",
        symbol="BTCUSDC-PERP-PERP/USDT",
        side="sell",
        notional_usd=Decimal("4000.00"),
        intent="flatten",
        is_reduction=True,
        leader_id="primary-old",
        fencing_token=1,
        status="UNCERTAIN",
        recorded_at_ms=t0,
        updated_at_ms=t0 + 100,
        reason="LEGACY_BINANCE_SLASH",
    )
    b5 = FencedExecutionBoundary(intent_journal=[bn_slash], live=False)
    b5.grant_lease(leader_id="standby-live", fencing_token=2, issued_at_ms=t0 + ttl + 100, lease_expiry_ms=t0 + 2 * ttl + 100)
    r_bn = b5.submit_order(
        FencedOrderRequest("standby-live", 2, "BTC", "SELL", Decimal("4000.00"), "FLATTEN", cycle_tag="cycle-b7-bn", book_id="stack_core", venue="binance"),
        now_ms=t0 + ttl + 300,
    )
    assert r_bn.accepted is False
    assert r_bn.reason == "QUARANTINED_LEGACY_INTENT_RECONCILIATION_REQUIRED"

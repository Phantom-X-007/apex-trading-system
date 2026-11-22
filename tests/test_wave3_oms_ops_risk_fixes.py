"""Offline regression suite for Wave 2 residual and Wave 3 OMS/Ops/Risk/Solvency audit fixes.

Reproduces and verifies all 7 probes plus boundary edge cases:
1. W2-01/W2-02 residual (`apex/desk/ccxt_universe.py`): partial-fill evidence + OrderNotFound must stay pending_unknown.
2. W2-17 residual (`apex/risk/stress_engine.py`): partial venue_map with dict max_venue_gross caps unmapped assets.
3. W3-04 (`apex/fund/multi_sleeve_paper_runner.py`): write_durable OSError never corrupts or advances journal.
4. W3-05 (`apex/fund/multi_sleeve_paper_runner.py`): missing market_data_ts_utc fails closed (UNKNOWN_TIMESTAMP).
5. W3-06 (`apex/ops_failover_manager.py`): acquire_or_renew honors configured default_ttl_ms when ttl_ms omitted.
6. W3-07 (`apex/risk/counterparty_credit_monitor.py`): missing stablecoin reserve/peg fields fail closed, never 100/PRIME.
7. W3-08 (`apex/fund/zk_solvency_attestor.py`): duplicate reserve attestations rejected at issuance AND verification.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path

import numpy as np
import pytest

from apex import fsutil
from apex import ops_failover_manager as failover
from apex.desk import ccxt_universe as ccxt
from apex.fund.multi_sleeve_paper_runner import (
    JOURNAL_FILENAME,
    STATE_FILENAME,
    MultiSleevePaperRunner,
    PaperStackConfig,
)
from apex.fund.zk_solvency_attestor import (
    AccountLiability,
    AssetReserveAttestation,
    VERDICT_SOLVENT,
    VERDICT_TAMPERED,
    build_merkle_sum_tree,
    compute_certificate_digest,
    compute_reserves_root_hash,
    issue_solvency_certificate,
    verify_solvency_certificate,
)
from apex.risk import counterparty_credit_monitor as ccm
from apex.risk.stress_engine import allocate_fractional_kelly


def _iso_hour(step: int) -> str:
    base = datetime(2026, 11, 22, 0, 0, 0, tzinfo=timezone.utc)
    return (base + timedelta(hours=step)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _assert_json_safe(payload: object) -> None:
    encoded = json.dumps(payload, allow_nan=False)
    assert "NaN" not in encoded and "Infinity" not in encoded


# ===========================================================================
# 1. W2-01 & W2-02 residual: apex/desk/ccxt_universe.py
# ===========================================================================


def test_w2_01_02_partial_fill_with_order_not_found_stays_pending_and_blocks_openings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class OrderNotFound(Exception):
        pass

    exchange = ccxt.FakeCcxtExchange(
        positions={"ETH": {"contracts": 1.0}},
        has_overrides={"fetchOrder": False, "fetchOpenOrders": False, "fetchClosedOrders": False},
    )
    jpath = tmp_path / "orders.jsonl"
    venue = ccxt.UniversalCcxtAdapter(exchange, ccxt.UniversalSentJournal(jpath))
    exchange.set_market_depth("BTC", 0.01)
    exchange.inject_timeout_after_accept()

    ok, status, _ = venue.submit_order("partial-miss", "BTC", "buy", 1.0, 70_000.0)
    assert ok is False and status.startswith("submit_uncertain_")

    # First reconcile discovers 0.1 partial fill and venue_order_id via trade history.
    outcome1, = venue.reconcile_unknown()
    assert outcome1.status == "partially_filled_unknown"
    assert outcome1.filled_qty == pytest.approx(0.1)
    assert outcome1.venue_order_id is not None

    # Conflicting OrderNotFound miss on fetch_order with empty listings/trades MUST NOT
    # terminalize as not_found or clear pending_unknown() while 0.9 may remain open.
    exchange.has["fetchOrder"] = True
    exchange.has["fetchOpenOrders"] = True
    exchange.has["fetchClosedOrders"] = True

    def raise_not_found(order_id, symbol=None, params=None):
        raise OrderNotFound(f"missing {order_id}")

    restarted = ccxt.UniversalCcxtAdapter(exchange, ccxt.UniversalSentJournal(jpath))
    with monkeypatch.context() as mp:
        mp.setattr(exchange, "fetch_order", raise_not_found)
        mp.setattr(exchange, "fetch_open_orders", lambda symbol=None: [])
        mp.setattr(exchange, "fetch_closed_orders", lambda symbol=None: [])
        mp.setattr(exchange, "fetch_my_trades", lambda symbol=None: [])

        outcome2, = restarted.reconcile_unknown()
        assert outcome2.status == "partially_filled_unknown"
        assert outcome2.filled_qty == pytest.approx(0.1)
        assert outcome2.detail == "conflicting_order_not_found_with_partial_fill"

        pending = restarted.journal.pending_unknown(restarted.venue_name)
        assert len(pending) == 1
        assert pending[0]["status"] == "partially_filled_unknown"
        assert pending[0]["filled_qty"] == pytest.approx(0.1)

        # Opening gate MUST stay blocked across restarts, while reduce_only exits remain allowed.
        restarted_again = ccxt.UniversalCcxtAdapter(exchange, ccxt.UniversalSentJournal(jpath))
        assert restarted_again.submit_order("new-open", "ETH", "buy", 0.5, 4_000.0)[:2] == (
            False,
            "unknown_outcome_lookup_required",
        )
        assert not ccxt.evaluate_live_readiness(restarted_again).checks["sent_journal_clean"]["ok"]
        assert restarted_again.submit_order("exit-eth", "ETH", "sell", 0.5, 3_000.0, reduce_only=True)[:2] == (
            True,
            "filled",
        )

    # Once authoritative cancel/final order state arrives, pending_unknown clears cleanly.
    exchange.cancel_order(outcome1.venue_order_id)
    final_adapter = ccxt.UniversalCcxtAdapter(exchange, ccxt.UniversalSentJournal(jpath))
    resolved, = final_adapter.reconcile_unknown()
    assert resolved.status == "cancelled"
    assert resolved.filled_qty == pytest.approx(0.1)
    assert final_adapter.journal.pending_unknown(final_adapter.venue_name) == []


def test_w2_01_02_first_lookup_order_not_found_conflicts_with_partial_trade_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class OrderNotFound(Exception):
        pass

    exchange = ccxt.FakeCcxtExchange(has_overrides={"fetchOpenOrders": False, "fetchClosedOrders": False})
    jpath = tmp_path / "conflict.jsonl"
    venue = ccxt.UniversalCcxtAdapter(exchange, ccxt.UniversalSentJournal(jpath))
    exchange.set_market_depth("BTC", 0.01)
    exchange.inject_timeout_after_accept()
    venue.submit_order("first-conflict", "BTC", "buy", 1.0, 70_000.0)
    trade, = exchange.fetch_my_trades()

    # Record known venue_order_id without prior_fill yet; fetch_order raises OrderNotFound
    # on the same lookup that fetch_my_trades proves 0.1 already executed.
    cid = venue.client_id("first-conflict", "BTC")
    venue.journal.record_outcome(venue.venue_name, cid, "unknown", venue_order_id=trade["order"])
    monkeypatch.setattr(exchange, "fetch_order", lambda *a, **kw: (_ for _ in ()).throw(OrderNotFound("404")))

    restarted = ccxt.UniversalCcxtAdapter(exchange, ccxt.UniversalSentJournal(jpath))
    outcome, = restarted.reconcile_unknown()
    assert outcome.status == "partially_filled_unknown"
    assert outcome.filled_qty == pytest.approx(0.1)
    assert len(restarted.journal.pending_unknown(restarted.venue_name)) == 1


# ===========================================================================
# 2. W2-17 residual: apex/risk/stress_engine.py
# ===========================================================================


def test_w2_17_partial_venue_map_with_mapping_max_venue_gross_caps_unmapped_assets() -> None:
    mu = {"A": 0.05, "B": 0.05}
    cov = np.diag([0.0004, 0.0004])

    res = allocate_fractional_kelly(
        mu,
        cov,
        kelly_fraction=0.25,
        gross_cap=0.50,
        net_cap=0.50,
        max_abs_weight=0.50,
        venue_map={"A": "venue-a"},  # B omitted
        max_venue_gross={"venue-a": 0.02},
    )
    _assert_json_safe(res)
    assert res["caps_respected"] is True
    assert abs(res["weights"]["A"]) <= 0.02 + 1e-9
    assert abs(res["weights"]["B"]) <= 0.02 + 1e-9
    assert res["venue_cap_default_bucket_used"] is True
    assert any("B" in note and "0.02" in note for note in res["notes"])

    # Multiple unmapped assets share the conservative tightest cap jointly (no per-asset bypass).
    res_multi = allocate_fractional_kelly(
        {"A": 0.05, "B": 0.05, "C": 0.05},
        np.diag([0.0004, 0.0004, 0.0004]),
        kelly_fraction=0.25,
        gross_cap=0.50,
        net_cap=0.50,
        max_abs_weight=0.50,
        venue_map={"A": "venue-a", "C": "   "},  # B missing, C blank
        max_venue_gross={"venue-a": 0.02, "venue-z": 0.08},
    )
    _assert_json_safe(res_multi)
    assert res_multi["caps_respected"] is True
    assert abs(res_multi["weights"]["B"]) + abs(res_multi["weights"]["C"]) <= 0.02 + 1e-9
    assert res_multi["venue_cap_default_bucket_used"] is True


def test_w2_17_unlisted_venue_explicit_default_and_empty_mapping_edge_cases() -> None:
    mu = {"A": 0.05, "B": 0.05}
    cov = np.diag([0.0004, 0.0004])

    # Mapped venue absent from max_venue_gross also receives conservative tightest cap.
    res_unlisted = allocate_fractional_kelly(
        mu,
        cov,
        gross_cap=0.50,
        net_cap=0.50,
        max_abs_weight=0.50,
        venue_map={"A": "venue-a", "B": "venue-unknown"},
        max_venue_gross={"venue-a": 0.02, "venue-c": 0.06},
    )
    assert res_unlisted["caps_respected"] is True
    assert abs(res_unlisted["weights"]["B"]) <= 0.02 + 1e-9
    assert any("venue-unknown" in note for note in res_unlisted["notes"])

    # Explicit 'default' key in max_venue_gross is respected for omitted assets.
    res_explicit = allocate_fractional_kelly(
        mu,
        cov,
        gross_cap=0.50,
        net_cap=0.50,
        max_abs_weight=0.50,
        venue_map={"A": "venue-a"},
        max_venue_gross={"venue-a": 0.02, "default": 0.04},
    )
    assert res_explicit["caps_respected"] is True
    assert abs(res_explicit["weights"]["A"]) <= 0.02 + 1e-9
    assert abs(res_explicit["weights"]["B"]) <= 0.04 + 1e-9
    assert abs(res_explicit["weights"]["B"]) > 0.025  # explicit 0.04 cap honored

    # Tightest venue cap == 0.0 forces unmapped asset to exact 0.0.
    res_zero = allocate_fractional_kelly(
        mu,
        cov,
        gross_cap=0.50,
        net_cap=0.50,
        max_abs_weight=0.50,
        venue_map={"A": "venue-a"},
        max_venue_gross={"venue-a": 0.0, "venue-c": 0.05},
    )
    assert res_zero["caps_respected"] is True
    assert res_zero["weights"]["B"] == pytest.approx(0.0, abs=1e-12)

    # Empty max_venue_gross dict fails closed with ValueError.
    with pytest.raises(ValueError, match="non-empty"):
        allocate_fractional_kelly(
            mu,
            cov,
            venue_map={"A": "venue-a", "B": "venue-a"},
            max_venue_gross={},
        )


# ===========================================================================
# 3. W3-04: apex/fund/multi_sleeve_paper_runner.py (Atomic checkpoint + journal)
# ===========================================================================


def test_w3_04_write_durable_oserror_never_corrupts_journal_or_forks_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "w3_04_disk_fault"
    cfg = PaperStackConfig(initial_equity_usd=100_000.0, max_coin=0.05)
    runner = MultiSleevePaperRunner(state_dir, config=cfg)

    r1 = runner.run_tick(
        ts_utc=_iso_hour(0),
        mids={"BTC": 90_000.0, "ETH": 3_000.0},
        sleeve_signals={"core_carry": {"BTC": 0.15, "ETH": -0.10}},
        market_data_ts_utc=_iso_hour(0),
    )
    assert r1.seq == 1
    assert runner.verify_journal_chain()["valid"] is True

    # Inject OSError in fsutil.write_durable during tick 2.
    def fail_write(*args, **kwargs):
        raise OSError("simulated disk full during checkpoint write")

    with monkeypatch.context() as mp:
        mp.setattr(fsutil, "write_durable", fail_write)
        with pytest.raises(OSError, match="simulated disk full"):
            runner.run_tick(
                ts_utc=_iso_hour(1),
                mids={"BTC": 90_500.0, "ETH": 2_980.0},
                sleeve_signals={"core_carry": {"BTC": 0.15, "ETH": -0.10}},
                market_data_ts_utc=_iso_hour(1),
            )

    # Journal MUST NOT have advanced ahead of state, and in-memory state must have rolled back.
    journal_lines = (state_dir / JOURNAL_FILENAME).read_text(encoding="utf-8").splitlines()
    assert len(journal_lines) == 1
    assert runner.tick_count == 1
    assert runner.verify_journal_chain()["valid"] is True
    assert runner.verify_journal_chain()["entries"] == 1
    assert runner.verify_journal_chain()["state_head_matches"] is True

    # Restart from disk and retry tick 2 + tick 3 -> monotonic seq & valid hash chain!
    restarted = MultiSleevePaperRunner(state_dir, config=cfg)
    assert restarted.tick_count == 1
    r2 = restarted.run_tick(
        ts_utc=_iso_hour(1),
        mids={"BTC": 90_500.0, "ETH": 2_980.0},
        sleeve_signals={"core_carry": {"BTC": 0.15, "ETH": -0.10}},
        market_data_ts_utc=_iso_hour(1),
    )
    r3 = restarted.run_tick(
        ts_utc=_iso_hour(2),
        mids={"BTC": 91_000.0, "ETH": 3_010.0},
        sleeve_signals={"core_carry": {"BTC": 0.15, "ETH": -0.10}},
        market_data_ts_utc=_iso_hour(2),
    )
    assert r2.seq == 2
    assert r2.prev_hash == r1.entry_hash
    assert r3.seq == 3
    assert r3.prev_hash == r2.entry_hash
    chain = restarted.verify_journal_chain()
    assert chain["valid"] is True
    assert chain["entries"] == 3
    assert chain["state_head_matches"] is True


def test_w3_04_journal_append_failure_rolls_back_state_and_desync_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "w3_04_journal_fault"
    cfg = PaperStackConfig(initial_equity_usd=100_000.0, max_coin=0.05)
    runner = MultiSleevePaperRunner(state_dir, config=cfg)

    r1 = runner.run_tick(
        ts_utc=_iso_hour(0),
        mids={"BTC": 90_000.0},
        sleeve_signals={"core_carry": {"BTC": 0.15}},
        market_data_ts_utc=_iso_hour(0),
    )
    assert r1.seq == 1

    # Simulate OSError when opening journal_path for append AFTER write_durable succeeded.
    real_open = open
    jpath = state_dir / JOURNAL_FILENAME

    def fail_journal_open(file, mode="r", *args, **kwargs):
        if Path(file) == jpath and "a" in mode:
            raise OSError("simulated journal append failure")
        return real_open(file, mode, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr("builtins.open", fail_journal_open)
        with pytest.raises(OSError, match="simulated journal append failure"):
            runner.run_tick(
                ts_utc=_iso_hour(1),
                mids={"BTC": 91_000.0},
                sleeve_signals={"core_carry": {"BTC": 0.15}},
                market_data_ts_utc=_iso_hour(1),
            )

    # Checkpoint and in-memory state rolled back to seq=1 cleanly.
    assert runner.tick_count == 1
    assert runner.verify_journal_chain()["valid"] is True
    restarted = MultiSleevePaperRunner(state_dir, config=cfg)
    assert restarted.tick_count == 1
    r2 = restarted.run_tick(
        ts_utc=_iso_hour(1),
        mids={"BTC": 91_000.0},
        sleeve_signals={"core_carry": {"BTC": 0.15}},
        market_data_ts_utc=_iso_hour(1),
    )
    assert r2.seq == 2
    assert restarted.verify_journal_chain()["valid"] is True

    # Pre-existing external state/journal divergence MUST fail closed without appending duplicate seq.
    state_file = state_dir / STATE_FILENAME
    st = json.loads(state_file.read_text(encoding="utf-8"))
    st["tick_count"] = 1
    st["last_journal_hash"] = r1.entry_hash
    state_file.write_text(json.dumps(st), encoding="utf-8")

    diverged = MultiSleevePaperRunner(state_dir, config=cfg)
    lines_before = jpath.read_text(encoding="utf-8").splitlines()
    with pytest.raises(RuntimeError, match="journal/state head mismatch"):
        diverged.run_tick(
            ts_utc=_iso_hour(2),
            mids={"BTC": 92_000.0},
            sleeve_signals={"core_carry": {"BTC": 0.15}},
            market_data_ts_utc=_iso_hour(2),
        )
    assert jpath.read_text(encoding="utf-8").splitlines() == lines_before


# ===========================================================================
# 4. W3-05: apex/fund/multi_sleeve_paper_runner.py (Missing timestamp fail-closed)
# ===========================================================================


def test_w3_05_missing_market_data_timestamp_fails_closed_and_blocks_openings(tmp_path: Path) -> None:
    cfg = PaperStackConfig(initial_equity_usd=100_000.0, max_coin=0.05, max_snapshot_age_s=30.0)
    runner = MultiSleevePaperRunner(tmp_path / "w3_05_missing_ts", config=cfg)

    # Omitting market_data_ts_utc AND age overrides MUST NOT earn freshness_ok=True or feed_age_s=0.0.
    r_missing = runner.run_tick(
        ts_utc=_iso_hour(0),
        mids={"BTC": 90_000.0, "ETH": 3_000.0},
        sleeve_signals={"core_carry": {"BTC": 0.20, "ETH": -0.20}},
    )
    _assert_json_safe(r_missing.to_dict())
    assert r_missing.freshness_ok is False
    assert r_missing.freshness_status == "UNKNOWN_TIMESTAMP"
    assert r_missing.feed_age_s is None
    assert r_missing.halt_active is True
    assert r_missing.fills == ()
    assert r_missing.positions_qty == {}
    assert any(c.get("rule") == "unknown_snapshot_timestamp_fail_closed_halt" for c in r_missing.risk_clips)
    assert r_missing.sentinel["level"] == "AUTO_PAUSE_ENTRIES_RECOMMENDED"
    assert any(inc["invariant"] == "feed_staleness" for inc in r_missing.sentinel["incidents"])

    # Explicit fresh market_data_age_s earns freshness_ok=True and opens position.
    r_fresh = runner.run_tick(
        ts_utc=_iso_hour(1),
        mids={"BTC": 90_000.0, "ETH": 3_000.0},
        sleeve_signals={"core_carry": {"BTC": 0.15}},
        market_data_age_s=2.5,
    )
    assert r_fresh.freshness_ok is True
    assert r_fresh.freshness_status == "FRESH"
    assert r_fresh.feed_age_s == pytest.approx(2.5)
    assert r_fresh.halt_active is False
    assert "BTC" in r_fresh.positions_qty
    q_open = r_fresh.positions_qty["BTC"]

    # Missing timestamp with open position blocks new ETH opening while still allowing BTC risk reduction.
    r_reduce = runner.run_tick(
        ts_utc=_iso_hour(2),
        mids={"BTC": 90_000.0, "ETH": 3_000.0},
        sleeve_signals={"core_carry": {"BTC": 0.05, "ETH": -0.15}},
    )
    assert r_reduce.freshness_ok is False
    assert r_reduce.freshness_status == "UNKNOWN_TIMESTAMP"
    assert r_reduce.feed_age_s is None
    assert r_reduce.halt_active is True
    assert "ETH" not in r_reduce.positions_qty
    assert 0.0 < r_reduce.positions_qty["BTC"] < q_open

    # Non-finite or conflicting age overrides are strictly rejected.
    for bad_age in (float("nan"), float("inf"), float("-inf"), True):
        with pytest.raises(ValueError):
            runner.run_tick(
                ts_utc=_iso_hour(3),
                mids={"BTC": 90_000.0},
                sleeve_signals={"core_carry": {"BTC": 0.05}},
                snapshot_age_s=bad_age,  # type: ignore[arg-type]
            )
        with pytest.raises(ValueError):
            runner.run_tick(
                ts_utc=_iso_hour(3),
                mids={"BTC": 90_000.0},
                sleeve_signals={"core_carry": {"BTC": 0.05}},
                market_data_age_s=bad_age,  # type: ignore[arg-type]
            )
    with pytest.raises(ValueError, match="conflicting"):
        runner.run_tick(
            ts_utc=_iso_hour(3),
            mids={"BTC": 90_000.0},
            sleeve_signals={"core_carry": {"BTC": 0.05}},
            snapshot_age_s=1.0,
            market_data_age_s=5.0,
        )


# ===========================================================================
# 5. W3-06: apex/ops_failover_manager.py (Honor default_ttl_ms)
# ===========================================================================


def test_w3_06_leader_lease_store_honors_configured_default_ttl_ms() -> None:
    store = failover.LeaderLeaseStore(clock_skew_guard_ms=50, default_ttl_ms=800)
    assert store.default_ttl_ms == 800

    ok, lease, reason = store.acquire_or_renew("primary", 100)
    assert ok is True
    assert reason == "LEASE_ACQUIRED"
    assert lease.lease_ttl_ms == 800
    assert lease.expires_at_ms == 900
    assert lease.safe_until_ms == 850

    assert store.validate_fencing_token("primary", lease.fencing_token, now_ms=849) == (True, "LEASE_VALID")
    assert store.validate_fencing_token("primary", lease.fencing_token, now_ms=850) == (
        False,
        "CLOCK_SKEW_GUARD_EXCEEDED",
    )
    assert store.validate_fencing_token("primary", lease.fencing_token, now_ms=900) == (False, "LEASE_EXPIRED")

    # Standby takes over cleanly at expiry using the same configured default_ttl_ms=800.
    ok2, lease2, reason2 = store.acquire_or_renew("standby", 900)
    assert ok2 is True
    assert reason2 == "LEASE_ACQUIRED_AFTER_EXPIRY"
    assert lease2.fencing_token == 2
    assert lease2.lease_ttl_ms == 800
    assert lease2.expires_at_ms == 1_700
    assert lease2.safe_until_ms == 1_650

    # Renewal omitting ttl_ms also uses default_ttl_ms=800; explicit ttl_ms still overrides.
    ok_ren, lease_ren, reason_ren = store.acquire_or_renew("standby", 1_100)
    assert ok_ren is True and reason_ren == "LEASE_RENEWED"
    assert lease_ren.lease_ttl_ms == 800
    assert lease_ren.expires_at_ms == 1_900

    ok_ovr, lease_ovr, _ = store.acquire_or_renew("standby", 1_200, ttl_ms=2_500)
    assert ok_ovr is True
    assert lease_ovr.lease_ttl_ms == 2_500
    assert lease_ovr.expires_at_ms == 3_700

    # Default constructor still defaults to DEFAULT_LEASE_TTL_MS (30_000).
    default_store = failover.LeaderLeaseStore()
    ok_def, lease_def, _ = default_store.acquire_or_renew("primary", 1_000)
    assert ok_def is True
    assert lease_def.lease_ttl_ms == failover.DEFAULT_LEASE_TTL_MS
    assert lease_def.expires_at_ms == 1_000 + failover.DEFAULT_LEASE_TTL_MS


# ===========================================================================
# 6. W3-07: apex/risk/counterparty_credit_monitor.py (Missing stablecoin fields)
# ===========================================================================


def test_w3_07_missing_stablecoin_telemetry_fails_closed_never_synthetic_prime() -> None:
    # Exact audit probe: only {"symbol": "USDC"} supplied -> MUST NOT score 100/PRIME or backing=1.0!
    res = ccm.score_stablecoin_health({"symbol": "USDC"})
    _assert_json_safe(res.to_dict())

    assert res.score <= 55.0
    assert res.score <= 15.0
    assert res.tier not in (ccm.TIER_PRIME, ccm.TIER_NORMAL)
    assert res.tier == ccm.TIER_CRITICAL_EVACUATE
    assert res.cap_multiplier == 0.0
    assert res.telemetry_incomplete is True
    assert res.telemetry_corrupt is True
    assert "MISSING_CRITICAL_RESERVE_TELEMETRY" in res.triggered_flags
    assert "FAIL_CLOSED_TELEMETRY_INTEGRITY" in res.triggered_flags
    assert "reserve_backing_ratio" in res.missing_fields
    assert "peg_deviation_bp" in res.missing_fields
    assert "redemption_queue_days" in res.missing_fields
    assert res.signal_breakdown["reserve_backing_ratio"]["value"] is None
    assert res.signal_breakdown["reserve_backing_ratio"]["status"] == "missing"
    assert res.signal_breakdown["peg_deviation_bp"]["value"] is None
    assert res.signal_breakdown["redemption_queue_days"]["value"] is None
    assert res.advisory_only is True
    assert res.auto_withdraw_executed is False

    # Omitting only reserve_backing_ratio (solvency-critical) fails closed to STRESS (<= 35) with None value.
    res_no_backing = ccm.score_stablecoin_health(
        {
            "symbol": "USDC",
            "peg_deviation_bp": 2.0,
            "redemption_queue_days": 0.5,
            "depeg_velocity_bp_per_h": 1.0,
        }
    )
    assert res_no_backing.telemetry_incomplete is True
    assert res_no_backing.telemetry_corrupt is True
    assert res_no_backing.score <= 35.0
    assert res_no_backing.tier == ccm.TIER_STRESS
    assert res_no_backing.signal_breakdown["reserve_backing_ratio"]["value"] is None
    assert "MISSING_CRITICAL_RESERVE_TELEMETRY" in res_no_backing.triggered_flags

    # Omitting redemption_queue_days while supplying peg + backing caps conservatively at WATCH (<= 55).
    res_no_queue = ccm.score_stablecoin_health(
        {
            "symbol": "USDC",
            "peg_deviation_bp": 2.0,
            "reserve_backing_ratio": 1.01,
            "depeg_velocity_bp_per_h": 1.0,
        }
    )
    assert res_no_queue.telemetry_incomplete is True
    assert res_no_queue.score <= 55.0
    assert res_no_queue.tier == ccm.TIER_WATCH
    assert res_no_queue.signal_breakdown["redemption_queue_days"]["value"] is None
    assert "MISSING_CRITICAL_RESERVE_TELEMETRY" in res_no_queue.triggered_flags

    # StablecoinTelemetry with explicit None on critical reserve field fails closed.
    res_none = ccm.score_stablecoin_health(
        ccm.StablecoinTelemetry(symbol="USDC", reserve_backing_ratio=None)  # type: ignore[arg-type]
    )
    assert res_none.telemetry_incomplete is True
    assert res_none.telemetry_corrupt is True
    assert res_none.tier == ccm.TIER_CRITICAL_EVACUATE
    assert res_none.signal_breakdown["reserve_backing_ratio"]["value"] is None
    assert "MISSING_CRITICAL_RESERVE_TELEMETRY" in res_none.triggered_flags

    # Complete healthy mapping still scores 100 / PRIME cleanly.
    res_full = ccm.score_stablecoin_health(
        {
            "symbol": "USDC",
            "peg_deviation_bp": 2.0,
            "reserve_backing_ratio": 1.01,
            "redemption_queue_days": 0.5,
            "depeg_velocity_bp_per_h": 1.0,
        }
    )
    assert res_full.score == 100.0
    assert res_full.tier == ccm.TIER_PRIME
    assert res_full.telemetry_incomplete is False
    assert res_full.telemetry_corrupt is False
    assert res_full.triggered_flags == ()


# ===========================================================================
# 7. W3-08: apex/fund/zk_solvency_attestor.py (Duplicate reserve double-counting)
# ===========================================================================


def test_w3_08_duplicate_reserve_attestations_rejected_at_issuance_and_verification() -> None:
    liabilities = [AccountLiability("LP_ALICE", Decimal("100.00"))]
    tree = build_merkle_sum_tree(liabilities, salt_seed="w3-08-solvency-seed")

    snap = AssetReserveAttestation(
        venue="FIREBLOCKS_CUSTODY",
        wallet_or_account_ref="vault-01",
        balance=Decimal("60.00"),
        snapshot_utc="2026-11-22T00:00:00Z",
    )

    # 1. Exact duplicate [snap, snap] MUST raise ValueError (never double-count $60 -> $120!).
    with pytest.raises(ValueError, match="duplicate asset reserve source"):
        issue_solvency_certificate(tree, [snap, snap], as_of_utc="2026-11-22T00:00:00Z", challenge_nonce="n-dup")

    # 2. Case/whitespace variant duplicate MUST raise ValueError.
    snap_variant = AssetReserveAttestation(
        venue="  fireblocks_custody ",
        wallet_or_account_ref=" VAULT-01 ",
        balance=Decimal("60.00"),
        snapshot_utc="2026-11-22T00:00:00Z",
    )
    with pytest.raises(ValueError, match="duplicate asset reserve source"):
        issue_solvency_certificate(
            tree, [snap, snap_variant], as_of_utc="2026-11-22T00:00:00Z", challenge_nonce="n-case"
        )

    # 3. Conflicting-balance duplicate for same (venue, account) MUST raise ValueError.
    snap_conflict = AssetReserveAttestation(
        venue="fireblocks_custody",
        wallet_or_account_ref="VAULT-01",
        balance=Decimal("40.00"),
        snapshot_utc="2026-11-22T00:00:00Z",
    )
    with pytest.raises(ValueError, match="duplicate asset reserve source"):
        issue_solvency_certificate(
            tree, [snap, snap_conflict], as_of_utc="2026-11-22T00:00:00Z", challenge_nonce="n-conflict"
        )

    # 4. Forged certificate bypassing issuance with valid root & digest over [snap, snap]
    #    claiming $120 assets >= $100 liabilities MUST be rejected as TAMPERED_INVALID!
    base_cert = issue_solvency_certificate(tree, [snap], as_of_utc="2026-11-22T00:00:00Z", challenge_nonce="n-forge")
    forged_reserves = (snap, snap_variant)
    forged_draft = replace(
        base_cert,
        asset_reserves=forged_reserves,
        asset_reserves_root_hash=compute_reserves_root_hash(forged_reserves),
        total_assets=Decimal("120.00"),
        surplus_usd=Decimal("20.00"),
        reserve_ratio=Decimal("1.2"),
        verdict=VERDICT_SOLVENT,
    )
    forged_cert = replace(forged_draft, certificate_digest=compute_certificate_digest(forged_draft))
    ver = verify_solvency_certificate(forged_cert)
    _assert_json_safe(ver)
    assert ver["verdict"] == VERDICT_TAMPERED
    assert ver["valid"] is False
    assert ver["integrity_valid"] is False
    assert ver["is_solvent"] is False
    assert "duplicate" in ver["reason"].lower()

    # 5. Distinct accounts at the same custodian sum legitimately to $120 -> SOLVENT_VERIFIED.
    snap_other_acct = AssetReserveAttestation(
        venue="FIREBLOCKS_CUSTODY",
        wallet_or_account_ref="vault-02",
        balance=Decimal("60.00"),
        snapshot_utc="2026-11-22T00:00:00Z",
    )
    legit_cert = issue_solvency_certificate(
        tree, [snap, snap_other_acct], as_of_utc="2026-11-22T00:00:00Z", challenge_nonce="n-legit"
    )
    legit_ver = verify_solvency_certificate(legit_cert)
    assert legit_ver["verdict"] == VERDICT_SOLVENT
    assert legit_ver["valid"] is True
    assert legit_ver["total_assets_usd"] == "120.00"

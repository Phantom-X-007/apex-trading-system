import json
import os
import subprocess
import sys
from dataclasses import asdict, replace
from decimal import Decimal as D, localcontext

import pytest

from apex.onchain_flow_engine import build_onchain_flow_snapshot, offline_sample_inputs
from apex.replay_harness import prove_causality
from apex.treasury_yield_engine import (
    EXECUTION_MODE,
    TreasuryYieldConfig,
    YieldVenue,
    build_treasury_yield_snapshot,
    optimize_treasury_allocation,
    score_treasury_venues,
    treasury_digest_series,
    verify_treasury_yield_snapshot,
)

NOW = 1_795_651_200_000


def venue(name, tier="T0_INSTANT", balance="0", apy="0", **overrides):
    return replace(
        YieldVenue(name, name, "USDC", tier, D(balance), D(apy), D("0"), D("25"),
                   D("100"), 0 if tier == "T0_INSTANT" else 3600, D("0"), ts_ms=NOW),
        **overrides,
    )


@pytest.mark.parametrize(("level", "floor", "locked"), [
    ("DEFCON_5_CALM", "40", "15"),
    ("DEFCON_4_GUARDED", "40", "15"),
    ("DEFCON_3_ELEVATED", "60", "0"),
    ("DEFCON_2_SEVERE", "80", "0"),
    ("DEFCON_1_EMERGENCY", "100", "0"),
])
def test_defcon_reserve_and_locked_caps(level, floor, locked):
    venues = [venue("cash", balance="500", apy="3"),
              venue("lending", "T1_HOURS", "300", "10"),
              venue("locked", "T7_LOCKED", "200", "13")]
    snap = build_treasury_yield_snapshot(venues, NOW, defcon_level=level)
    assert snap["summary"]["liquidity_floor_met"] is True
    assert D(snap["summary"]["t0_instant_share_pct"]) == D(floor)
    assert D(snap["liquidity_ladder"]["T7_LOCKED"]["target_share_pct"]) == D(locked)


def test_onchain_haircut_and_stress_evacuation():
    chain = build_onchain_flow_snapshot(**offline_sample_inputs())
    haircuts = {row["symbol"]: row["recommended_haircut_pct"]
                for row in chain["stablecoins"]}
    venues = [venue("cash", balance="40"),
              venue("peg", "T1_HOURS", "20", "30", asset="FDUSD"),
              venue("paused", "T1_HOURS", "20", "30", paused=True),
              venue("crunch", "T24_DAY", "20", "30", protocol_utilization_pct=D("90"))]
    snap = build_treasury_yield_snapshot(venues, NOW, haircuts)
    assert snap["summary"]["stressed_venues"] == ["crunch", "paused", "peg"]
    assert {(t["from_venue"], t["to_venue"]) for t in snap["planned_transfers"]} == {
        ("crunch", "cash"), ("paused", "cash"), ("peg", "cash"),
    }
    assert D(snap["summary"]["t0_instant_share_pct"]) == 100
    assert D(snap["summary"]["current_t0_instant_share_pct"]) == 40


def test_score_exact_penalties_and_churn_filter():
    cash = venue("cash", balance="100", apy="3")
    lender = venue("lending", "T1_HOURS", apy="7", asset="USDT",
                   smart_contract_risk_bp=D("100"), transfer_cost_bp=D("40"))
    score = next(s for s in score_treasury_venues([cash, lender], NOW, {"USDT": "1"})
                 if s.venue.venue_id == "lending")
    assert score.haircut_penalty_apy_pct == D("1")
    assert score.net_risk_adj_apy_pct == D("5")
    assert score.breakeven_hold_days == D("146")
    assert not optimize_treasury_allocation([cash, lender], NOW, {"USDT": "1"}).planned_transfers


def test_fee_aware_concentration_and_exact_cent_conservation():
    venues = [venue("cash", balance="1000.01", apy="3", transfer_cost_bp=D("1")),
              venue("lending", "T1_HOURS", apy="14", max_allocation_pct=D("35"),
                    transfer_cost_bp=D("2")),
              venue("bills", "T24_DAY", apy="11", max_allocation_pct=D("30"),
                    transfer_cost_bp=D("3"))]
    result = optimize_treasury_allocation(venues, NOW)
    targets = result.target_balances
    net = sum(targets.values(), D("0"))
    assert targets["lending"] <= net * D("0.35")
    assert targets["cash"] >= net * D("0.4")
    assert len(result.planned_transfers) == 2
    fees = sum((transfer.est_fee_usd for transfer in result.planned_transfers), D("0"))
    assert fees > 0
    assert net + fees == D("1000.01")
    for transfer in result.planned_transfers:
        assert transfer.amount_usd - transfer.est_fee_usd == transfer.net_inflow_usd
        assert transfer.amount_usd.as_tuple().exponent == -2
        assert transfer.execution_mode == EXECUTION_MODE
        assert transfer.requires_explicit_owner_approval is True


def test_impossible_reserve_fails_closed_without_partial_plan():
    cash = venue("cash", max_allocation_pct=D("30"))
    locked = venue("locked", "T7_LOCKED", balance="100", apy="20", paused=True)
    snap = build_treasury_yield_snapshot([cash, locked], NOW)
    assert snap["summary"]["liquidity_floor_met"] is False
    assert snap["summary"]["t0_instant_share_pct"] is None
    assert snap["planned_transfers"] == []
    assert snap["rejections"]
    assert next(v for v in snap["venues"] if v["venue_id"] == "locked")[
        "withdrawal_to_t0_required"
    ] is True


@pytest.mark.parametrize("patch", [
    {"gross_apy_pct": D("NaN")}, {"transfer_cost_bp": D("Infinity")},
    {"current_balance_usd": True}, {"current_balance_usd": D("0.001")},
    {"gross_apy_pct": D("-0.01")}, {"max_allocation_pct": D("-1")},
    {"current_balance_usd": D("-1")}, {"ts_ms": True},
    {"label": "someone@example.invalid"},
    {"label": "a" * 64},
    {"extra": {"privateKey": "must-never-be-echoed"}},
])
def test_invalid_input_rejects_entire_snapshot(patch):
    row = asdict(venue("bad"))
    snap = build_treasury_yield_snapshot([venue("cash", balance="100"), row | patch], NOW)
    assert snap["planned_transfers"] == []
    assert snap["venues"] == []
    assert snap["rejections"]
    assert "must-never-be-echoed" not in json.dumps(snap)
    assert verify_treasury_yield_snapshot(snap)


def test_future_quotes_reject_and_stale_quotes_block_inflows():
    cash = venue("cash", balance="100")
    future = venue("future", "T1_HOURS", apy="14", ts_ms=NOW + 1)
    stale = venue("stale", "T24_DAY", apy="15", ts_ms=NOW - 86_400_001)
    snap = build_treasury_yield_snapshot([cash, future], NOW)
    assert snap["rejections"] == ["future_quote"]
    assert snap["venues"] == []
    snap = build_treasury_yield_snapshot([cash, stale], NOW)
    assert snap["summary"]["stressed_venues"] == ["stale"]
    assert snap["planned_transfers"] == []


def test_actual_cent_rounded_fees_can_block_small_transfers():
    cash = venue("cash", balance="0.03")
    lender = venue("lending", "T1_HOURS", apy="10", transfer_cost_bp=D("1"))
    result = optimize_treasury_allocation([cash, lender], NOW)
    quote = next(s for s in result.scores if s.venue.venue_id == "lending")
    assert quote.breakeven_hold_days < 30
    assert result.target_balances == {"cash": D("0.03"), "lending": D("0.00")}
    assert not result.planned_transfers


def test_t0_floor_and_t7_cap_are_satisfied_across_multiple_venues():
    venues = [
        venue("cash_a", balance="20", max_allocation_pct=D("30")),
        venue("cash_b", balance="10", max_allocation_pct=D("30")),
        venue("lender", "T1_HOURS", "30", "10", max_allocation_pct=D("45")),
        venue("locked_a", "T7_LOCKED", "20", "13"),
        venue("locked_b", "T7_LOCKED", "20", "12"),
    ]
    result = optimize_treasury_allocation(venues, NOW)
    balances = {v.venue_id: v.current_balance_usd for v in venues}
    for transfer in result.planned_transfers:
        balances[transfer.from_venue] -= transfer.amount_usd
        balances[transfer.to_venue] += transfer.net_inflow_usd
        assert balances[transfer.from_venue] >= 0
    assert balances == result.target_balances
    assert balances["cash_a"] + balances["cash_b"] == D("40")
    assert balances["locked_a"] + balances["locked_b"] == D("15")


def test_forbidden_keys_in_haircut_map_fail_closed():
    snap = build_treasury_yield_snapshot([venue("cash", balance="100")], NOW, {"customerId": "hidden"})
    assert snap["rejections"] == ["forbidden_key"]
    assert snap["venues"] == []
    assert "hidden" not in json.dumps(snap)


def test_snapshot_is_canonical_and_tamper_evident():
    rows = [venue("cash", balance="100"), venue("lending", "T1_HOURS", apy="10")]
    snap = build_treasury_yield_snapshot(rows, NOW)
    with localcontext() as ctx:
        ctx.prec = 3
        assert build_treasury_yield_snapshot(rows[::-1], NOW) == snap
    assert verify_treasury_yield_snapshot(json.loads(json.dumps(snap)))
    assert not verify_treasury_yield_snapshot(snap | {"extra": True})
    snap["planned_transfers"][0]["requires_explicit_owner_approval"] = False
    assert not verify_treasury_yield_snapshot(snap)


def test_replay_proves_prefix_stability_and_detects_leaky_signal():
    frames = [
        {"now_ms": NOW + tick,
         "venues": [asdict(venue("cash", balance="100")),
                    asdict(venue("lending", "T1_HOURS", apy=str(4 + tick)))]}
        for tick in range(5)
    ]
    cfg = TreasuryYieldConfig()
    def signal(rows):
        return treasury_digest_series(rows, cfg)

    proof = prove_causality(signal, frames)
    assert proof["passed"] and len(proof["prefix_sha256"]) == 4
    assert len(set(signal(frames))) == len(frames)
    assert not prove_causality(lambda rows: [signal(rows)[-1]] * len(rows), frames)["passed"]


def test_cli_atomically_replaces_existing_snapshot(tmp_path):
    path = tmp_path / "treasury_yield.json"
    path.write_text("old", encoding="utf-8")
    subprocess.run(
        [sys.executable, "-X", "specialize=0", "-m", "apex.treasury_yield_engine",
         "--offline-sample", "--out", str(path)], check=True, capture_output=True,
    )
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    assert verify_treasury_yield_snapshot(snapshot)
    assert snapshot["summary"]["execution_mode"] == EXECUTION_MODE
    assert list(tmp_path.iterdir()) == [path]


def test_cli_stages_complete_snapshot_and_cleans_up_if_replace_fails(tmp_path, monkeypatch):
    from apex.treasury_yield_engine import main

    path = tmp_path / "treasury_yield.json"
    path.write_text("old", encoding="utf-8")
    fsync = os.fsync
    flushed = []

    def record_sync(fd):
        fsync(fd)
        flushed.append(True)

    def reject_replace(source, destination):
        assert destination == path
        assert source.parent == path.parent
        assert verify_treasury_yield_snapshot(json.loads(source.read_text(encoding="utf-8")))
        assert path.read_text(encoding="utf-8") == "old"
        assert flushed == [True]
        raise PermissionError("simulated replace failure")

    monkeypatch.setattr(os, "fsync", record_sync)
    monkeypatch.setattr(os, "replace", reject_replace)
    with pytest.raises(PermissionError, match="simulated replace failure"):
        main(["--offline-sample", "--out", str(path)])
    assert list(tmp_path.iterdir()) == [path]

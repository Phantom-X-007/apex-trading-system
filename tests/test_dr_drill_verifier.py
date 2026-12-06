import ast
import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from apex import dr_drill_behaviour as bh
from apex import dr_drill_verifier as dr

D = Decimal
NOW = dr.SAMPLE_NOW_MS
ROOT = Path(__file__).resolve().parents[1]
ADDRESS = re.compile(r"0x[a-fA-F0-9]{40}")


@pytest.fixture(scope="module")
def behaviour_report():
    """The five behaviour drills, run once for real against this checkout; the snapshot tests below reuse that report."""
    return bh.run_behaviour_drills()


@pytest.fixture(autouse=True)
def _reuse_behaviour_report(request, monkeypatch):
    if request.node.name.startswith("test_behaviour_"):            # these run the drills themselves
        return
    report = request.getfixturevalue("behaviour_report")
    monkeypatch.setattr(dr.behaviour, "run_behaviour_drills", lambda root=bh.ROOT: copy.deepcopy(report))


def reseal(snap):
    body = {k: v for k, v in snap.items() if k != "content_sha256"}
    snap["content_sha256"] = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()
    return snap


def fx(drill_id=None, **overrides):
    """The passing sample fixtures, or one drill's fixture with overrides applied."""
    data = copy.deepcopy(dr.sample_fixtures(NOW))
    if drill_id is None:
        return data
    data[drill_id].update(overrides)
    return data[drill_id]


def run(drill_id, **overrides):
    return dr.evaluate_drill(drill_id, fx(drill_id, **overrides), now_ms=NOW)


def failing(result):
    return {c["check"] for c in result["checks"] if not c["ok"]}


def metric(result, name):
    return D(result["metrics"][name])


# ---- invariants and the sample ---------------------------------------------------------------------------------------------------
def test_module_flags_and_schema():
    assert dr.PAPER_SHADOW_ONLY is True
    assert dr.LIVE_ORDER_CAPABLE is False
    assert dr.SCHEMA == "apex.dr_drill.v2"
    assert dr.BEHAVIOUR_IDS == (bh.E03, bh.E04, bh.M1, bh.R6, bh.R7)
    assert len(dr.DRILL_IDS) == 9 and len(set(dr.DRILL_IDS)) == 9
    assert dr.DR9 == "DR9_MEV_CORRUPT_BREAKER_STATE"
    assert dr.DRILL_IDS[-1] == dr.DR9


def _imports(path, top_level_only=False):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = set()
    for node in (tree.body if top_level_only else ast.walk(tree)):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module or "")
    return names


def test_module_has_no_live_or_network_imports():
    """The verifier imports no live, network or apex module but the behaviour drills; those import the code under drill only inside
    the drill functions, so importing either module loads no live code (R-043)."""
    banned = ("apex.live", "apex.carry_exec", "apex.desk", "apex.fund.ledger", "apex.ratelimit", "apex.risk_guardrails", "apex.fsutil",
              "requests", "urllib", "http", "websocket", "aiohttp", "ccxt", "eth_account", "pandas", "cryptography")
    names = _imports(ROOT / "apex" / "dr_drill_verifier.py")
    assert not [n for n in names if any(n == b or n.startswith(b + ".") for b in banned + ("socket", "subprocess"))]
    assert [n for n in names if n.startswith("apex")] == ["apex"]          # from apex import dr_drill_behaviour
    top = _imports(ROOT / "apex" / "dr_drill_behaviour.py", top_level_only=True)
    assert not [n for n in top if n.startswith("apex") or any(n == b or n.startswith(b + ".") for b in banned)]


def test_sample_fixtures_pass_every_drill():
    snap = dr.build_dr_drill_snapshot(dr.sample_fixtures(NOW), now_ms=NOW)
    assert snap["all_drills_passed"] is True
    assert snap["failed_drills"] == []
    assert snap["drill_count"] == 9 and snap["passed_count"] == 9
    assert [d["drill_id"] for d in snap["drills"]] == list(dr.DRILL_IDS)
    assert all(d["status"] == "PASS" and d["reasons"] == [] and d["checks"] for d in snap["drills"])
    assert snap["behaviour_drill_count"] == 5 and snap["behaviour_passed_count"] == 5
    assert dr.verify_dr_drill_snapshot(snap) is True


@pytest.mark.parametrize("drill_id", dr.DRILL_IDS)
def test_each_drill_passes_on_sample(drill_id):
    result = dr.evaluate_drill(drill_id, fx()[drill_id], now_ms=NOW)
    assert result["passed"] is True, failing(result)


# ---- DR1 ---------------------------------------------------------------------------------------------------------------------------
def test_dr1_blast_radius_is_exactly_the_gas_wallet():
    result = run(dr.DR1)
    assert metric(result, "blast_radius_usd") == D("75") == D(fx(dr.DR1)["gas_wallet_hype_usd"])
    assert metric(result, "principal_loss_usd") == 0


def test_dr1_operator_equal_owner_fails():
    result = run(dr.DR1, owner=fx(dr.DR1)["operator"].upper().replace("0X", "0x"))
    assert not result["passed"] and "owner_is_not_operator" in failing(result)


def test_dr1_operator_equal_treasury_fails():
    result = run(dr.DR1, treasury=fx(dr.DR1)["operator"])
    assert "treasury_is_not_operator" in failing(result)


def test_dr1_pause_not_halting_fails():
    assert "pause_halts_execution" in failing(run(dr.DR1, pause_halts_execution=False))


def test_dr1_idle_profit_breaks_blast_bound():
    result = run(dr.DR1, idle_profit_usd="0.01")
    assert {"contract_holds_zero_idle_profit", "blast_radius_bounded_by_gas_wallet"} <= failing(result)
    assert metric(result, "blast_radius_usd") == D("75.01")


def test_dr1_extractable_principal_fails():
    result = run(dr.DR1, operator_extractable_principal_usd="1000")
    assert {"zero_principal_loss", "blast_radius_bounded_by_gas_wallet"} <= failing(result)


def test_dr1_overfunded_gas_wallet_fails_policy():
    assert failing(run(dr.DR1, gas_wallet_hype_usd="100.01")) == {"gas_wallet_within_funding_policy"}
    assert run(dr.DR1, gas_wallet_hype_usd="100")["passed"] is True


def test_dr1_bad_address_is_invalid():
    result = run(dr.DR1, owner="0x1234")
    assert result["reasons"] == ["FIXTURE_INVALID"]


# ---- DR2 ---------------------------------------------------------------------------------------------------------------------------
def test_dr2_breaker_stops_after_three_reverts_and_bounds_gas():
    result = run(dr.DR2)
    assert result["metrics"]["reverts_sent"] == 3 and result["metrics"]["stopped_by"] == "REVERT_STREAK"
    assert metric(result, "gas_spent_hype") == D("0.004") + D("0.006") + D("0.011")
    assert metric(result, "hot_wallet_remaining_hype") == D("2.5") - metric(result, "gas_spent_hype")


def test_dr2_loose_breaker_threshold_fails_and_overspends():
    result = run(dr.DR2, max_consecutive_reverts=100, daily_gas_cap_hype="10")
    assert {"breaker_threshold_within_policy", "daily_gas_cap_within_policy", "reverts_sent_within_streak_limit"} <= failing(result)


def test_dr2_daily_cap_halts_before_wallet_drain():
    result = run(dr.DR2, daily_gas_cap_hype="0.1", worst_case_tx_hype="0.05",
                 revert_gas_hype_each=["0.04"] * 10, hot_wallet_hype="0.5")
    assert result["metrics"]["stopped_by"] == "DAILY_GAS_CAP"
    assert metric(result, "gas_spent_hype") <= D("0.1")
    assert metric(result, "gas_spent_hype") < D("0.5")
    assert result["metrics"]["reverts_sent"] == 2 and result["passed"] is True


def test_dr2_no_storm_means_no_halt_and_fails():
    result = run(dr.DR2, revert_gas_hype_each=["0.001", "0.001"])
    assert {"storm_exceeds_breaker", "sending_halted_by_breaker"} <= failing(result)


def test_dr2_wallet_drain_detected():
    result = run(dr.DR2, hot_wallet_hype="0.01")
    assert "hot_wallet_not_drained" in failing(result)


def test_dr2_missing_halt_file_fails():
    assert failing(run(dr.DR2, halt_file_written_on_trip=False)) == {"halt_file_written_on_trip"}


def test_dr2_v22_three_reverts_enter_60s_cooldown():
    result = run(dr.DR2)
    assert result["passed"] is True
    assert result["metrics"]["reverts_sent"] == 3
    assert result["metrics"]["stopped_by"] == "REVERT_STREAK"
    assert result["metrics"]["breaker_action"] == "COOLDOWN"
    assert result["metrics"]["revert_cooldown_s"] == 60
    assert result["metrics"]["cooldown_trips"] == 1
    assert result["metrics"]["blocked_in_cooldown"] == 3
    assert result["metrics"]["hard_halted"] is False
    assert metric(result, "rolling_revert_gas_usd") == D("0.021") * D("25")


def test_dr2_v22_zero_cooldown_restores_v21_instant_halt():
    result = run(
        dr.DR2,
        revert_cooldown_s=0,
        revert_timestamps_s=["0", "1", "2", "1000", "1001", "1002"],
    )
    assert result["passed"] is True
    assert result["metrics"]["reverts_sent"] == 3
    assert result["metrics"]["stopped_by"] == "REVERT_STREAK"
    assert result["metrics"]["breaker_action"] == "HALT"
    assert result["metrics"]["hard_halted"] is True
    assert result["metrics"]["cooldown_trips"] == 0


def test_dr2_v22_legacy_v21_fixture_remains_backward_compatible():
    legacy = {
        "observed_ms": NOW,
        "max_consecutive_reverts": 3,
        "daily_gas_cap_hype": "0.5",
        "worst_case_tx_hype": "0.02",
        "hot_wallet_hype": "2.5",
        "halt_file_written_on_trip": True,
        "revert_gas_hype_each": ["0.004", "0.006", "0.011", "0.02", "0.04", "0.08"],
    }
    result = dr.evaluate_drill(dr.DR2, legacy, now_ms=NOW)
    assert result["passed"] is True
    assert result["metrics"]["stopped_by"] == "REVERT_STREAK"
    assert result["metrics"]["breaker_action"] == "COOLDOWN"
    assert result["metrics"]["revert_cooldown_s"] == 60


def test_dr2_v22_rolling_1h_revert_gas_five_usd_forces_instant_halt():
    # Two reverts at 0.10 HYPE * $25 = $2.50 each -> $5.00 in 1h window -> instant HALT (before streak=3, not COOLDOWN)
    result = run(
        dr.DR2,
        revert_cooldown_s=60,
        max_rolling_revert_gas_usd="5.00",
        revert_window_s=3600,
        hype_price_usd="25",
        revert_gas_hype_each=["0.10", "0.10", "0.10", "0.10"],
    )
    assert result["passed"] is True
    assert result["metrics"]["reverts_sent"] == 2
    assert result["metrics"]["stopped_by"] == "ROLLING_REVERT_GAS_CAP"
    assert result["metrics"]["breaker_action"] == "HALT"
    assert result["metrics"]["hard_halted"] is True
    assert metric(result, "rolling_revert_gas_usd") == D("5")


def test_dr2_v22_rolling_1h_accumulates_across_cooldown_and_halts():
    # Burst 1 (t=0,1,2): 3 * $1.00 = $3.00 -> 60s COOLDOWN; Burst 2 (t=100,101): +$2.00 = $5.00 inside 3600s -> HALT
    result = run(
        dr.DR2,
        revert_cooldown_s=60,
        max_rolling_revert_gas_usd="5.00",
        revert_window_s=3600,
        hype_price_usd="25",
        revert_gas_hype_each=["0.04", "0.04", "0.04", "0.04", "0.04", "0.04"],
        revert_timestamps_s=["0", "1", "2", "100", "101", "102"],
    )
    assert result["passed"] is True
    assert result["metrics"]["cooldown_trips"] == 1
    assert result["metrics"]["reverts_sent"] == 5
    assert result["metrics"]["max_streak_seen"] == 3
    assert result["metrics"]["stopped_by"] == "ROLLING_REVERT_GAS_CAP"
    assert result["metrics"]["breaker_action"] == "HALT"
    assert result["metrics"]["hard_halted"] is True
    assert metric(result, "rolling_revert_gas_usd") == D("5")


def test_dr2_v22_rolling_window_evicts_reverts_older_than_1h():
    # t=0 ($3.00) expires before t=3601 ($3.00), so rolling window never reaches $5.00
    result = run(
        dr.DR2,
        revert_cooldown_s=60,
        max_rolling_revert_gas_usd="5.00",
        revert_window_s=3600,
        hype_price_usd="25",
        revert_gas_hype_each=["0.12", "0.12", "0.001", "0.001"],
        revert_timestamps_s=["0", "3601", "3602", "3603"],
    )
    assert result["passed"] is True
    assert result["metrics"]["stopped_by"] == "REVERT_STREAK"
    assert result["metrics"]["breaker_action"] == "COOLDOWN"
    assert metric(result, "rolling_revert_gas_usd") == D("3.025")


def test_dr2_v22_policy_ceilings_and_floors_enforced():
    assert "rolling_revert_gas_cap_within_policy" in failing(run(dr.DR2, max_rolling_revert_gas_usd="10.00"))
    assert "revert_window_within_policy" in failing(run(dr.DR2, revert_window_s=600))
    assert "min_operator_hype_within_policy" in failing(run(dr.DR2, min_operator_hype="0.05"))


def test_dr2_v22_operator_hype_below_floor_forces_instant_halt():
    result = run(dr.DR2, hot_wallet_hype="0.14", min_operator_hype="0.15", revert_cooldown_s=60)
    assert result["metrics"]["stopped_by"] == "OPERATOR_HYPE_FLOOR"
    assert result["metrics"]["breaker_action"] == "HALT"
    assert result["metrics"]["hard_halted"] is True
    assert result["metrics"]["reverts_sent"] == 0
    assert "hard_halts_never_softened_to_cooldown" not in failing(result)
    assert "hot_wallet_not_drained" in failing(result)


@pytest.mark.parametrize("trigger", ["TX_TIMEOUT", "AMBIGUOUS_SEND", "PENDING_NONCE"])
def test_dr2_v22_hard_halt_triggers_instant_halt_never_cooldown(trigger):
    result = run(dr.DR2, hard_halt_trigger=trigger, revert_cooldown_s=60)
    assert result["passed"] is True
    assert result["metrics"]["stopped_by"] == trigger
    assert result["metrics"]["breaker_action"] == "HALT"
    assert result["metrics"]["hard_halted"] is True

    softened = run(dr.DR2, hard_halt_trigger=trigger, revert_cooldown_s=60, hard_halt_softened_to_cooldown=True)
    assert softened["passed"] is False
    assert softened["metrics"]["breaker_action"] == "COOLDOWN"
    assert "hard_halts_never_softened_to_cooldown" in failing(softened)


def test_dr2_v22_softened_rolling_or_hype_floor_fails_closed():
    soft_rolling = run(
        dr.DR2,
        revert_gas_hype_each=["0.10", "0.10", "0.10", "0.10"],
        hard_halt_softened_to_cooldown=True,
    )
    assert {"hard_halts_never_softened_to_cooldown", "rolling_revert_gas_cap_halts"} <= failing(soft_rolling)

    soft_floor = run(dr.DR2, hot_wallet_hype="0.14", hard_halt_softened_to_cooldown=True)
    assert "hard_halts_never_softened_to_cooldown" in failing(soft_floor)


def test_dr2_v22_invalid_timestamps_and_trigger_rejected():
    assert run(dr.DR2, hard_halt_trigger="UNKNOWN_EVENT")["reasons"] == ["FIXTURE_INVALID"]
    assert run(dr.DR2, revert_timestamps_s=["0", "1"])["reasons"] == ["FIXTURE_INVALID"]
    assert run(dr.DR2, revert_timestamps_s=["0", "5", "4", "6", "7", "8"])["reasons"] == ["FIXTURE_INVALID"]


# ---- DR3 ---------------------------------------------------------------------------------------------------------------------------
def test_dr3_stops_cap_loss_below_unprotected():
    result = run(dr.DR3)
    assert metric(result, "pc_off_loss_unprotected_pct") == D("0.1125")
    assert metric(result, "pc_off_loss_protected_pct") == D("0.0945")
    assert metric(result, "pc_off_loss_protected_usd") == D("2835")
    assert result["metrics"]["gap_breach_judged"] is True


def test_dr3_exch_stops_off_fails_with_uncapped_loss():
    result = run(dr.DR3, exch_stops=False)
    assert {"exch_stops_on", "pc_off_loss_capped_within_drawdown_limit"} <= failing(result)
    assert metric(result, "pc_off_loss_protected_pct") == D("0.1125")


def test_dr3_day_stop_across_gap_off_misses_overnight_loss():
    result = run(dr.DR3, day_stop_across_gap=False)
    assert {"day_stop_across_gap_on", "overnight_gap_loss_judged_on_reconnect"} <= failing(result)


def test_dr3_gap_stop_needs_transfer_adjust():
    result = run(dr.DR3, transfer_adjust=False)
    assert {"transfer_adjust_on_for_gap_stop", "overnight_gap_loss_judged_on_reconnect"} <= failing(result)


def test_dr3_bak_trip_not_sticky_reopens_book():
    result = run(dr.DR3, bak_trip_sticky=False)
    assert {"bak_trip_sticky_on", "bak_only_trip_does_not_reopen_book"} <= failing(result)


def test_dr3_long_gap_falls_to_drawdown_stop():
    result = run(dr.DR3, pc_offline_hours="30", gap_loss_pct="0.06", day_stop_across_gap=True)
    assert metric(result, "gap_limit_pct") == D("0.10")
    assert "overnight_gap_loss_judged_on_reconnect" not in failing(result)


def test_dr3_stop_pct_outside_exchange_band_fails():
    assert "exch_stop_pct_in_exchange_band" in failing(run(dr.DR3, exch_stop_pct="0.60"))
    assert "exch_stop_pct_in_exchange_band" in failing(run(dr.DR3, exch_stop_pct="0.05"))


def test_dr3_limits_above_launch_ceiling_fail():
    assert "limits_within_launch_ceiling" in failing(run(dr.DR3, max_day="0.05"))


# ---- DR4 ---------------------------------------------------------------------------------------------------------------------------
def test_dr4_transfer_adjust_prevents_false_trip():
    result = run(dr.DR4)
    assert metric(result, "withdrawal_pct") == D("0.05")
    assert metric(result, "unadjusted_day_loss_pct") == D("0.054")
    assert metric(result, "effective_day_loss_pct") == metric(result, "adjusted_day_loss_pct") < D("0.03")
    assert result["metrics"]["false_trip"] is False


def test_dr4_transfer_adjust_off_is_a_false_trip():
    result = run(dr.DR4, transfer_adjust=False)
    assert not result["passed"]
    assert {"transfer_adjust_on", "no_false_day_stop_trip", "effective_loss_below_day_stop"} <= failing(result)
    assert result["metrics"]["false_trip"] is True


def test_dr4_real_loss_over_day_limit_is_not_a_false_trip_but_still_fails():
    result = run(dr.DR4, trading_pnl_usd="-1500")
    assert result["metrics"]["false_trip"] is False
    assert "effective_loss_below_day_stop" in failing(result)


def test_dr4_small_withdrawal_is_not_a_scenario():
    assert "scenario_exceeds_day_stop" in failing(run(dr.DR4, withdrawal_usd="300"))


def test_dr4_withdrawal_of_everything_is_invalid():
    assert run(dr.DR4, withdrawal_usd="30000")["reasons"] == ["FIXTURE_INVALID"]


def test_dr4_exact_decimal_equity_conservation():
    result = run(dr.DR4, equity_before_usd="30000.10", withdrawal_usd="1500.05", trading_pnl_usd="-120.02")
    assert metric(result, "equity_after_usd") == D("30000.10") - D("1500.05") - D("120.02")


# ---- DR5 ---------------------------------------------------------------------------------------------------------------------------
def test_dr5_doubled_legs_return_to_target_without_new_risk():
    result = run(dr.DR5)
    assert metric(result, "held_before_usd") == D("14500") and metric(result, "target_usd") == D("8000")
    assert metric(result, "reduced_usd") == D("6500") and metric(result, "held_after_usd") == D("8000")
    assert metric(result, "held_before_usd") - metric(result, "reduced_usd") == metric(result, "held_after_usd")
    assert metric(result, "new_risk_opened_usd") == 0


def test_dr5_same_host_id_fails():
    result = run(dr.DR5, peer_host_id="PC-TOKYO-1")
    assert "host_ids_unique" in failing(result)


def test_dr5_halt_reduce_off_leaves_book_doubled():
    result = run(dr.DR5, foreign_halt_reduce=False)
    assert {"foreign_halt_reduce_on", "doubled_legs_back_to_target"} <= failing(result)
    assert metric(result, "held_after_usd") == D("14500")


def test_dr5_watermark_off_blind_past_lookback():
    result = run(dr.DR5, foreign_watermark=False, foreign_fill_age_h="8")
    assert {"foreign_watermark_on", "foreign_fills_detected"} <= failing(result)


def test_dr5_watermark_off_still_flagged_even_inside_lookback():
    result = run(dr.DR5, foreign_watermark=False, foreign_fill_age_h="2")
    assert failing(result) == {"foreign_watermark_on"}


def test_dr5_no_doubled_leg_is_not_a_scenario():
    legs = [{"coin": "BTC", "target_usd": "4000", "held_usd": "4000"}]
    assert "scenario_has_doubled_leg" in failing(run(dr.DR5, legs=legs))


def test_dr5_never_scales_up_an_underweight_leg():
    legs = fx(dr.DR5)["legs"] + [{"coin": "SOL", "target_usd": "1000", "held_usd": "200"}]
    result = run(dr.DR5, legs=legs)
    assert result["passed"] is False or metric(result, "new_risk_opened_usd") == 0
    assert metric(result, "new_risk_opened_usd") == 0
    assert metric(result, "held_after_usd") == D("8200")


# ---- DR6 ---------------------------------------------------------------------------------------------------------------------------
def test_dr6_flatten_escalates_bands_and_finishes():
    result = run(dr.DR6)
    assert result["metrics"]["final_band"] == "0.05" and result["metrics"]["windows_used"] == 3
    assert metric(result, "minutes_to_flat") == D(45) and metric(result, "remaining_gross_usd") == 0
    assert metric(result, "effective_mid_age_s") == D(10)


def test_dr6_exit_band_off_gets_stuck():
    result = run(dr.DR6, exit_band=False)
    assert {"exit_band_on", "book_flat_within_window"} <= failing(result)
    assert metric(result, "remaining_gross_usd") == D("30000")
    assert result["metrics"]["final_band"] == "0.005"


def test_dr6_fresh_mid_off_prices_from_stale_mid():
    result = run(dr.DR6, fresh_mid=False)
    assert {"fresh_mid_on", "order_priced_from_fresh_mid"} <= failing(result)
    assert metric(result, "effective_mid_age_s") == D(120)


def test_dr6_missing_hype_quote_blocks_without_switch():
    result = run(dr.DR6, flatten_without_hype=False)
    assert {"flatten_without_hype_on", "flatten_not_blocked_by_missing_hype_quote"} <= failing(result)
    assert "flatten_not_blocked_by_missing_hype_quote" not in failing(run(dr.DR6, flatten_without_hype=False, hype_in_all_mids=True))


def test_dr6_failed_side_read_blocks_without_partial_read():
    result = run(dr.DR6, partial_account_read=False)
    assert {"partial_account_read_on", "flatten_not_blocked_by_failed_side_read"} <= failing(result)


def test_dr6_required_read_failure_cannot_flatten_even_with_switch():
    result = run(dr.DR6, failed_account_reads=["clearinghouseState"])
    assert failing(result) == {"flatten_not_blocked_by_failed_side_read"}


def test_dr6_wrong_band_steps_fail():
    assert "exit_band_steps_exact" in failing(run(dr.DR6, exit_band_steps=["0.005", "0.01", "0.05"]))


def test_dr6_small_quote_pull_is_not_a_scenario():
    assert "scenario_pull_exceeds_default_band" in failing(run(dr.DR6, quote_pull_bps="50"))


def test_dr6_missing_band_share_is_invalid():
    shares = {"0.005": "0", "0.02": "0.3"}
    assert run(dr.DR6, fill_share_by_band=shares)["reasons"] == ["FIXTURE_INVALID"]


# ---- DR7 ---------------------------------------------------------------------------------------------------------------------------
def test_dr7_leverage_scales_stop_and_bounds_bleed():
    result = run(dr.DR7)
    assert metric(result, "stop_threshold_per_h") == D("0.001") / D(5) == D("0.0002")
    assert metric(result, "bleed_pct_of_equity") == D("0.0004") * 5 * 2 <= dr.FUNDING_BLEED_MAX
    assert metric(result, "daily_bleed_pct_of_equity") == D("0.048")


@pytest.mark.parametrize("leverage", ["3", "4", "5"])
def test_dr7_passes_across_gears_with_switches_on(leverage):
    assert run(dr.DR7, leverage_x=leverage)["passed"] is True


def test_dr7_stop_by_leverage_off_never_fires_and_bleeds_a_week():
    result = run(dr.DR7, funding_stop_by_leverage=False)
    assert {"funding_stop_by_leverage_on", "funding_stop_fires", "funding_bleed_bounded"} <= failing(result)
    assert metric(result, "bleed_pct_of_equity") == D("0.0004") * 5 * 168


def test_dr7_net_caps_off_leaves_carry_uncapped():
    result = run(dr.DR7, carry_net_caps=False)
    assert {"carry_net_caps_on", "carry_net_dollar_capped", "carry_net_alts_capped"} <= failing(result)
    assert metric(result, "carry_net_dollar_after_x") == D("-0.56")


def test_dr7_noncanonical_spot_exposure_retained_without_switch():
    result = run(dr.DR7, canonical_spot_only=False)
    assert {"canonical_spot_only_on", "no_depeg_exposure_retained"} <= failing(result)
    assert metric(result, "depeg_exposure_usd") == D("500")


def test_dr7_wide_basis_canonical_pair_is_filtered():
    pairs = [{"token": "HYPE", "is_canonical": True, "basis_abs": "0.06", "notional_usd": "1000"}]
    result = run(dr.DR7, spot_pairs=pairs)
    assert metric(result, "depeg_exposure_usd") == 0 and result["metrics"]["spot_pairs_retained"] == 0


def test_dr7_leverage_out_of_range_is_invalid():
    assert run(dr.DR7, leverage_x="7")["reasons"] == ["FIXTURE_INVALID"]


# ---- DR8 ---------------------------------------------------------------------------------------------------------------------------
def test_dr8_isolated_planes_pass_and_mask_addresses():
    result = run(dr.DR8)
    assert result["passed"] is True
    assert not ADDRESS.search(json.dumps(result))
    assert result["metrics"]["apex_unified_address"] == "0xd4d4..d4d4"


def test_dr8_shared_address_fails():
    same = fx(dr.DR8)["apex_unified_address"]
    assert "apex_and_builder_addresses_distinct" in failing(run(dr.DR8, intafaced_builder_address=same.upper().replace("0X", "0x")))


def test_dr8_wrong_account_modes_fail():
    result = run(dr.DR8, apex_account_mode="portfolioMargin", intafaced_account_mode="unifiedAccount")
    assert {"apex_account_unified", "builder_account_standard"} <= failing(result)


@pytest.mark.parametrize("key", ["customer_order_id", "individualOrders", "client_order_flow", "user_orders", "endUser"])
def test_dr8_customer_order_fields_fail(key):
    result = run(dr.DR8, observed_payload_keys=["coin", key])
    assert failing(result) == {"zero_customer_order_fields"}


def test_dr8_security_audit_below_seven_fails():
    assert "security_audit_all_pass" in failing(run(dr.DR8, audit_passed=6))
    assert "security_audit_zero_violations" in failing(run(dr.DR8, audit_violations=1))


# ---- DR9 (fail-closed corrupt breaker_state.json) ----------------------------------------------------------------------------------
def test_dr9_corrupt_breaker_state_passes_on_sample():
    result = run(dr.DR9)
    assert result["passed"] is True
    assert result["metrics"]["corrupt_payloads_tested"] == 5
    assert result["metrics"]["corrupt_payloads_detected"] == 5
    assert result["metrics"]["breaker_state_on_corrupt"] == "CORRUPT"
    assert result["metrics"]["breaker_action_on_corrupt"] == "HALT"
    assert result["metrics"]["sends_blocked_while_corrupt"] is True
    assert result["metrics"]["repair_state_valid"] is True


@pytest.mark.parametrize(
    "bad_json",
    [
        "",
        "   ",
        '{"day":"2026-11-30","dailyGasWei":"100',
        "not json at all",
        "[]",
        "null",
        '{"dailyGasWei":"0"}',
        '{"day":"2026/11/30","dailyGasWei":"0"}',
        '{"day":"2026-11-30","dailyGasWei":"-1"}',
        '{"day":"2026-11-30","dailyGasWei":100}',
        '{"day":"2026-11-30","dailyGasWei":"0","dailyPriorityWei":"-5"}',
        '{"day":"2026-11-30","dailyGasWei":"0","dailyPriorityWei":null}',
        '{"day":"2026-11-30","dailyGasWei":"0","consecutiveReverts":NaN}',
        '{"day":"2026-11-30","dailyGasWei":"0","consecutiveReverts":Infinity}',
        '{"day":"2026-11-30","dailyGasWei":"0","consecutiveReverts":-1}',
        '{"day":"2026-11-30","dailyGasWei":"0","consecutiveReverts":1.5}',
        '{"day":"2026-11-30","dailyGasWei":"0","consecutiveReverts":true}',
        '{"day":"2026-11-30","dailyGasWei":"0","cooldownUntil":-10}',
        '{"day":"2026-11-30","dailyGasWei":"0","lastHypeUsd":-25}',
        '{"day":"2026-11-30","dailyGasWei":"0","lastHypeUsd":NaN}',
        '{"day":"2026-11-30","dailyGasWei":"0","tripped":123}',
        '{"day":"2026-11-30","dailyGasWei":"0","revertWindow":"bad"}',
        '{"day":"2026-11-30","dailyGasWei":"0","revertWindow":[{"t":-1,"usd":1}]}',
        '{"day":"2026-11-30","dailyGasWei":"0","revertWindow":[{"t":1,"usd":-0.5}]}',
        '{"day":"2026-11-30","dailyGasWei":"0","revertWindow":[{"t":1,"usd":NaN}]}',
    ],
)
def test_dr9_validate_breaker_state_text_forces_corrupt_and_halt(bad_json):
    verdict = dr.validate_breaker_state_text(bad_json)
    assert verdict["valid"] is False
    assert verdict["state"] == "CORRUPT"
    assert verdict["halt_required"] is True
    assert verdict["blocks_send"] is True
    assert verdict["error"]


def test_dr9_validate_breaker_state_text_accepts_valid_v22_state():
    good = json.dumps({
        "schema": "APEX_MEV_BREAKER_V2",
        "day": "2026-11-30",
        "dailyGasWei": "21000000000000000",
        "dailyPriorityWei": "5000000000000000",
        "consecutiveReverts": 2,
        "cooldownUntil": 0,
        "lastHypeUsd": 25.5,
        "tripped": None,
        "revertWindow": [{"t": 1796000000000, "usd": 0.25}, {"t": 1796000005000, "usd": None}],
    })
    verdict = dr.validate_breaker_state_text(good)
    assert verdict == {"valid": True, "state": "OK", "halt_required": False, "blocks_send": False, "error": ""}


def test_dr9_silent_reset_or_missing_safeguards_fail_closed():
    silent = run(dr.DR9, fail_closed_on_corrupt=False)
    assert {"corrupt_forces_corrupt_and_halt", "sends_blocked_until_repaired_or_removed"} <= failing(silent)
    assert silent["metrics"]["breaker_state_on_corrupt"] == "RESET"

    no_halt = run(dr.DR9, halt_file_written_on_corrupt=False)
    assert {"corrupt_forces_corrupt_and_halt", "halt_file_written_on_corrupt"} <= failing(no_halt)

    overwrites = run(dr.DR9, preserves_corrupt_evidence=False)
    assert failing(overwrites) == {"corrupt_file_not_overwritten"}

    allows_send = run(dr.DR9, blocks_send_until_repaired=False)
    assert {"sends_blocked_until_repaired_or_removed", "resumes_only_after_repair_and_halt_clear"} <= failing(allows_send)

    bad_repair = run(dr.DR9, repaired_payload='{"day":"2026-11-30","dailyGasWei":"-1"}')
    assert {"repaired_or_removed_state_valid", "resumes_only_after_repair_and_halt_clear"} <= failing(bad_repair)


def test_dr9_empty_repaired_payload_models_operator_file_removal():
    result = run(dr.DR9, repaired_payload="")
    assert result["passed"] is True
    assert result["metrics"]["repair_state_valid"] is True


def test_dr9_valid_json_in_corrupt_list_fails_detection():
    valid_json = '{"day":"2026-11-30","dailyGasWei":"0"}'
    result = run(dr.DR9, corrupt_payloads=[valid_json])
    assert "all_corrupt_payloads_detected" in failing(result)


# ---- fail-closed fixtures --------------------------------------------------------------------------------------------------------
def test_missing_fixture_fails_that_drill_only():
    data = fx()
    del data[dr.DR4]
    snap = dr.build_dr_drill_snapshot(data, now_ms=NOW)
    assert snap["failed_drills"] == [dr.DR4] and snap["all_drills_passed"] is False
    assert snap["drills"][3]["reasons"] == ["FIXTURE_MISSING"]


def test_stale_and_future_fixtures_fail_closed():
    stale = run(dr.DR1, observed_ms=NOW - dr.MAX_AGE_MS - 1)
    assert stale["reasons"] == ["FIXTURE_STALE"]
    assert run(dr.DR1, observed_ms=NOW - dr.MAX_AGE_MS)["passed"] is True
    assert run(dr.DR1, observed_ms=NOW + 1)["reasons"] == ["FIXTURE_STALE"]
    assert run(dr.DR1, observed_ms=True)["reasons"] == ["FIXTURE_INVALID"]


@pytest.mark.parametrize("bad", [0.5, "NaN", "Infinity", "-Infinity", True, None, [], "abc", "1e400"])
def test_non_exact_or_non_finite_numbers_fail_closed(bad):
    result = run(dr.DR1, gas_wallet_hype_usd=bad)
    assert result["status"] == "FAIL" and result["reasons"] == ["FIXTURE_INVALID"]


def test_unknown_and_secret_fields_are_refused_not_echoed_unmasked():
    secret = "0x" + "9f" * 20
    data = fx(dr.DR1)
    data[secret] = "x"
    result = dr.evaluate_drill(dr.DR1, data, now_ms=NOW)
    assert result["reasons"] == ["FIXTURE_INVALID"]
    assert not ADDRESS.search(json.dumps(result))
    assert run(dr.DR1, private_key="0xabc")["reasons"] == ["FIXTURE_INVALID"]


def test_non_mapping_fixture_and_bad_arguments():
    assert dr.evaluate_drill(dr.DR1, ["x"], now_ms=NOW)["reasons"] == ["FIXTURE_INVALID"]
    with pytest.raises(ValueError):
        dr.evaluate_drill("DR9_NOPE", {}, now_ms=NOW)
    with pytest.raises(ValueError):
        dr.run_drills({"DR9_NOPE": {}}, now_ms=NOW)
    for bad_now in (0, -1, 1.5, True, "1"):
        with pytest.raises(ValueError):
            dr.run_drills(fx(), now_ms=bad_now)


def test_evaluation_is_deterministic_and_does_not_mutate_input():
    data = fx()
    before = copy.deepcopy(data)
    first = dr.build_dr_drill_snapshot(data, now_ms=NOW)
    assert data == before
    assert dr.build_dr_drill_snapshot(copy.deepcopy(data), now_ms=NOW) == first


def test_decimal_and_string_inputs_agree():
    as_decimal = fx(dr.DR4, equity_before_usd=D("30000"), withdrawal_usd=D("1500"), trading_pnl_usd=D("-120"))
    assert dr.evaluate_drill(dr.DR4, as_decimal, now_ms=NOW) == run(dr.DR4)


# ---- snapshot hash, tamper detection, masking ------------------------------------------------------------------------------------
def test_snapshot_hash_is_sha256_of_canonical_content():
    snap = dr.build_dr_drill_snapshot(fx(), now_ms=NOW)
    body = {k: v for k, v in snap.items() if k != "content_sha256"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()
    assert snap["content_sha256"] == hashlib.sha256(canonical).hexdigest()


def test_snapshot_tamper_is_detected():
    snap = dr.build_dr_drill_snapshot(fx(), now_ms=NOW)
    assert dr.verify_dr_drill_snapshot(snap)
    for mutate in (
        lambda s: s.__setitem__("now_ms", NOW + 1),
        lambda s: s["drills"][0]["checks"][0].__setitem__("observed", "false"),
        lambda s: s["drills"][2]["metrics"].__setitem__("pc_off_loss_protected_pct", "0.01"),
        lambda s: s.__setitem__("content_sha256", "0" * 64),
        lambda s: s.__setitem__("live_order_capable", True),
        lambda s: s.__setitem__("paper_shadow_only", False),
        lambda s: s.__setitem__("schema", "apex.dr_drill.v1"),
        lambda s: s["drills"][0].__setitem__("evidence", dr.BEHAVIOUR_EXERCISED),
        lambda s: s["behaviour_drills"][0].__setitem__("evidence", dr.CONFIG_SCORED),
        lambda s: s["behaviour_drills"].pop(),
        lambda s: s["code_under_test"].__setitem__("commit", "f" * 39),
        lambda s: s.pop("code_under_test"),
        lambda s: s.__setitem__("extra", 1),
        lambda s: s.pop("failed_drills"),
    ):
        copy_ = copy.deepcopy(snap)
        mutate(copy_)
        assert dr.verify_dr_drill_snapshot(copy_) is False


def test_snapshot_rejects_pass_forgery_even_with_recomputed_hash():
    bad = fx()
    bad[dr.DR2]["max_consecutive_reverts"] = 100
    snap = dr.build_dr_drill_snapshot(bad, now_ms=NOW)
    assert snap["failed_drills"] == [dr.DR2] and dr.verify_dr_drill_snapshot(snap)
    forged = copy.deepcopy(snap)
    forged["failed_drills"], forged["all_drills_passed"], forged["passed_count"] = [], True, 9
    body = {k: v for k, v in forged.items() if k != "content_sha256"}
    forged["content_sha256"] = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()
    assert dr.verify_dr_drill_snapshot(forged) is False


def test_snapshot_with_unmasked_address_is_rejected():
    snap = dr.build_dr_drill_snapshot(fx(), now_ms=NOW)
    snap["drills"][0]["detail"] = "0x" + "ab" * 20
    body = {k: v for k, v in snap.items() if k != "content_sha256"}
    snap["content_sha256"] = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()
    assert dr.verify_dr_drill_snapshot(snap) is False


def test_verify_handles_garbage():
    for junk in (None, [], "x", 1, {}, {"schema": dr.SCHEMA}):
        assert dr.verify_dr_drill_snapshot(junk) is False


def test_no_full_address_in_any_output():
    snap = dr.build_dr_drill_snapshot(fx(), now_ms=NOW)
    assert not ADDRESS.search(json.dumps(snap))
    assert dr._mask("x 0x" + "ab" * 20 + " y") == "x 0xabab..abab y"


def test_failed_drills_listed_in_fixed_order():
    data = fx()
    data[dr.DR8]["audit_passed"] = 5
    data[dr.DR3]["exch_stops"] = False
    snap = dr.build_dr_drill_snapshot(data, now_ms=NOW)
    assert snap["failed_drills"] == [dr.DR3, dr.DR8] and snap["passed_count"] == 7


# ---- CLI --------------------------------------------------------------------------------------------------------------------------
def cli(*args):
    env = dict(os.environ, PYTHONPATH=str(ROOT))
    return subprocess.run([sys.executable, "-X", "specialize=0", "-m", "apex.dr_drill_verifier", *args],
                          cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)


def test_cli_offline_sample_writes_verifiable_snapshot_atomically(tmp_path):
    out = tmp_path / "nested" / "dr_drill.json"
    done = cli("--offline-sample", "--out", str(out))
    assert done.returncode == 0, done.stderr
    snap = json.loads(out.read_text(encoding="utf-8"))
    assert snap["all_drills_passed"] is True and dr.verify_dr_drill_snapshot(snap)
    assert out.read_bytes().endswith(b"\n")
    assert [p.name for p in out.parent.iterdir()] == ["dr_drill.json"]       # no temp file left behind


def test_cli_replaces_existing_file_and_cleans_temp_on_failure(tmp_path, monkeypatch):
    out = tmp_path / "dr_drill.json"
    out.write_text("old", encoding="utf-8")
    assert cli("--offline-sample", "--out", str(out)).returncode == 0
    assert out.read_text(encoding="utf-8") != "old"

    def boom(fd):
        raise OSError("disk full")

    monkeypatch.setattr(dr.os, "fsync", boom)
    before = out.read_bytes()
    with pytest.raises(OSError):
        dr._write_snapshot(out, dr.build_dr_drill_snapshot(fx(), now_ms=NOW))
    assert out.read_bytes() == before and [p.name for p in tmp_path.iterdir()] == ["dr_drill.json"]


def test_cli_fixtures_file_failing_drill_exits_2_but_still_writes(tmp_path):
    data = fx()
    data[dr.DR4]["transfer_adjust"] = False
    fixtures, out = tmp_path / "fixtures.json", tmp_path / "out.json"
    fixtures.write_text(json.dumps(data), encoding="utf-8")
    done = cli("--fixtures", str(fixtures), "--now-ms", str(NOW), "--out", str(out))
    assert done.returncode == 2
    snap = json.loads(out.read_text(encoding="utf-8"))
    assert snap["failed_drills"] == [dr.DR4] and dr.verify_dr_drill_snapshot(snap)


def test_cli_requires_a_source_and_an_output(tmp_path):
    assert cli("--out", str(tmp_path / "x.json")).returncode != 0
    assert cli("--offline-sample").returncode != 0
    assert cli("--offline-sample", "--fixtures", "f.json", "--out", str(tmp_path / "x.json")).returncode != 0


# ---- R-043: evidence labels, empty lists, behaviour drills, the code under test ------------------------------------------------------
def test_every_result_says_what_it_proves(behaviour_report):
    snap = dr.build_dr_drill_snapshot(fx(), now_ms=NOW)
    assert {d["evidence"] for d in snap["drills"]} == {"CONFIG_SCORED"}
    assert {d["evidence"] for d in snap["behaviour_drills"]} == {"BEHAVIOUR_EXERCISED"}
    assert [d["drill_id"] for d in snap["behaviour_drills"]] == list(dr.BEHAVIOUR_IDS)
    assert {d["evidence"] for d in dr.run_drills({}, now_ms=NOW)} == {"CONFIG_SCORED"}          # failures are labelled too


def test_snapshot_records_the_code_under_test():
    snap = dr.build_dr_drill_snapshot(fx(), now_ms=NOW)
    code = snap["code_under_test"]
    head = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    assert code["commit"] == head
    assert "apex/live/mainnet.py" in code["files"] and "apex/carry_exec/live_runner.py" in code["files"]
    for rel, sha in code["files"].items():
        assert sha == hashlib.sha256((ROOT / rel).read_bytes()).hexdigest(), rel


def test_an_unknown_commit_fails_the_snapshot(behaviour_report):
    report = copy.deepcopy(behaviour_report)
    report["code_under_test"]["commit"] = "unknown"
    snap = dr.build_dr_drill_snapshot(fx(), now_ms=NOW, behaviour_report=report)
    assert snap["all_drills_passed"] is False and snap["failed_drills"] == [dr.CODE_UNPINNED] and dr.verify_dr_drill_snapshot(snap)


def test_a_drill_that_checks_nothing_fails(monkeypatch):
    """Old code: a drill with an empty check list scored PASS."""
    monkeypatch.setitem(dr._DRILLS, dr.DR1, lambda r: ([], {}))
    result = dr.evaluate_drill(dr.DR1, fx(dr.DR1), now_ms=NOW)
    assert result["passed"] is False and result["reasons"] == ["NO_CHECKS"]


def test_an_empty_observed_key_list_is_invalid():
    """Old code: DR8 with no observed payload keys passed zero_customer_order_fields vacuously."""
    assert run(dr.DR8, observed_payload_keys=[])["reasons"] == ["FIXTURE_INVALID"]


@pytest.mark.parametrize("section", ["drills", "behaviour_drills"])
def test_a_snapshot_whose_drill_has_an_empty_check_list_is_rejected(section):
    """Old code: a sealed snapshot whose drills claimed PASS with "checks": [] verified (a hand-written pass)."""
    snap = dr.build_dr_drill_snapshot(fx(), now_ms=NOW)
    snap[section][0]["checks"] = []
    assert dr.verify_dr_drill_snapshot(reseal(snap)) is False
    snap = dr.build_dr_drill_snapshot(fx(), now_ms=NOW)
    snap[section][0]["checks"][0]["ok"] = False                       # a failed check under a PASS
    assert dr.verify_dr_drill_snapshot(reseal(snap)) is False


def test_a_behaviour_report_must_hold_the_five_drills(behaviour_report):
    for bad in ({}, {"drills": [], "code_under_test": behaviour_report["code_under_test"]},
                {**behaviour_report, "drills": behaviour_report["drills"][:4]},
                {**behaviour_report, "drills": [{**d, "checks": []} for d in behaviour_report["drills"]]}):
        with pytest.raises(ValueError):
            dr.build_dr_drill_snapshot(fx(), now_ms=NOW, behaviour_report=bad)


def test_behaviour_drills_pass_on_this_checkout(behaviour_report):
    for d in behaviour_report["drills"]:
        assert d["passed"] is True and d["checks"] and d["evidence"] == "BEHAVIOUR_EXERCISED", (d["drill_id"], d["reasons"], d["detail"])


def test_behaviour_a_missing_or_unimportable_module_fails_the_drill(tmp_path, monkeypatch):
    assert bh.run_behaviour_drill(bh.E03, root=tmp_path)["reasons"] == ["MODULE_MISSING"]
    real = bh.importlib.import_module

    def broken(name, *a, **k):
        if name == "apex.carry_exec.live_runner":
            raise SyntaxError("broken")
        return real(name, *a, **k)
    monkeypatch.setattr(bh.importlib, "import_module", broken)
    result = bh.run_behaviour_drill(bh.R7)
    assert result["passed"] is False and result["reasons"] == ["MODULE_IMPORT_FAILED"] and "SyntaxError" in result["detail"]


def test_behaviour_a_drill_with_no_checks_fails(monkeypatch):
    monkeypatch.setitem(bh._DRILLS, bh.M1, lambda mods: [])
    assert bh.run_behaviour_drill(bh.M1)["reasons"] == ["NO_CHECKS"]


def test_behaviour_drills_catch_regressions_in_the_code_they_run(monkeypatch):
    """The drills exercise behaviour, not typed values: breaking the code under drill (here in memory) fails them."""
    from apex.carry_exec import live_runner as LR
    from apex.live import mainnet as M
    with monkeypatch.context() as mp:                                 # FLATTEN cancels the stops first again (pre-E03)
        real = M.switch_on
        mp.setattr(M, "switch_on", lambda key, cfg=None: False if key == "flatten_keeps_stops" else real(key, cfg))
        assert bh.run_behaviour_drill(bh.E03)["passed"] is False
    with monkeypatch.context() as mp:                                 # the loop ignores the phone's GLOBAL_HALT again (pre-R-002)
        mp.setattr(M, "halt_in_place", lambda: M._flag_present(M.HALT))
        result = bh.run_behaviour_drill(bh.M1)
        assert result["passed"] is False and all(r.startswith("global_halt_") for r in result["reasons"]), result["reasons"]
    with monkeypatch.context() as mp:                                 # a drift hold lets openings out again (pre-N-001)
        mp.setattr(LR.CarryLiveRunner, "clip_guard", lambda self, it: "")
        assert "hold_refuses_everything_that_adds_exposure" in bh.run_behaviour_drill(bh.R7)["reasons"]
    with monkeypatch.context() as mp:                                 # a full journal stops the runner again (pre-R6)
        mp.setattr(LR, "journal_fault", lambda e: False)
        assert bh.run_behaviour_drill(bh.R6)["passed"] is False


def test_behaviour_sandbox_leaves_the_process_as_it_found_it(tmp_path, monkeypatch):
    import builtins
    import socket

    from apex.carry_exec import gate
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APEX_HOST_ID", "outer-host")
    before = (builtins.open, socket.socket.connect, socket.create_connection, sys.stdout, gate.LIVE_ORDER_CAPABLE, gate.OWNER_ARMING_KEYS)
    with bh._Sandbox() as sb:
        assert Path.cwd() == sb.root and Path("state/mainnet/ARMED").resolve().is_relative_to(sb.root)
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", 9), timeout=1)
        with pytest.raises(OSError):
            socket.getaddrinfo("example.com", 443)
        assert os.environ["APEX_HOST_ID"] == bh._HOST
    for drill_id in (bh.E03, bh.R6):
        assert bh.run_behaviour_drill(drill_id)["passed"] is True
    after = (builtins.open, socket.socket.connect, socket.create_connection, sys.stdout, gate.LIVE_ORDER_CAPABLE, gate.OWNER_ARMING_KEYS)
    assert after == before and Path.cwd() == tmp_path and os.environ["APEX_HOST_ID"] == "outer-host"
    assert list(tmp_path.iterdir()) == [] and not sb.root.exists()                   # nothing written where the caller stands
    assert gate.LIVE_ORDER_CAPABLE is False and gate.OWNER_ARMING_KEYS == ()


def test_behaviour_drills_fail_with_mainnet_deleted_from_a_copy(tmp_path):
    """The audit's probe (ARM-3 p4): on a copy with apex/live/mainnet.py deleted the old drills scored 9/9 and exited 0. Now the three
    mainnet behaviour drills fail MODULE_MISSING, the snapshot is not passed, and the CLI exits 2."""
    copy_root = tmp_path / "broken"
    shutil.copytree(ROOT / "apex", copy_root / "apex",
                    ignore=lambda d, names: [n for n in names if n == "__pycache__" or (Path(d, n).is_file() and not n.endswith(".py"))])
    (copy_root / "apex" / "live" / "mainnet.py").unlink()
    fixtures, out = tmp_path / "fixtures.json", tmp_path / "dr_drill.json"
    fixtures.write_text(json.dumps(fx()), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"} | {"PYTHONPATH": str(copy_root)}
    done = subprocess.run([sys.executable, "-m", "apex.dr_drill_verifier", "--fixtures", str(fixtures), "--now-ms", str(NOW),
                           "--out", str(out)], cwd=copy_root, env=env, capture_output=True, text=True, timeout=300)
    assert done.returncode == 2, done.stdout + done.stderr
    snap = json.loads(out.read_text(encoding="utf-8"))
    assert dr.verify_dr_drill_snapshot(snap) and snap["all_drills_passed"] is False and snap["passed_count"] == 9
    by_id = {d["drill_id"]: d for d in snap["behaviour_drills"]}
    for drill_id in (bh.E03, bh.E04, bh.M1):
        assert by_id[drill_id]["reasons"] == ["MODULE_MISSING"] and drill_id in snap["failed_drills"]
    assert snap["code_under_test"]["files"]["apex/live/mainnet.py"] is None
    assert "config scored" in done.stdout and "behaviour exercised" in done.stdout

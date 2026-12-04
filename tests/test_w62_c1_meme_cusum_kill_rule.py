"""W62: the meme desk's module kill rule is a one-sided CUSUM with a one-day cooldown, calibrated for a documented false-kill rate.

The five-losses-in-a-row latch killed a module performing exactly at its 35 % win-rate design target with probability 0.995 over
100 snipes, and for the whole run. The CUSUM (apex/meme_desk/kill_rule.py) kills such a module in <= ~5 % of 100-trade runs, kills
a negative-edge module quickly, and lets a killed module trade again after one day. The daily loss cap is unchanged. Paper only.
"""
from __future__ import annotations

import statistics
from decimal import Decimal as D

import pytest

from apex.meme_desk import kill_rule as kr
from apex.meme_desk.shadow_runner import DeskLimits, replay
from tests.test_meme_shield_and_desk import loss_tape

WIN, LOSS = D("1.0"), D("-0.4")


def test_module_is_paper_only():
    assert kr.PAPER_SHADOW_ONLY is True and kr.LIVE_ORDER_CAPABLE is False


def test_the_registered_constants_and_design_target():
    assert kr.DEFAULT_RULE.k == D("0.22") and kr.DEFAULT_RULE.h == D("9.3") and kr.DEFAULT_RULE.cooldown_ms == 86_400_000
    e = kr.PROVISIONAL_DESIGN_TARGET
    # 35 % win at +1.0x stake, 65 % loss at -0.4x stake
    assert e.mean == D("0.35") * WIN + D("0.65") * LOSS == D("0.09")
    var = D("0.35") * WIN ** 2 + D("0.65") * LOSS ** 2 - e.mean ** 2
    assert abs(var.sqrt() - e.sd) < D("0.0001")
    # k is half the standardized shift from +0.09 to -0.20 a trade
    assert abs((e.mean - D("-0.20")) / e.sd / 2 - kr.DEFAULT_RULE.k) < D("0.005")


def test_the_old_latch_kills_a_good_module_almost_surely():
    assert kr.p_loss_run(100, 5, 0.65) > 0.99                      # 0.995: the reason for the change


def test_false_kill_rate_at_expectation_is_about_5_percent():
    rate, _ = kr.simulate(0.35, WIN, LOSS, paths=4000, seed=20261204)
    assert rate <= 0.065                                            # 4.7 % on 400,000 paths; 4,000 paths has sd ~0.35 %


def test_negative_edge_is_killed_quickly_and_zero_edge_more_often_than_a_good_module():
    good, _ = kr.simulate(0.35, WIN, LOSS, paths=2000, seed=1)
    zero, _ = kr.simulate(kr.p_win_for_mean(0.0), WIN, LOSS, paths=2000, seed=2)
    bad, firsts = kr.simulate(kr.p_win_for_mean(-0.2), WIN, LOSS, paths=2000, seed=3)
    worse, firsts_w = kr.simulate(kr.p_win_for_mean(-0.4), WIN, LOSS, paths=2000, seed=4)
    assert good < zero < bad
    assert bad >= 0.95 and statistics.median(firsts) <= 40          # -0.2 a trade: 99 %, median 35
    assert worse == 1.0 and statistics.median(firsts_w) <= 22       # -0.4 a trade: median 19
    assert kr.results_iter([LOSS] * 30) == 19                       # every trade a -0.4x loss


def test_a_win_lowers_the_statistic_and_it_never_goes_negative():
    s, alarm = kr.cusum_step(D(0), WIN, kr.PROVISIONAL_DESIGN_TARGET)
    assert s == 0 and not alarm
    s, _ = kr.cusum_step(D(0), LOSS, kr.PROVISIONAL_DESIGN_TARGET)
    s2, _ = kr.cusum_step(s, WIN, kr.PROVISIONAL_DESIGN_TARGET)
    assert s > 0 and s2 == 0


def test_monitor_is_per_module_and_cools_down_for_one_day():
    m = kr.ModuleMonitor({})
    t = 1_000_000
    for i in range(18):
        assert not m.record("M1", D("-0.08"), D("0.2"), t + i)    # -0.4x stake
    assert m.record("M1", D("-0.08"), D("0.2"), t + 18)             # the 19th loss alarms
    at = t + 18
    assert m.blocked("M1", at) and m.blocked("M1", at + kr.COOLDOWN_MS - 1) and not m.blocked("M1", at + kr.COOLDOWN_MS)
    assert not m.blocked("M7", at)                                  # other modules keep trading
    assert m.s["M1"] == 0 and m.alarms == {"M1": 1}                 # monitoring restarts after the cooldown
    assert not m.record("M2", D("0.05"), D("0"), at)                # nothing committed: not judged
    assert "M2" not in m.trades


def test_a_registered_expectation_replaces_the_design_target():
    tight = kr.ModuleExpectation(D("0.02"), D("0.10"))
    m = kr.ModuleMonitor({"M9": tight})
    assert m.expectation("M9") is tight and m.expectation("M1") is kr.PROVISIONAL_DESIGN_TARGET
    with pytest.raises(ValueError):
        kr.ModuleExpectation(D("0.1"), D("0"))
    with pytest.raises(ValueError):
        kr.cusum_step(D(0), D("NaN"), tight)


def test_the_runner_cools_a_losing_module_for_one_day_then_lets_it_trade():
    # each loss_tape trade closes at -0.5x stake: z = -0.884, +0.664 a loss, alarm on the 15th
    runner = replay(loss_tape([".5"] * 16), limits=DeskLimits(daily_loss_cap_sol=D(10)))
    assert len(runner.closed) == 15 and runner.killed                # the 16th entry is refused in the cooldown
    snap = runner.summary()["kill_rule"]
    assert snap["alarms"] == {"M1": 1} and snap["in_cooldown"] == ["M1"] and snap["rule"]["h"] == "9.3"
    until = snap["cooldown_until_ms"]["M1"]
    later = replay((*loss_tape([".5"] * 16), *loss_tape([".5"] * 2, until + 1_000)), limits=DeskLimits(daily_loss_cap_sol=D(10)))
    assert len(later.closed) == 17 and not later.killed              # a day later the module trades again


def test_the_kill_rule_is_part_of_the_run_identity():
    a = replay(loss_tape([".5"] * 2))
    b = replay(loss_tape([".5"] * 2), kill_rule=kr.CusumRule(D("0.22"), D("5")))
    assert a.prefix_sha256 != b.prefix_sha256
    assert replay(loss_tape([".5"] * 2)).prefix_sha256 == a.prefix_sha256

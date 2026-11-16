"""stack_dyn's governor (HL_EDGE section 77): cuts, admission, a bounded tilt, the carry step, and mainnet's approval wall."""
from __future__ import annotations

import contextlib
import json
import math

import numpy as np
import pandas as pd
import pytest

from apex.live import dynamic as D
from apex.live import stack_exec as se
from apex.live import stack_testnet as tn

DAY = pd.Timestamp("2026-12-16")                 # a Wednesday: the next day is the same week


def rec(days, mean, sd=0.002, seed=1, end=DAY - pd.Timedelta(days=1)):
    rng = np.random.default_rng(seed)
    idx = pd.date_range(end=end, periods=days, freq="D")
    return pd.Series(rng.normal(mean, sd, days), index=idx)


def none():
    return pd.Series(dtype=float)


def decide(recs=None, verd=None, prev=None, carry=None, turbo=None, day=DAY):
    return D.decide(prev or {}, day, recs or {}, verd or {}, carry if carry is not None else none(), turbo if turbo is not None else none())


def test_every_sleeve_starts_at_its_registered_share():
    out = decide()
    assert {k: v["share"] for k, v in out["sleeves"].items()} == D.START
    assert out["carry"]["mult"] == D.CARRY_START


def test_a_failed_verdict_or_a_ten_percent_fall_cuts_for_28_days():
    falling = pd.Series([-0.04, -0.04, -0.04], index=pd.date_range("2026-12-13", periods=3))
    out = decide({"bayes_band": falling}, {"trend": "FAILED"})
    for k in ("bayes_band", "trend"):
        assert out["sleeves"][k]["share"] == 0 and out["sleeves"][k]["cut_until"] == "2027-01-13"
    later = decide({"bayes_band": rec(40, 0.002)}, prev=out, day=DAY + pd.Timedelta(days=10))
    assert later["sleeves"]["bayes_band"]["share"] == 0 and "cut until" in later["sleeves"]["bayes_band"]["why"]
    back = decide({"bayes_band": rec(40, 0.002, end=DAY + pd.Timedelta(days=28))}, prev=later, day=DAY + pd.Timedelta(days=29))
    assert back["sleeves"]["bayes_band"]["share"] > 0                       # re-enters once the cut has run out


def test_a_zero_share_sleeve_is_admitted_only_on_a_full_strong_record():
    strong = rec(30, 0.003, 0.002)
    assert decide({"lab_super_volume": strong})["sleeves"]["lab_super_volume"]["share"] == D.ADMIT_SHARE
    assert decide({"lab_super_volume": rec(20, 0.003)})["sleeves"]["lab_super_volume"]["share"] == 0     # too few days
    assert decide({"lab_super_volume": rec(30, -0.001)})["sleeves"]["lab_super_volume"]["share"] == 0    # a loss


def test_the_tilt_is_bounded_and_moves_a_quarter_of_the_start_a_day():
    great = rec(40, 0.01, 0.001)                                            # Sharpe far above 2.5: the tilt hits its 1.5 bound
    one = decide({"trend": great})
    assert one["sleeves"]["trend"]["share"] == pytest.approx(1.25)          # a day's step only
    two = decide({"trend": great}, prev=one, day=DAY + pd.Timedelta(days=1))
    assert two["sleeves"]["trend"]["share"] == pytest.approx(1.5)
    three = decide({"trend": great}, prev=two, day=DAY + pd.Timedelta(days=2))
    assert three["sleeves"]["trend"]["share"] == pytest.approx(1.5)         # never past 1.5x its start
    poor = decide({"bayes_band": rec(40, -0.0005, 0.003)})                  # negative, under the 10 % cut
    assert poor["sleeves"]["bayes_band"]["share"] == pytest.approx(0.12 - 0.03)
    assert poor["sleeves"]["bayes_band"]["share"] >= 0.12 * D.TILT_LO


def test_the_carry_steps_once_a_week_on_turbo_against_core():
    good, weak = rec(14, 0.004, 0.001, seed=2), rec(14, 0.0001, 0.003, seed=3)
    first = decide(carry=weak, turbo=good)
    assert first["carry"]["mult"] == D.CARRY_START                           # no step on the first week
    same_week = decide(prev=first, carry=weak, turbo=good, day=DAY + pd.Timedelta(days=1))
    assert same_week["carry"]["mult"] == D.CARRY_START
    next_week = decide(prev=same_week, carry=weak, turbo=good, day=DAY + pd.Timedelta(days=7))
    assert next_week["carry"]["mult"] == D.CARRY_START + D.CARRY_STEP
    down = decide(prev=next_week, carry=good, turbo=weak, day=DAY + pd.Timedelta(days=14))
    assert down["carry"]["mult"] == D.CARRY_START
    floor = {"carry": {"mult": D.CARRY_MIN, "week": "2026-01-05"}}
    assert decide(prev=floor, carry=good, turbo=weak)["carry"]["mult"] == D.CARRY_MIN


def test_allocate_decides_once_a_day_and_keeps_a_history(tmp_path, monkeypatch):
    monkeypatch.setattr(D, "CARRY_RECORD", tmp_path / "none.parquet")
    monkeypatch.setattr(D, "TURBO_RECORD", tmp_path / "none.parquet")
    monkeypatch.setattr(D, "VERDICTS", ())
    a = D.allocate(DAY + pd.Timedelta(hours=3), state=tmp_path, records={})
    b = D.allocate(DAY + pd.Timedelta(hours=9), state=tmp_path, records={})
    assert a == b
    D.allocate(DAY + pd.Timedelta(days=1, hours=1), state=tmp_path, records={})
    assert len((tmp_path / "allocation_history.jsonl").read_text().splitlines()) == 2


def test_mainnet_takes_cuts_at_once_and_increases_only_on_approval(tmp_path):
    alloc = decide()
    approved = tmp_path / "approved.json"
    m = D.mainnet_shares(alloc, approved)
    assert all(v == 0 for v in m["sleeves"].values()) and m["carry"] == 0.0                 # nothing approved yet: nothing live, the carry included
    assert {p["sleeve"] for p in m["proposals"]} == {k for k, v in D.START.items() if v} | {"carry"}
    D.approve("trend", approved, alloc)
    assert D.mainnet_shares(alloc, approved)["sleeves"]["trend"] == 1.0
    D.approve("all", approved, alloc)
    m = D.mainnet_shares(alloc, approved)
    assert not m["proposals"] and m["carry"] == D.CARRY_START
    cut = json.loads(json.dumps(alloc))
    cut["sleeves"]["trend"]["share"] = 0.0
    assert D.mainnet_shares(cut, approved)["sleeves"]["trend"] == 0.0                       # a cut needs no approval
    with pytest.raises(KeyError):
        D.approve("nonsense", approved, alloc)


def test_extras_scale_each_sleeves_legs_by_its_share(monkeypatch):
    alloc = decide()
    monkeypatch.setattr(D, "allocate", lambda now=None, **k: alloc)
    monkeypatch.setattr(D, "sleeve_legs", lambda now, names: ({"trend": {"BTC": 0.5}, "bayes_band": {"BTC": 1.0, "ETH": -1.0}}, ["n"]))
    out, notes = D.dyn_extras(DAY)
    assert out == pytest.approx({"BTC": 0.5 + 0.12, "ETH": -0.12}) and notes == ["n"]


def test_the_throttle_follows_the_stacks_drawdown(tmp_path):
    (tmp_path / "risk.json").write_text(json.dumps({"peak": 10000.0, "day_start": 9000.0}))
    assert D.throttle(tmp_path) == pytest.approx(1 - 0.10 / 0.25)
    (tmp_path / "journal.jsonl").write_text(json.dumps({"equity": 9500.0}) + "\n")
    assert D.throttle(tmp_path) == pytest.approx(1 - 0.05 / 0.25)
    assert D.throttle(tmp_path / "missing") == 1.0


def test_stack_dyn_is_known_everywhere_and_scales_the_carry_leg(monkeypatch):
    a = se.runner_args("stack_dyn")
    assert a["state"] == se.STATE_DYN and a["extras"] is D.dyn_extras and a["carry_scale"] is D.carry_scale
    assert "stack_dyn" in tn.RUNNERS
    seen = {}
    monkeypatch.setattr(se, "run", lambda **kw: seen.update(kw) or {"status": "held"})
    monkeypatch.setattr(se, "SLEEVES_MAX", ())
    monkeypatch.setattr(se, "state_lock", contextlib.nullcontext)
    se.hourly(dyn=True, env={})
    assert seen["state"] == se.STATE_DYN


def test_a_levered_carry_gives_up_its_lever_before_any_sleeve_is_cut(monkeypatch):
    from apex.live import stack_exec as se
    monkeypatch.setattr(se, "margin_use", lambda t, modes=None: sum(abs(w) for w in t["binance_sleeve_perps"].values()))
    base = {"as_of": "x", "binance_sleeve_perps": {"BTC": 0.5}, "hype_sleeve": {"spot_HYPE": 1.0, "perp_HYPE": -1.0}}   # 2x carry: 1.0 gross after stack_targets' doubling
    extra = {"ETH": 0.3}
    order = ("carry",) + se.MAX_CUT_ORDER + ("carry",)
    # room for the sleeves and half the lever: only the carry moves, and not below 1x
    t, k = se.fit_margin(base, {}, extra, cap=1.0, order=order, floors={"carry": 0.5})
    assert k["extra"] == 1.0 and k["fade"] == 1.0 and k["carry"] == pytest.approx(0.7, abs=1e-6)
    # no room even at 1x: the carry stops at 1x, the sleeves are cut next, the carry last
    t, k = se.fit_margin(base, {}, extra, cap=0.6, order=order, floors={"carry": 0.5})
    assert k["carry"] == pytest.approx(0.5) and k["extra"] == pytest.approx(1 / 3, abs=1e-6)
    t, k = se.fit_margin(base, {}, extra, cap=0.4, order=order, floors={"carry": 0.5})
    assert k["extra"] == 0.0 and k["carry"] == pytest.approx(0.4, abs=1e-6)
    # without floors the old behaviour is unchanged
    t, k = se.fit_margin(base, {}, extra, cap=1.0, order=se.MAX_CUT_ORDER)
    assert k["extra"] < 1e-6 and k["carry"] == 1.0                   # stack_max's order: the sleeves go first

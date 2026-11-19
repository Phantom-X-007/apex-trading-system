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


def decide(recs=None, verd=None, prev=None, carry=None, turbo=None, day=DAY, ml_mult=None):
    return D.decide(prev or {}, day, recs or {}, verd or {}, carry if carry is not None else none(), turbo if turbo is not None else none(), ml_mult=ml_mult)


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


def test_one_lucky_trade_and_a_month_of_nothing_is_not_a_record():
    """lab_scalp_slayer and lab_super_volume, 2026-11-17: one winning day each, idle since. Such a record has a Sharpe of sqrt(365/28) = 3.6
    whatever the day made, no drawdown and a gain, so it met every old test of admission after 28 days."""
    idx = pd.date_range(end=DAY - pd.Timedelta(days=1), periods=30, freq="D")
    one = pd.Series(0.0, index=idx)
    one.iloc[2] = 0.00694
    st = D.stats(one)
    assert st["days"] == 30 and st["active"] == 1 and st["sharpe"] > 3 and st["total"] > 0 and st["dd"] == 0
    out = decide({"lab_scalp_slayer": one})["sleeves"]["lab_scalp_slayer"]
    assert out["share"] == 0 and "1 with a position" in out["why"]
    few = one.copy()
    few.iloc[5:13] = 0.002                                                    # nine active days: still one short
    assert decide({"lab_scalp_slayer": few})["sleeves"]["lab_scalp_slayer"]["share"] == 0
    few.iloc[13] = 0.002                                                      # ten
    assert decide({"lab_scalp_slayer": few})["sleeves"]["lab_scalp_slayer"]["share"] == D.ADMIT_SHARE
    held = decide({"bayes_band": one})["sleeves"]["bayes_band"]               # a sleeve already in the stack is not judged by this rule
    assert held["share"] > 0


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
    good, weak = rec(28, 0.004, 0.001, seed=2), rec(28, 0.0001, 0.003, seed=3)    # 28 scored days each: the lever may step (HL_EDGE 95)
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
    assert D.mainnet_shares(alloc, approved)["sleeves"]["trend"] == pytest.approx(D.combo_shares(alloc)[0]["trend"])
    D.approve("all", approved, alloc)
    m = D.mainnet_shares(alloc, approved)
    assert not m["proposals"] and m["carry"] == pytest.approx(D.combo_shares(alloc)[1])
    cut = json.loads(json.dumps(alloc))
    cut["sleeves"]["trend"]["share"] = 0.0
    assert D.mainnet_shares(cut, approved)["sleeves"]["trend"] == pytest.approx(0.5)        # a cut needs no approval: down to the fixed half
    assert D.mainnet_shares(cut, approved, combo=False)["sleeves"]["trend"] == 0.0          # all-dynamic: out
    with pytest.raises(KeyError):
        D.approve("nonsense", approved, alloc)


def test_extras_scale_each_sleeves_legs_by_its_share(monkeypatch):
    alloc = decide()
    monkeypatch.setattr(D, "allocate", lambda now=None, **k: alloc)
    monkeypatch.setattr(D, "sleeve_legs", lambda now, names, **k: ({"trend": {"BTC": 0.5}, "bayes_band": {"BTC": 1.0, "ETH": -1.0}}, ["n"]))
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


def test_confidence_shrinks_a_short_record_toward_its_prior():
    # a week of a superb record barely moves a failed rule (prior 0), and moves a passed one less than the raw Sharpe would
    a = decide({"superatr_stop_1h": rec(28, 0.01), "bayes_band": rec(28, 0.01)})["sleeves"]
    assert "confidence 24%" in a["superatr_stop_1h"]["why"]
    est_failed = float(a["superatr_stop_1h"]["why"].split("shrunk to ")[1].split(" ")[0])
    est_passed = float(a["bayes_band"]["why"].split("shrunk to ")[1].split(" ")[0])
    raw = a["bayes_band"]["sharpe"]
    assert est_failed < est_passed < raw
    # under 28 days nothing moves (2026-11-18: 7 days let 8-12 days of noise push shares to the cap)
    b = decide({"bayes_band": rec(20, 0.01)})["sleeves"]["bayes_band"]
    assert b["share"] == 0.12 and "starting share" in b["why"]
    # a long good record earns most of its tilt, still capped at 1.5x and 0.25 of the start a day
    c = decide({"bayes_band": rec(300, 0.004)}, prev={"sleeves": {"bayes_band": {"share": 0.12}}})["sleeves"]["bayes_band"]
    assert 0.12 < c["share"] <= 0.12 * 1.25 + 1e-9


def test_the_ml_allocator_waits_for_rows_then_suggests_bounded_shares():
    few = {"trend": rec(10, 0.001)}
    s, info = D.ml_suggest(few)
    assert s is None and "collecting" in info["status"]
    many = {n: rec(40, 0.001 * (i + 1), seed=i) for i, n in enumerate(["trend", "ml", "macro", "bayes_band"])}
    s, info = D.ml_suggest(many)
    assert info["status"] == "fitted" and set(s) == set(many)
    assert all(D.TILT_LO <= v <= D.TILT_HI for v in s.values())


def test_the_ml_allocator_switches_on_only_on_its_own_shadow_record():
    r = rec(80, 0.002)
    hist = [{"day": str(d.date()), "shares": {"trend": 1.0}, "ml": {"trend": 1.5}} for d in r.index[:-1]]
    shadow = D.ml_shadow(hist, {"trend": r})
    assert len(shadow) == 79 and shadow.sum() == pytest.approx(0.5 * r.iloc[1:].sum())
    on, why = D.ml_switch(shadow)
    assert on and ": on" in why
    assert not D.ml_switch(shadow.iloc[:30])[0]                  # too short
    assert not D.ml_switch(-shadow)[0]                           # a loss never switches it on
    a = decide({"trend": rec(30, 0.0)}, ml_mult={"trend": 1.4})
    assert "ML allocator" in a["sleeves"]["trend"]["why"]


def test_combo_is_half_fixed_and_half_governed_and_mainnet_follows_it(tmp_path):
    alloc = decide(verd={"superatr_stop_1h": "FAILED"})                    # cut by the dynamic half
    alloc["sleeves"]["trend"]["share"] = 1.4
    sl, carry = D.combo_shares(alloc)
    assert sl["superatr_stop_1h"] == pytest.approx(0.06)                   # the fixed half keeps it
    assert sl["trend"] == pytest.approx(1.2) and sl["lab_super_volume"] == 0.0
    assert carry == pytest.approx(0.5 + 0.5 * alloc["carry"]["mult"])
    approved = tmp_path / "a.json"
    D.approve("all", approved, alloc)
    m = D.mainnet_shares(alloc, approved)
    assert m["sleeves"]["trend"] == pytest.approx(1.2) and m["carry"] == pytest.approx(carry) and not m["proposals"]


def test_stack_combo_is_known_everywhere():
    assert "stack_combo" in tn.RUNNERS
    a = se.runner_args("stack_combo")
    assert a["extras"] is D.combo_extras and a["carry_scale"] is D.combo_carry and a["state"] == se.STATE_COMBO


def test_the_owner_switches_and_confirm_mode():
    good = rec(40, 0.004)                                                   # earns admission: 28+ days, Sharpe >= 1, a gain, small drawdown
    auto = decide({"lab_super_volume": good})["sleeves"]["lab_super_volume"]
    assert auto["share"] == D.ADMIT_SHARE
    held = decide({"lab_super_volume": good}, ml_mult=None)
    conf = D.decide({}, DAY, {"lab_super_volume": good}, {}, none(), none(), confirm=True)["sleeves"]["lab_super_volume"]
    assert conf["share"] == 0.0 and conf["why"].startswith("READY")
    out = D.decide({}, DAY, {}, {}, none(), none(), over={"trend": "out"})["sleeves"]["trend"]
    assert out["share"] == 0.0 and out["override"] == "out"
    inn = D.decide({}, DAY, {}, {}, none(), none(), over={"lab_scalp_slayer": "in"})["sleeves"]["lab_scalp_slayer"]
    assert inn["share"] == D.ADMIT_SHARE and "owner" in inn["why"]
    # a risk cut beats the owner's switch-in
    cut = D.decide({}, DAY, {}, {"trend": "FAILED"}, none(), none(), over={"trend": "in"})["sleeves"]["trend"]
    assert cut["share"] == 0.0 and cut["why"].startswith("cut")


def test_mode_and_switch_files_redecide_today(tmp_path, monkeypatch):
    monkeypatch.setattr(D, "MODE", tmp_path / "mode.json")
    monkeypatch.setattr(D, "OVERRIDES", tmp_path / "over.json")
    monkeypatch.setattr(D, "STATE", tmp_path)
    (tmp_path / "allocation.json").write_text(json.dumps({"day": "2026-12-16", "sleeves": {}}))
    D.set_mode("confirm", path=tmp_path / "mode.json")
    assert D.mode(tmp_path / "mode.json") == "confirm"
    with pytest.raises(ValueError):
        D.set_mode("yolo", path=tmp_path / "mode.json")
    D.set_override("trend", "out", path=tmp_path / "over.json")
    assert D.overrides(tmp_path / "over.json") == {"trend": "out"}
    D.set_override("trend", None, path=tmp_path / "over.json")
    assert D.overrides(tmp_path / "over.json") == {}
    with pytest.raises(KeyError):
        D.set_override("nope", "in", path=tmp_path / "over.json")



def test_a_share_tilted_on_a_short_record_glides_back_to_its_start():
    # 2026-11-18: bayes_band had reached 0.18 (the 1.5x cap) on 8 days. Under 28 days it returns to 0.12, a quarter of the start a day
    prev = {"sleeves": {"bayes_band": {"share": 0.18}, "trend": {"share": 1.259}}}
    s = decide({"bayes_band": rec(9, 0.01), "trend": rec(11, 0.01)}, prev=prev)["sleeves"]
    assert s["bayes_band"]["share"] == pytest.approx(0.15) and "gliding back from 0.180" in s["bayes_band"]["why"]
    assert s["trend"]["share"] == pytest.approx(1.009) and "starting share: 11 of 28 days" in s["trend"]["why"]
    s2 = decide({"bayes_band": rec(10, 0.01)}, prev={"sleeves": {"bayes_band": {"share": 0.15}}})["sleeves"]["bayes_band"]
    assert s2["share"] == pytest.approx(0.12)

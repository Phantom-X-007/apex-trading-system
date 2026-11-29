"""The weekend fade's size ramp (owner decision 2026-11-28, docs/APEX_MASTER_STRATEGY.md 14C item 3): step 1 at 25 % of scored size from
Sunday 2026-11-29, the pre-registered step-up and step-down gates, step 0 on any unreadable record, and the limits that still act on the fade."""
import json
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest

from apex.desk import execution as dx
from apex.live import hl_core_exec as hx
from apex.live import stack_exec as s

H = pd.Timedelta(hours=1)
START = pd.Timestamp(s.FADE_RAMP_START_SUNDAY)
ENTRY = START + 20 * H + pd.Timedelta(minutes=6)
BASE = {"as_of": "2026-11-28", "capital": 0, "binance_sleeve_perps": {"BTC": 0.1, "ETH": -0.1}, "hype_sleeve": {"spot_HYPE": 0.33333, "perp_HYPE": -0.33333}}
MIDS = {"HYPE": 50.0, "BTC": 100.0, "ETH": 10.0, "xyz:AAA": 103.0, "xyz:BBB": 104.0, "xyz:CCC": 105.0, "xyz:SP500": 50.0}   # every leg up: all shorts


@pytest.fixture(autouse=True)
def _no_venue_meta(monkeypatch, tmp_path):
    for k in ("APEX_STACK_TESTNET", "HL_TESTNET_ADDRESS", "HL_TESTNET_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(s, "margin_modes", lambda *a, **k: {})
    monkeypatch.setattr(s, "usdc_rates", lambda *a, **k: {"supply": 0.03, "borrow": 0.05})
    monkeypatch.setattr(s, "LOCK", tmp_path / ".lock")


def recs(vals, start=START):
    return [{"sunday": str((start + pd.Timedelta(weeks=i)).date()), "pnl": v} for i, v in enumerate(vals)]


def stats(vals):
    return s._ramp_stats(s._ramp_records(recs(vals)))


def write(state, d):
    state.mkdir(parents=True, exist_ok=True)
    (state / s.FADE_RAMP).write_text(d if isinstance(d, str) else json.dumps(d), encoding="utf-8")


def world(sun):
    idx = pd.date_range(sun - pd.Timedelta(days=90), sun - pd.Timedelta(days=2), freq="D")
    c = ["xyz:AAA", "xyz:BBB", "xyz:CCC"]
    P = pd.DataFrame(100.0 * np.exp(np.random.default_rng(5).normal(0, 0.01, (len(idx), 3)).cumsum(axis=0)), index=idx, columns=c)
    return {"P": P, "Q": pd.DataFrame(5e7, index=idx, columns=c), "growth": pd.Series({n: True for n in c}),
            "H4": pd.DataFrame(100.0, index=pd.date_range(idx[0], sun - 28 * H, freq="4h"), columns=c)}


def gross(legs):
    return sum(abs(w) for w in legs.values())


# ------------------------------------------------------------------------------------------------ the owner's numbers and the start
def test_the_constants_are_the_owners_ramp():
    assert s.FADE_RAMP_STEPS == (0.07, 0.25, 0.50, 1.00) and s.FADE_RAMP_DEFAULT_STEP == 1 and START.dayofweek == 6
    assert (s.FADE_RAMP_STEP2_MIN_WEEKENDS, s.FADE_RAMP_STEP3_MIN_WEEKENDS) == (6, 12)
    assert (s.FADE_RAMP_BAD_WEEKEND_LIMIT, s.FADE_RAMP_MAX_DD, s.FADE_RAMP_MIN_SHARPE) == (Decimal("-0.02"), Decimal("0.10"), Decimal("0.5"))
    assert s.EMERGENCY_RATE == 0.004 and (s.NET_CRYPTO_CAP, s.NET_XYZ_CAP) == (0.10, 0.10) and s.FADE_RAMP_STEPS[1] * s.FADE_STRESS_MOVE <= s.FADE_STRESS_LOSS


@pytest.mark.parametrize("now", [ENTRY, START + 28 * H - pd.Timedelta(minutes=1), ENTRY + pd.Timedelta(weeks=5)])
def test_a_fresh_state_is_step_1_on_and_after_the_start(tmp_path, now):
    step, k, why = s.fade_ramp_scale(tmp_path, now)
    assert (step, k) == (1, 0.25) and "owner's start" in why and s.fade_ramped(now)


def test_before_the_start_the_ramp_is_not_applied(tmp_path):
    before = ENTRY - pd.Timedelta(weeks=1)
    assert s.fade_ramp_scale(tmp_path, before)[:2] == (0, 0.07) and not s.fade_ramped(before)


# ------------------------------------------------------------------------------------------------ step 1 -> 2
@pytest.mark.parametrize("vals, want", [
    ([0.01] * 6, 2),                                           # the gate, at exactly 6 weekends
    ([0.01] * 5, 1),                                           # 5 is not enough
    ([0.01, -0.01, 0.01, -0.01, 0.0, 0.0], 1),                 # cumulative exactly 0 is not > 0
    ([0.005, -0.01, 0.002, 0.001, -0.004, 0.0], 1),            # cumulative below 0
    ([0.03, -0.0201, 0.01, 0.01, 0.01, 0.01], 1),              # one weekend below -2 %
    ([0.01, -0.02, 0.01, 0.01, 0.01, 0.01], 2),                # exactly -2 % is not below it
    ([0.01] * 7, 2),
])
def test_step_1_to_2(vals, want):
    assert s.evaluate_fade_ramp_step(1, recs(vals))[0] == want


# ------------------------------------------------------------------------------------------------ step 2 -> 3
LOW = [0.019, -0.018] * 6                                      # total > 0, drawdown under 10 %, Sharpe about 0.2
DEEP = [0.019] + [-0.019] * 6 + [0.08, 0.08, 0.019, 0.019, 0.019]     # Sharpe > 0.5, total > 0, recovered, but went 10.9 % under its peak


def test_the_series_are_what_the_gates_need():
    sh, tot, dd, now = stats(LOW)
    assert sh <= s.FADE_RAMP_MIN_SHARPE and tot > 0 and dd < s.FADE_RAMP_MAX_DD
    sh, tot, dd, now = stats(DEEP)
    assert sh > s.FADE_RAMP_MIN_SHARPE and tot > 0 and dd >= s.FADE_RAMP_MAX_DD and now <= s.FADE_RAMP_MAX_DD
    sh, tot, dd, now = stats([-0.10])
    assert dd == now == Decimal("0.1")                                                     # exact: no float drift at the 10 % boundary


@pytest.mark.parametrize("vals, want", [
    ([0.01] * 12, 3),                                          # the gate, at exactly 12 weekends
    ([0.01] * 11, 2),
    (LOW, 2),                                                  # Sharpe not above 0.5
    ([0.01] * 5 + [-0.019, 0.0, -0.015, 0.0, -0.019, 0.0, 0.0], 2),     # total below 0
    (DEEP, 2),                                                 # drawdown 10 % or more on the record
])
def test_step_2_to_3(vals, want):
    assert s.evaluate_fade_ramp_step(2, recs(vals))[0] == want


# ------------------------------------------------------------------------------------------------ step 3 holds on the last 12 weekends
@pytest.mark.parametrize("vals, want", [
    ([0.01] * 12, 3),
    ([-0.019, 0.0, -0.019] + [0.01] * 12, 3),                  # an old poor stretch outside the window does not count
    ([0.01] * 3 + LOW, 2),                                     # window Sharpe not above 0.5
    ([0.01] * 3 + DEEP, 2),                                    # window drawdown 10 % or more
])
def test_step_3_holds_on_a_rolling_12_weekend_window(vals, want):
    assert s.evaluate_fade_ramp_step(3, recs(vals))[0] == want


# ------------------------------------------------------------------------------------------------ step down, from every step
@pytest.mark.parametrize("step, want", [(3, 2), (2, 1), (1, 0), (0, 0)])
@pytest.mark.parametrize("vals", [[0.01, -0.021, -0.021], [-0.019] * 6])         # two in a row below -2 %; drawdown past 10 %
def test_a_step_down_from_every_step(step, want, vals):
    assert s.evaluate_fade_ramp_step(step, recs(vals))[0] == want


@pytest.mark.parametrize("vals", [[-0.021, 0.0, -0.021], [-0.02, -0.02], [-0.10]])  # not in a row; exactly -2 %; exactly 10 % drawdown
def test_no_step_down_short_of_the_limits(vals):
    assert s.evaluate_fade_ramp_step(2, recs(vals))[0] == 2


def test_step_0_stays_at_0():
    assert s.evaluate_fade_ramp_step(0, recs([0.01] * 20))[0] == 0


# ------------------------------------------------------------------------------------------------ fail closed
@pytest.mark.parametrize("step", [4, -1, True, 1.0, "1", None])
def test_an_invalid_current_step_is_step_0(step):
    assert s.evaluate_fade_ramp_step(step, recs([0.01] * 6))[0] == 0


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf"), "abc", "NaN", True, None, [0.01], 1.5, -1.01])
def test_an_unreadable_pnl_is_step_0(bad):
    assert s.evaluate_fade_ramp_step(3, recs([0.01] * 11 + [bad]))[0] == 0


@pytest.mark.parametrize("rec", [{"pnl": 0.01}, {"sunday": "2026-11-29"}, {"sunday": "2026-11-30", "pnl": 0.01},
                                 {"sunday": "2026-11-29 05:00", "pnl": 0.01}, {"sunday": "nope", "pnl": 0.01}, "2026-11-29"])
def test_a_malformed_weekend_is_step_0(rec):
    assert s.evaluate_fade_ramp_step(2, recs([0.01] * 3) + [rec])[0] == 0


@pytest.mark.parametrize("body", [
    "{ damaged", "", "[]", "{}", '{"max_step": 1}', '{"weekends": {}}', '{"weekends": null}', '{"weekends": [{"sunday": "2026-11-29", "pnl": NaN}]}',
    '{"weekends": [{"sunday": "2026-11-29", "pnl": Infinity}]}', '{"weekends": [{"sunday": "2026-11-29", "pnl": 0.01}, {"sunday": "2026-11-29", "pnl": 0.01}]}',
    '{"weekends": [{"sunday": "2027-08", "pnl": 0.01}]}', '{"weekends": [{"sunday": "2026-11-29T00:00:00", "pnl": 0.01}]}',
    '{"weekends": [{"sunday": 20261129, "pnl": 0.01}]}', '{"weekends": [{"sunday": "2026-11-29", "pnl": 0.01, "traded": "yes"}]}',
    '{"weekends": [], "max_step": 4}', '{"weekends": [], "max_step": -1}', '{"weekends": [], "max_step": "3"}', '{"weekends": [], "max_step": 1.0}',
    '{"weekends": [], "max_step": true}', '{"weekends": [], "max_step": null}',
])
def test_an_unreadable_ramp_file_is_step_0(tmp_path, body):
    write(tmp_path, body)
    assert s.fade_ramp_scale(tmp_path, ENTRY + pd.Timedelta(weeks=1))[:2] == (0, 0.07)


def test_a_damaged_file_never_falls_back_to_its_backup(tmp_path):
    hx._save(tmp_path / s.FADE_RAMP, {"weekends": recs([0.01] * 12)})        # the durable writer keeps a .bak of the good version
    assert s.fade_ramp_scale(tmp_path, ENTRY + pd.Timedelta(weeks=20))[0] == 3 and (tmp_path / (s.FADE_RAMP + ".bak")).exists()
    (tmp_path / s.FADE_RAMP).write_text("\x00" * 40, encoding="utf-8")       # torn by a power cut
    assert s.fade_ramp_scale(tmp_path, ENTRY + pd.Timedelta(weeks=20))[:2] == (0, 0.07)


# ------------------------------------------------------------------------------------------------ the record, replayed
def test_the_record_is_replayed_one_weekend_at_a_time_and_only_weekends_before_this_one_count(tmp_path):
    write(tmp_path, {"weekends": list(reversed(recs([0.01] * 6)))})          # the file's order does not matter
    assert s.fade_ramp_scale(tmp_path, ENTRY + pd.Timedelta(weeks=5))[:2] == (1, 0.25)      # the sixth weekend is this one: not yet counted
    assert s.fade_ramp_scale(tmp_path, ENTRY + pd.Timedelta(weeks=6))[:2] == (2, 0.50)
    write(tmp_path, {"weekends": recs([0.01] * 24)})
    assert s.fade_ramp_scale(tmp_path, ENTRY + pd.Timedelta(weeks=11))[0] == 2              # one step a weekend: 2 at the 6th, 3 not before the 12th
    assert s.fade_ramp_scale(tmp_path, ENTRY + pd.Timedelta(weeks=12))[:2] == (3, 1.00)


def test_a_replayed_step_down_holds_and_step_0_is_sticky(tmp_path):
    write(tmp_path, {"weekends": recs([0.01] * 6 + [-0.021, -0.021] + [0.01] * 10)})
    assert s.fade_ramp_scale(tmp_path, ENTRY + pd.Timedelta(weeks=8))[0] == 1               # 2 at the 6th, back to 1 at the 8th
    assert s.fade_ramp_scale(tmp_path, ENTRY + pd.Timedelta(weeks=18))[0] == 1              # its two bad weekends keep the 1 -> 2 gate shut
    write(tmp_path, {"weekends": recs([-0.021, -0.021] + [0.01] * 20)})
    assert s.fade_ramp_scale(tmp_path, ENTRY + pd.Timedelta(weeks=22))[0] == 0


def test_weekends_before_the_start_are_not_forward_weekends(tmp_path):
    write(tmp_path, {"weekends": recs([-0.05, -0.05], start=START - pd.Timedelta(weeks=2))})
    assert s.fade_ramp_scale(tmp_path, ENTRY)[:2] == (1, 0.25)


@pytest.mark.parametrize("cap, want", [(0, 0), (1, 1), (2, 2), (3, 2)])
def test_max_step_only_ever_holds_the_ramp_lower(tmp_path, cap, want):
    write(tmp_path, {"weekends": recs([0.01] * 6), "max_step": cap})
    assert s.fade_ramp_scale(tmp_path, ENTRY + pd.Timedelta(weeks=6))[0] == want


# ------------------------------------------------------------------------------------------------ the fade's entry size
@pytest.mark.parametrize("ramp, step, k", [(None, 1, 0.25), ("{ damaged", 0, 0.07), ({"weekends": recs([0.01] * 6)}, 2, 0.50)])
def test_the_entry_is_sized_at_the_ramps_share_of_scored_size(tmp_path, ramp, step, k):
    now = ENTRY + pd.Timedelta(weeks=6 if step == 2 else 0)
    sun = s.weekend_of(now)[0]
    if ramp is not None:
        write(tmp_path, ramp)
    legs, why = s.fade_targets(tmp_path, now, dict(MIDS), lambda n: world(sun))
    saved = json.loads((tmp_path / "fade_legs.json").read_text(encoding="utf-8"))
    assert set(legs) == {"xyz:AAA", "xyz:BBB", "xyz:CCC"} and all(w < 0 for w in legs.values()) and gross(legs) == pytest.approx(k, abs=1e-4)
    assert (saved["ramp_step"], saved["ramp_scale"], saved["entry_scale"], saved["stress_scale"], saved["sized"]) == (step, k, k, 0.2667, False)
    assert saved["sunday"] == str(sun.date()) and f"ramp step {step}" in why


def test_before_the_start_the_entry_keeps_the_prior_stress_size(tmp_path):
    now = ENTRY - pd.Timedelta(weeks=1)
    legs, why = s.fade_targets(tmp_path, now, dict(MIDS), lambda n: world(s.weekend_of(now)[0]))
    saved = json.loads((tmp_path / "fade_legs.json").read_text(encoding="utf-8"))
    assert gross(legs) == pytest.approx(s.FADE_STRESS_LOSS / s.FADE_STRESS_MOVE, abs=1e-4) and "ramp_step" not in saved and why == ""


# ------------------------------------------------------------------------------------------------ the runner: net caps, margin, lock, limits
class Setup:
    def __init__(self, path, sun):
        self.path, self.mids, self.rate, self.sun, self.patch = path, dict(MIDS), 0.0, sun, None
        self.targets = path / "targets.json"
        path.mkdir(parents=True, exist_ok=True)
        self.targets.write_text(json.dumps({**BASE, "as_of": str((sun - pd.Timedelta(days=1)).date())}), encoding="utf-8")

    def go(self, now, **k):
        v = s.FundedPaperVenue(self.path, lambda: self.mids, lambda: {c: self.rate for c in self.mids}, now)
        if self.patch is not None:                                                    # a venue that refuses or excludes, for one pass
            self.patch(v)
        k.setdefault("loader", lambda n: world(self.sun))
        return s.run(self.path, now, built=(v, hx.PaperSpot(self.path)), targets_path=self.targets, **k), v

    def fade(self):
        q = json.loads((self.path / "paper_venue.json").read_text(encoding="utf-8"))["qty"]
        return {c: n * self.mids[c] / 10_000 for c, n in q.items() if c in ("xyz:AAA", "xyz:BBB", "xyz:CCC")}


def maxed(tmp_path, sun, capped=True):
    u, want = Setup(tmp_path, sun), {"BTC": 0.05, "xyz:SP500": -0.3}
    ex = lambda now: (dict(want), [])
    kw = dict(extras=ex, limits=s.LIMITS_MAX, cut_order=s.MAX_CUT_ORDER, **({"net_cap": (s.NET_CRYPTO_CAP, s.NET_XYZ_CAP)} if capped else {}))
    u.go(sun + 1 * H, **kw)
    return u, want, kw


def test_the_registered_net_cap_still_binds_a_ramped_entry(tmp_path):
    """Review of PR 292: the 0.10 net builder cap binds every fresh entry. A one-way fade at its full 25 % in a net-capped runner needs the
    owner's sign-off on a revised NET_XYZ_CAP; the ramp alone never breaches it."""
    u, want, kw = maxed(tmp_path, START)
    u.go(ENTRY, **kw)
    legs, run = u.fade(), json.loads((tmp_path / "last_run.json").read_text(encoding="utf-8"))
    q = json.loads((tmp_path / "paper_venue.json").read_text(encoding="utf-8"))["qty"]
    net = sum(legs.values()) + q.get("xyz:SP500", 0.0) * MIDS["xyz:SP500"] / 10_000
    assert legs and abs(net) <= s.NET_XYZ_CAP + 1e-3 and gross(legs) < 0.25 and run["net_cap"]["xyz"] < 1.0
    saved = json.loads((tmp_path / "fade_legs.json").read_text(encoding="utf-8"))
    assert (saved["ramp_step"], saved["ramp_scale"]) == (1, 0.25) and gross(saved["entry_targets"]) == pytest.approx(0.25, abs=1e-4)
    assert s.fade_sized(tmp_path, START + 23 * H)


def test_an_uncapped_runner_reaches_the_full_25_pct(tmp_path):
    u, want, kw = maxed(tmp_path, START, capped=False)
    u.go(ENTRY, **kw)
    assert gross(u.fade()) == pytest.approx(0.25, rel=0.02) and json.loads((tmp_path / "last_run.json").read_text(encoding="utf-8"))["margin_fit"]["fade"] == 1.0


def test_before_the_start_the_net_cap_still_cuts_the_fade(tmp_path):
    sun = START - pd.Timedelta(weeks=1)
    u, want, kw = maxed(tmp_path, sun)
    u.go(sun + 20 * H + pd.Timedelta(minutes=6), **kw)
    assert abs(sum(u.fade().values())) <= s.NET_XYZ_CAP + 1e-3                                         # the prior sizing, unchanged


def test_the_fixed_size_holds_to_the_exit_and_the_margin_fit_still_cuts_the_entry(tmp_path):
    u, want, kw = maxed(tmp_path, START)
    u.go(ENTRY, **kw)
    held = u.fade()
    want["xyz:SP500"] = 3.0                                                                            # a sleeve that would need the fade's margin
    u.go(START + 23 * H, **kw)
    assert u.fade() == pytest.approx(held)                                                             # fade_sized: nothing resizes it mid-weekend
    v, w2, kw2 = maxed(tmp_path / "tight", START, capped=False)
    v.go(ENTRY, **{**kw2, "margin_target": 0.05})
    fit = json.loads((tmp_path / "tight" / "last_run.json").read_text(encoding="utf-8"))["margin_fit"]["fade"]
    assert fit < 1.0 and gross(v.fade()) == pytest.approx(0.25 * fit, rel=0.05)


def test_the_emergency_exit_and_the_drawdown_kill_still_close_a_ramped_fade(tmp_path):
    u, want, kw = maxed(tmp_path, START)
    u.go(ENTRY, **kw)
    assert set(u.fade()) == {"xyz:AAA", "xyz:BBB", "xyz:CCC"}
    r, _ = u.go(ENTRY + pd.Timedelta(minutes=20), limits_only=True, rates={"xyz:AAA": -0.02}, **kw)    # AAA is short, and shorts pay a negative rate
    assert r["trigger"].startswith(s.EMERGENCY_PREFIX) and "xyz:AAA" not in u.fade()
    p = tmp_path / "paper_venue.json"
    j = json.loads(p.read_text(encoding="utf-8"))
    j["equity"] -= 0.30 * 10_000
    p.write_text(json.dumps(j), encoding="utf-8")
    u.go(START + 23 * H, **kw)
    assert hx._load(tmp_path / "risk.json").get("tripped") and u.fade() == {}


# ================================================================================================ review of PR 292: the six findings
def _halted_step3_entry(path):
    """A step-3 entry (12 good weekends on record) that a HALT held: sized at 100 % of scored size, nothing open."""
    sun = START + pd.Timedelta(weeks=12)
    u = Setup(path, sun)
    write(path, {"weekends": recs([0.01] * 12)})
    u.go(sun + 1 * H)
    (path / "HALT").write_text("owner", encoding="utf-8")
    r, _ = u.go(sun + 20 * H + pd.Timedelta(minutes=6))
    saved = json.loads((path / "fade_legs.json").read_text(encoding="utf-8"))
    assert r["status"] == "held" and u.fade() == {} and saved["sized"] and saved["entry_scale"] == 1.0 and saved["committed"] is False
    (path / "HALT").unlink()
    return u, sun


def test_2_a_halted_unfilled_entry_is_sized_again_and_a_ramp_record_damaged_since_is_step_0(tmp_path):
    u, sun = _halted_step3_entry(tmp_path)
    write(tmp_path, "{ damaged")                                                      # HALT -> the record is damaged -> HALT lifted, in the window
    assert not s.fade_sized(tmp_path, sun + 21 * H)                                   # sized, never committed: not locked
    u.go(sun + 21 * H + pd.Timedelta(minutes=6))
    saved = json.loads((tmp_path / "fade_legs.json").read_text(encoding="utf-8"))
    assert gross(u.fade()) == pytest.approx(0.07, rel=0.02) and saved["ramp_step"] == 0 and saved["sized"] and saved["committed"] is True
    assert s.fade_sized(tmp_path, sun + 23 * H)                                       # traded, so locked to the exit


def test_2_a_halted_entry_reopens_at_no_more_than_the_share_it_was_set_at(tmp_path):
    u, sun = _halted_step3_entry(tmp_path)
    u.go(sun + 21 * H + pd.Timedelta(minutes=6))                                      # the record still says step 3
    assert gross(u.fade()) == pytest.approx(1.0, rel=0.02)
    u2, sun2 = _halted_step3_entry(tmp_path / "b")
    write(tmp_path / "b", {"weekends": recs([0.01] * 12), "max_step": 1})             # lowered since: the entry comes down with it
    u2.go(sun2 + 21 * H + pd.Timedelta(minutes=6))
    assert gross(u2.fade()) == pytest.approx(0.25, rel=0.02)


def test_2_the_lock_is_the_commit_past_the_window_too_and_before_the_ramp_nothing_changes(tmp_path):
    now = ENTRY + pd.Timedelta(weeks=1)
    sun = s.weekend_of(now)[0]
    s.fade_targets(tmp_path, now, dict(MIDS), lambda n: world(sun))
    s.fix_fade(tmp_path, now, {"xyz:AAA": -0.08, "xyz:BBB": -0.08})
    assert not s.fade_sized(tmp_path, now) and not s.fade_sized(tmp_path, now + 3 * H)
    legs, why = s.fade_targets(tmp_path, now + 3 * H, dict(MIDS), lambda n: world(sun), {"xyz:AAA"})    # a sleeve's AAA is not a fill
    assert legs == {} and "never committed" in why                                    # past the window: not entered, open legs are exits
    s.commit_fade(tmp_path, now)
    assert s.fade_sized(tmp_path, now) and s.fade_sized(tmp_path, now + 3 * H)
    before = ENTRY - pd.Timedelta(weeks=1)
    s.fade_targets(tmp_path / "p", before, dict(MIDS), lambda n: world(s.weekend_of(before)[0]))
    s.fix_fade(tmp_path / "p", before, {"xyz:AAA": -0.08})
    saved = json.loads((tmp_path / "p" / "fade_legs.json").read_text(encoding="utf-8"))
    assert s.fade_sized(tmp_path / "p", before) and "committed" not in saved          # weekends before the ramp: as before


def test_3_the_file_is_read_with_exact_decimals(tmp_path):
    two = lambda v: '{"weekends": [{"sunday": "2026-11-29", "pnl": %s}, {"sunday": "2026-12-06", "pnl": %s}]}' % (v, v)
    write(tmp_path, two("-0.020000000000000001"))
    assert s.fade_ramp_scale(tmp_path, ENTRY + pd.Timedelta(weeks=2))[0] == 0        # as floats both would be -0.02 exactly: no step down
    write(tmp_path, two("-0.02"))
    assert s.fade_ramp_scale(tmp_path, ENTRY + pd.Timedelta(weeks=2))[0] == 1
    write(tmp_path, '{"weekends": [{"sunday": "2026-11-29", "pnl": -0.100000000000000001}]}')
    assert s.fade_ramp_scale(tmp_path, ENTRY + pd.Timedelta(weeks=1))[0] == 0        # a drawdown just past 10 %
    write(tmp_path, '{"weekends": [{"sunday": "2026-11-29", "pnl": -0.1}]}')
    assert s.fade_ramp_scale(tmp_path, ENTRY + pd.Timedelta(weeks=1))[0] == 1
    assert stats([Decimal("-0.100000000000000001")])[3] == Decimal("0.100000000000000001")


def test_3_a_record_gone_while_its_backup_is_not_is_step_0(tmp_path):
    hx._save(tmp_path / s.FADE_RAMP, {"weekends": recs([0.01] * 3)})
    (tmp_path / s.FADE_RAMP).unlink()
    assert s.fade_ramp_scale(tmp_path, ENTRY + pd.Timedelta(weeks=3))[:2] == (0, 0.07)


def test_4_max_step_holds_at_every_move_so_a_demotion_counts_from_the_step_run(tmp_path):
    write(tmp_path, {"weekends": recs([0.01] * 6 + [-0.021, -0.021]), "max_step": 1})
    assert s.fade_ramp_scale(tmp_path, ENTRY + pd.Timedelta(weeks=6))[0] == 1
    assert s.fade_ramp_scale(tmp_path, ENTRY + pd.Timedelta(weeks=8))[:2] == (0, 0.07)   # 1 -> 0, never a virtual 2 -> 1
    write(tmp_path, {"weekends": recs([0.01] * 6 + [-0.021, -0.021])})
    assert s.fade_ramp_scale(tmp_path, ENTRY + pd.Timedelta(weeks=8))[0] == 1             # without the hold: 2 -> 1


def test_5_step_3_does_not_ping_pong_back_on_the_lifetime_record(tmp_path):
    write(tmp_path, {"weekends": recs([0.03] * 12 + [-0.001] * 15)})
    got = {w: s.fade_ramp_scale(tmp_path, ENTRY + pd.Timedelta(weeks=w))[0] for w in range(11, 28)}
    assert got[11] == 2 and got[12] == 3 and got[23] == 3 and got[24] == 2
    assert all(got[w] == 2 for w in range(24, 28))                                       # the lifetime bar still passes; the last 12 do not


def _no_trade(vals):
    return [{"sunday": r["sunday"], "pnl": 0, "traded": False} if r["pnl"] is None else r for r in recs(vals)]


@pytest.mark.parametrize("vals, step, want", [
    ([0.01, None, 0.01, None, 0.01, 0.01, None, 0.01], 1, 1),    # 5 traded weekends among 8: not yet
    ([0.01, None, 0.01, None, 0.01, 0.01, None, 0.01, 0.01], 1, 2),
    ([-0.021, None, -0.021], 2, 1),                               # two traded weekends in a row, a weekend without a trade between
    ([0.01] * 11 + [None], 2, 2),                                 # 11 traded: the window is of traded weekends
])
def test_6_a_weekend_without_a_trade_counts_for_nothing(vals, step, want):
    assert s.evaluate_fade_ramp_step(step, _no_trade(vals))[0] == want


def test_6_a_weekend_without_a_trade_moves_nothing_after_a_step_down(tmp_path):
    write(tmp_path, {"weekends": _no_trade([0.01] * 6 + [-0.021, -0.021, None])})
    assert s.fade_ramp_scale(tmp_path, ENTRY + pd.Timedelta(weeks=9))[0] == 1             # 2, then 1; not 0 again on the same two weekends


@pytest.mark.parametrize("rec", [{"pnl": 0.01, "traded": False}, {"pnl": 0, "traded": 1}, {"pnl": 0, "traded": None}])
def test_6_a_bad_traded_flag_is_step_0(rec):
    assert s.evaluate_fade_ramp_step(1, recs([0.01] * 5) + [{"sunday": "2027-01-03", **rec}])[0] == 0


def test_6_the_forward_record_is_fade_forwards_own():
    from apex import fade_forward as ff
    from tests.test_fade_forward import world as ff_world
    assert ff.FORWARD_FROM == START
    d = ff_world()
    d["Q"].loc["2027-01-01":"2027-02-28"] = 1e5                                          # thin weeks: weekends that trade nothing
    before = pd.Timestamp("2027-06-27")
    book = ff.run_book(d, ff.weekend, ff.FORWARD_FROM)
    ref = [{"sunday": str((m - pd.Timedelta(days=1)).date()), "pnl": float(v), "traded": bool(book["traded"][m])}
           for m, v in book["weekly"].items() if m - pd.Timedelta(days=1) < before]
    got = s.fade_forward_record(d, before)
    assert got == ref and len(got) > 20 and any(not r["traded"] for r in got) and any(r["traded"] for r in got)
    assert not any(pd.Timestamp(r["sunday"]) >= before for r in got)


def test_6_with_no_ramp_file_the_forward_record_demotes_on_its_own(tmp_path, monkeypatch):
    now = ENTRY + pd.Timedelta(weeks=2)
    sun = s.weekend_of(now)[0]
    seen = []
    monkeypatch.setattr(s, "fade_forward_record", lambda d, before: seen.append(before) or recs([-0.021, -0.021]))
    legs, why = s.fade_targets(tmp_path, now, dict(MIDS), lambda n: world(sun))
    saved = json.loads((tmp_path / "fade_legs.json").read_text(encoding="utf-8"))
    assert seen == [sun] and saved["ramp_step"] == 0 and gross(legs) == pytest.approx(0.07, abs=1e-4) and "forward record" in why

    def broken():
        raise KeyError("H")                                                              # the bar store cannot give the record
    assert s.fade_ramp_scale(tmp_path / "x", now, forward=broken)[:2] == (0, 0.07)


# ================================================================================================ final review of PR 292: three blockers
def _xyz_net(u):
    q = json.loads((u.path / "paper_venue.json").read_text(encoding="utf-8"))["qty"]
    return sum(n * u.mids[c] / 10_000 for c, n in q.items() if c.startswith("xyz:"))


@pytest.mark.parametrize("sleeve", [0.95, -0.2])       # a sleeve long against the fade's AAA short; a sleeve short on the fade's own side
def test_b1_a_halted_entry_never_turns_fixed_on_a_sleeves_position_in_its_market(tmp_path, sleeve):
    sun = START + pd.Timedelta(weeks=12)
    u, want = Setup(tmp_path, sun), {"xyz:AAA": sleeve}
    kw = dict(extras=lambda now: (dict(want), []), limits=s.LIMITS_MAX, cut_order=s.MAX_CUT_ORDER, net_cap=(s.NET_CRYPTO_CAP, s.NET_XYZ_CAP))
    write(tmp_path, {"weekends": recs([0.01] * 12)})                                      # step 3
    u.go(sun + 1 * H, **kw)
    q = json.loads((tmp_path / "paper_venue.json").read_text(encoding="utf-8"))["qty"]
    assert q["xyz:AAA"] * sleeve > 0                                                     # the sleeve holds AAA
    (tmp_path / "HALT").write_text("owner", encoding="utf-8")
    r, _ = u.go(sun + 20 * H + pd.Timedelta(minutes=6), **kw)
    assert r["status"] == "held" and json.loads((tmp_path / "fade_legs.json").read_text(encoding="utf-8"))["committed"] is False
    write(tmp_path, "{ damaged")                                                          # the ramp record is damaged, the sleeve goes, HALT lifts
    want.clear()
    (tmp_path / "HALT").unlink()
    u.go(sun + 21 * H + pd.Timedelta(minutes=6), **kw)
    saved = json.loads((tmp_path / "fade_legs.json").read_text(encoding="utf-8"))
    assert abs(_xyz_net(u)) <= s.NET_XYZ_CAP + 1e-3 and saved["ramp_step"] == 0 and gross(u.fade()) <= 0.07 + 1e-3
    assert saved["committed"] is True


def test_b1_a_limit_pass_takes_no_leg_of_an_uncommitted_entry_from_a_sleeves_position(tmp_path):
    sun = START + pd.Timedelta(weeks=12)
    u, want = Setup(tmp_path, sun), {"xyz:AAA": 0.05}
    kw = dict(extras=lambda now: (dict(want), []), limits=s.LIMITS_MAX, cut_order=s.MAX_CUT_ORDER)
    write(tmp_path, {"weekends": recs([0.01] * 12)})
    u.go(sun + 1 * H, **kw)
    (tmp_path / "HALT").write_text("owner", encoding="utf-8")
    u.go(sun + 20 * H + pd.Timedelta(minutes=6), **kw)
    v = s.FundedPaperVenue(tmp_path, lambda: u.mids, lambda: {c: 0.0 for c in u.mids}, sun + 20 * H + pd.Timedelta(minutes=30))
    out = s.limit_fade(tmp_path, sun + 20 * H + pd.Timedelta(minutes=30), v, 10_000.0, {})
    assert out["xyz:AAA"] == pytest.approx(v.account()[1]["xyz:AAA"] * u.mids["xyz:AAA"] / 10_000)     # as it stands, not the fade's size


def _losing_world(bad=(START, START + pd.Timedelta(weeks=1)), still=()):
    """fade_forward's test world, every market up 5 % into the entry and 5 % more to the exit on the weekends `bad` (a fade loses about 5 %
    each), and not moving at all on the weekends `still` (complete bars, no leg)."""
    from tests.test_fade_forward import world as ff_world
    d = ff_world()
    C = d["H4"]
    for sun in bad:
        C.loc[sun + 16 * H] = C.loc[sun - 28 * H] * 1.05
        C.loc[sun + 24 * H] = C.loc[sun + 16 * H] * 1.05
    for sun in still:
        C.loc[sun + 16 * H] = C.loc[sun - 28 * H]
    return d


def test_b2_two_losing_weekends_demote_and_a_missing_exit_bar_never_undoes_it(tmp_path):
    now, sun = ENTRY + pd.Timedelta(weeks=2), START + pd.Timedelta(weeks=2)
    d = _losing_world()
    got = s.fade_forward_record(d, sun)
    assert [r["traded"] for r in got] == [True, True] and all(r["pnl"] < -0.04 for r in got)
    assert s.fade_ramp_scale(tmp_path, now, forward=lambda: s.fade_forward_record(d, sun))[:2] == (0, 0.07)
    d["H4"] = d["H4"].drop(START + pd.Timedelta(weeks=1) + 24 * H)                        # the second weekend's exit bar is gone
    with pytest.raises(ValueError, match="not complete"):
        s.fade_forward_record(d, sun)
    step, k, why = s.fade_ramp_scale(tmp_path, now, forward=lambda: s.fade_forward_record(d, sun))
    assert (step, k) == (0, 0.07) and "unreadable" in why                                  # never step 1 on the first weekend alone


def test_b2_a_liquid_market_without_its_exit_bar_is_an_incomplete_weekend():
    d = _losing_world()
    d["H4"].loc[START + pd.Timedelta(weeks=1) + 24 * H, "xyz:NVDA"] = np.nan              # bars before and after, none at the exit
    with pytest.raises(ValueError, match="no bar for xyz:NVDA"):
        s.fade_forward_record(d, START + pd.Timedelta(weeks=2))


def test_b2_a_complete_weekend_with_no_leg_is_still_a_weekend_without_a_trade(tmp_path):
    d = _losing_world(bad=(START,), still=(START + pd.Timedelta(weeks=1),))
    got = s.fade_forward_record(d, START + pd.Timedelta(weeks=2))
    assert [r["traded"] for r in got] == [True, False] and got[1]["pnl"] == 0.0
    assert s.fade_ramp_scale(tmp_path, ENTRY + pd.Timedelta(weeks=2), forward=lambda: got)[0] == 1     # one bad weekend, then nothing


@pytest.mark.parametrize("body", [
    '{"weekends": [], "max_step": 0, "max_step": 3}',
    '{"weekends": [{"sunday": "2026-11-29", "pnl": -0.05, "pnl": 0.01}]}',
    '{"weekends": [{"sunday": "2026-11-29", "pnl": 0.01}], "weekends": []}',
])
def test_b3_a_key_given_twice_is_step_0(tmp_path, body):
    write(tmp_path, body)
    assert s.fade_ramp_scale(tmp_path, ENTRY + pd.Timedelta(weeks=1))[:2] == (0, 0.07)


@pytest.mark.parametrize("v", ["1.00000000000000000000000000001", "-1.00000000000000000000000000001", "0.0100000000000000000000000000001"])
def test_b3_a_pnl_past_one_or_past_28_digits_is_step_0(tmp_path, v):
    write(tmp_path, '{"weekends": [{"sunday": "2026-11-29", "pnl": %s}]}' % v)
    assert s.fade_ramp_scale(tmp_path, ENTRY + pd.Timedelta(weeks=1))[:2] == (0, 0.07)
    assert s.evaluate_fade_ramp_step(1, [{"sunday": "2026-11-29", "pnl": Decimal(v)}])[0] == 0


def test_b3_the_bound_never_rounds_whatever_the_callers_precision():
    from decimal import localcontext
    with localcontext() as ctx:
        ctx.prec = 6                                                                      # abs() would round 1.000001 to 1.00000 here
        assert s.evaluate_fade_ramp_step(1, [{"sunday": "2026-11-29", "pnl": Decimal("1.000001")}])[0] == 0
        assert s.evaluate_fade_ramp_step(1, [{"sunday": "2026-11-29", "pnl": Decimal("0.999999")}])[0] == 1


# ================================================================================================ last review of PR 292: three fail-open defects
SUN3 = START + pd.Timedelta(weeks=12)                                                    # a step-3 weekend (12 good weekends on record)
IN3, LATER3 = SUN3 + 20 * H + pd.Timedelta(minutes=6), SUN3 + 21 * H + pd.Timedelta(minutes=6)


def _step3_book(path, sleeve=0.95, capped=True):
    """A step-3 record and a sleeve long in xyz:AAA, against the fade's AAA short (the offset that lets a large fade pass the cap)."""
    u, want = Setup(path, SUN3), {"xyz:AAA": sleeve}
    kw = dict(extras=lambda now: (dict(want), []), limits=s.LIMITS_MAX, cut_order=s.MAX_CUT_ORDER,
              **({"net_cap": (s.NET_CRYPTO_CAP, s.NET_XYZ_CAP)} if capped else {}))
    write(path, {"weekends": recs([0.01] * 12)})
    u.go(SUN3 + 1 * H, **kw)
    return u, want, kw


def _damaged_then_cleared(u, want, kw, path):
    """The ramp record is damaged and the sleeve goes; the next pass inside the window must be step 0 inside the net cap."""
    write(path, "{ damaged")
    want.clear()
    u.patch = None
    u.go(LATER3, **kw)
    saved = json.loads((path / "fade_legs.json").read_text(encoding="utf-8"))
    assert abs(_xyz_net(u)) <= s.NET_XYZ_CAP + 1e-3 and saved["ramp_step"] == 0 and gross(u.fade()) <= 0.07 + 1e-3


def test_d1_a_ramped_entry_is_uncommitted_from_the_moment_it_is_saved(tmp_path):
    s.fade_targets(tmp_path, ENTRY, dict(MIDS), lambda n: world(START))
    saved = json.loads((tmp_path / "fade_legs.json").read_text(encoding="utf-8"))
    assert saved["committed"] is False and not saved["sized"] and s._fade_uncommitted(saved, ENTRY)
    assert s._fade_uncommitted({**saved, "committed": None}, ENTRY) and s._fade_uncommitted({k: v for k, v in saved.items() if k != "committed"}, ENTRY)
    assert not s._fade_uncommitted({**saved, "committed": True}, ENTRY) and not s._fade_uncommitted({"sunday": "x", "targets": {}}, ENTRY)


def test_d1a_a_sleeve_fault_at_entry_then_a_damaged_record_is_step_0_inside_the_cap(tmp_path):
    u, want, kw = _step3_book(tmp_path)
    good = kw["extras"]
    kw["extras"] = lambda now: (_ for _ in ()).throw(OSError("sleeve file locked"))       # the entry pass faults: fix_fade never runs
    r, _ = u.go(IN3, **kw)
    assert r["status"] == "error" and json.loads((tmp_path / "fade_legs.json").read_text(encoding="utf-8"))["committed"] is False
    kw["extras"] = good
    _damaged_then_cleared(u, want, kw, tmp_path)


def test_d1b_a_reductions_only_entry_then_a_limit_pass_takes_no_fade_leg(tmp_path):
    u, want, kw = _step3_book(tmp_path, sleeve=0.05)
    u.go(IN3, only_reduce_target=True, **kw)
    saved = json.loads((tmp_path / "fade_legs.json").read_text(encoding="utf-8"))
    assert saved["committed"] is False and not s.fade_sized(tmp_path, IN3)
    t = IN3 + pd.Timedelta(minutes=20)
    v = s.FundedPaperVenue(tmp_path, lambda: u.mids, lambda: {c: 0.0 for c in u.mids}, t)
    out = s.limit_fade(tmp_path, t, v, 10_000.0, {})
    assert out["xyz:AAA"] == pytest.approx(v.account()[1]["xyz:AAA"] * u.mids["xyz:AAA"] / 10_000)     # the sleeve's, as it stands
    assert u.go(t, limits_only=True, **kw)[0]["status"] == "watched"


def test_d1c_past_the_window_an_uncommitted_entry_is_not_entered_on_a_sleeves_market(tmp_path):
    u, want, kw = _step3_book(tmp_path, sleeve=0.05)
    good = kw["extras"]
    kw["extras"] = lambda now: (_ for _ in ()).throw(OSError("sleeve file locked"))
    u.go(IN3, **kw)
    kw["extras"] = good
    want.clear()
    r, _ = u.go(SUN3 + 23 * H, **kw)                                                    # 23:00: past the window
    assert u.fade() == {} and abs(_xyz_net(u)) <= 1e-9 and "never committed" in " ".join(r.get("notes", []))


def _o(coin, side=-1, reduce_only=False):
    return {"coin": coin, "side": side, "reduce_only": reduce_only}


OK = {"ok": True, "filled_qty": 2.0}


@pytest.mark.parametrize("rec, want", [
    ({"approved": True, "status": "traded", "orders": [_o("xyz:AAA")], "fills": [OK]}, True),
    ({"approved": True, "status": "traded", "orders": [_o("xyz:AAA"), _o("xyz:BBB")],
      "fills": [OK, {"ok": False, "error": s.VENUE_SKIP + ": $3"}]}, True),                    # one opened, one under the minimum
    ({"approved": True, "status": "traded", "gate": {"error": "RuntimeError: x"}, "orders": [_o("xyz:AAA")], "fills": [OK]}, False),
    ({"approved": True, "status": "traded", "orders": [_o("xyz:AAA")], "fills": [{"ok": False, "error": "venue refused: margin"}]}, False),
    ({"approved": True, "status": "traded", "orders": [_o("xyz:AAA"), _o("xyz:BBB")],
      "fills": [OK, {"ok": False, "error": "unconfirmed fill: reconcile before retry"}]}, False),
    ({"approved": True, "status": "traded", "orders": [_o("xyz:AAA")], "fills": [{"ok": False, "error": s.NOT_OPENABLE}]}, False),
    ({"approved": True, "status": "traded", "orders": [], "fills": [], "skipped": {"xyz:AAA": s.NOT_OPENABLE}}, False),
    ({"approved": True, "status": "traded", "orders": [_o("xyz:AAA")], "fills": [{"ok": True, "filled_qty": None}]}, False),
    ({"approved": True, "status": "traded", "orders": [_o("xyz:AAA")], "fills": [{"ok": True, "filled_qty": 0.0}]}, False),
    ({"approved": True, "status": "traded", "orders": [_o("xyz:AAA")], "fills": [{"ok": True, "filled_qty": float("nan")}]}, False),
    ({"approved": True, "status": "traded", "orders": [_o("BTC")], "fills": [OK]}, False),
    ({"approved": True, "status": "traded", "orders": [_o("xyz:AAA")], "fills": []}, False),
    ({"approved": False, "status": "held", "orders": [], "fills": []}, False),
    ({"approved": True, "status": "flattened", "orders": [_o("xyz:AAA")], "fills": [OK]}, False),
    # the last review: a sleeve's trade in a fade market is not the fade's
    ({"approved": True, "status": "traded", "orders": [_o("xyz:AAA", -1, True)], "fills": [OK]}, False),      # a sleeve long trimmed (reduce only)
    ({"approved": True, "status": "traded", "orders": [_o("xyz:AAA", +1, False)], "fills": [OK]}, False),     # a sleeve long added against a short leg
    ({"approved": True, "status": "traded", "orders": [_o("xyz:AAA", -1, True), _o("xyz:BBB", -1, False)],
      "fills": [OK, {"ok": False, "error": dx.MARGIN_SKIP}]}, False),                                      # the close filled, the opening skipped
    ({"approved": True, "status": "traded", "orders": [{"coin": "xyz:AAA", "side": True, "reduce_only": False}], "fills": [OK]}, False),
    ({"approved": True, "status": "traded", "orders": [{"coin": "xyz:AAA", "side": -1}], "fills": [OK]}, False),   # reduce_only not stated
])
def test_d2_what_commits_an_entry(rec, want):
    assert s.fade_entry_traded(rec, {"xyz:AAA": -0.3, "xyz:BBB": -0.2}) is want


def test_d2_a_long_leg_commits_on_a_buy():
    rec = {"approved": True, "status": "traded", "orders": [_o("xyz:AAA", +1, False)], "fills": [OK]}
    assert s.fade_entry_traded(rec, {"xyz:AAA": 0.3}) and not s.fade_entry_traded(rec, {"xyz:AAA": float("nan")})


def _gate_fault(monkeypatch):
    from apex.live import order_gate
    def broken(self, *a, **k):
        raise RuntimeError("gate state unreadable")
    monkeypatch.setattr(order_gate.OrderGate, "check", broken)


def _no_builder(v):
    v.openable = lambda: [c for c in v.mids() if not c.startswith("xyz:")]


def _refuse_builder(v):
    from apex.desk.execution import Fill
    real = v.submit
    v.submit = lambda o: Fill(o.coin, False, error="venue refused: builder dex halted") if o.coin.startswith("xyz:") else real(o)


@pytest.mark.parametrize("mode", ["gate_error", "not_openable", "refused"])
def test_d2_an_entry_whose_cycle_opened_no_fade_leg_is_not_committed(tmp_path, monkeypatch, mode):
    u, want, kw = _step3_book(tmp_path)
    with monkeypatch.context() as m:                                                    # the fault lasts for the entry pass only
        if mode == "gate_error":
            _gate_fault(m)
        else:
            u.patch = _no_builder if mode == "not_openable" else _refuse_builder
        r, _ = u.go(IN3, **kw)
    saved = json.loads((tmp_path / "fade_legs.json").read_text(encoding="utf-8"))
    assert r["approved"] and r["status"] == "traded" and saved["committed"] is False
    assert not set(u.fade()) - {"xyz:AAA"}                                              # no fade leg opened (AAA is the sleeve's long)
    _damaged_then_cleared(u, want, kw, tmp_path)


def _soft_day_loss(m):
    """The order gate past its soft day-loss line: reductions only, the openings blocked (no gate error)."""
    from apex.live import order_gate
    real = order_gate.OrderGate.check

    def soft(self, orders, *a, **k):
        allowed, blocked, g = real(self, orders, *a, **k)
        return [o for o in allowed if o.reduce_only], {**blocked, **{o.coin: "day loss soft: reductions only" for o in allowed if not o.reduce_only}}, g
    m.setattr(order_gate.OrderGate, "check", soft)


def _margin_skip_openings(v):
    real = v.submit
    v.submit = lambda o: dx.Fill(o.coin, False, error=dx.MARGIN_SKIP + ": no margin") if o.coin.startswith("xyz:") and not o.reduce_only else real(o)


@pytest.mark.parametrize("mode", ["not_openable", "day_loss_soft", "margin_skip"])
def test_d4_a_sleeves_trim_in_a_fade_market_never_commits_the_entry(tmp_path, monkeypatch, mode):
    """The last review: a sleeve long in xyz:AAA is trimmed (reduce only) while every fade opening is blocked. That fill is the sleeve's."""
    u, want, kw = _step3_book(tmp_path, sleeve=0.5)                                       # held +0.10 after the net cap
    want["xyz:AAA"] = 0.6                                                                 # at entry the sleeve and the fade net to a smaller long
    with monkeypatch.context() as m:
        if mode == "day_loss_soft":
            _soft_day_loss(m)
        else:
            u.patch = _no_builder if mode == "not_openable" else _margin_skip_openings
        r, _ = u.go(IN3, **kw)
    pairs = [(o["coin"], o["reduce_only"], f["ok"]) for o, f in zip(r["orders"], r["fills"])]
    assert ("xyz:AAA", True, True) in pairs and r["approved"] and r["status"] == "traded"           # the trim filled
    assert not {c for c, ro, ok in pairs if ok and not ro and c.startswith("xyz:")}                 # no fade opening did
    assert json.loads((tmp_path / "fade_legs.json").read_text(encoding="utf-8"))["committed"] is False
    _damaged_then_cleared(u, want, kw, tmp_path)


def test_d2_a_clean_entry_still_commits(tmp_path):
    u, want, kw = _step3_book(tmp_path)
    u.go(IN3, **kw)
    assert json.loads((tmp_path / "fade_legs.json").read_text(encoding="utf-8"))["committed"] is True and u.fade()


def test_d3_completeness_is_read_on_the_builder_markets_own_bars(tmp_path):
    sun = START + pd.Timedelta(weeks=2)
    d = _losing_world()
    gone = d["H4"].index > START + pd.Timedelta(weeks=1) + 16 * H                          # xyz: stops after weekend 2's entry; io:AAPL goes on
    d["H4"].loc[gone, [c for c in d["H4"].columns if c.startswith("xyz:")]] = np.nan
    assert d["H4"]["io:AAPL"].notna().iloc[-1]
    with pytest.raises(ValueError, match="not complete"):
        s.fade_forward_record(d, sun)
    assert s.fade_ramp_scale(tmp_path, ENTRY + pd.Timedelta(weeks=2), forward=lambda: s.fade_forward_record(d, sun))[:2] == (0, 0.07)


def test_d3_no_builder_market_at_all_is_step_0_once_there_is_a_weekend_to_count():
    d = _losing_world()
    d["H4"] = d["H4"][["io:AAPL"]]
    with pytest.raises(ValueError, match="no builder market"):
        s.fade_forward_record(d, START + pd.Timedelta(weeks=2))
    assert s.fade_forward_record(d, START) == []                                         # the first weekend has nothing to count yet


def test_d3_an_unreadable_builder_file_is_step_0_and_another_dexs_is_not():
    d = _losing_world()
    d["unreadable"] = ["data/hl/xyz/h4/io_AAPL.parquet"]
    assert len(s.fade_forward_record(d, START + pd.Timedelta(weeks=2))) == 2
    d["unreadable"] = ["data/hl/xyz/h4/xyz_NVDA.parquet"]
    with pytest.raises(ValueError, match="unreadable"):
        s.fade_forward_record(d, START + pd.Timedelta(weeks=2))

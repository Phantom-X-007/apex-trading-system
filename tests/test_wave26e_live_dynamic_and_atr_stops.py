"""Wave 26-E (Lane B): the opt-in tight admission bar and regime throttle in apex/live/dynamic.py, and the opt-in 4x ATR(20) exchange-stop
distance in apex/live/exch_stops.py. Every default is the rule as it was; each new path is selected only explicitly. No network."""
from __future__ import annotations

import hashlib
import json
import math
from decimal import Decimal

import ccxt
import numpy as np
import pandas as pd
import pytest

from apex.live import dynamic as D
from apex.live import exch_stops as xs
from tests.test_exch_stops import FakeHL, V

DAY = pd.Timestamp("2026-12-16")
NOW = pd.Timestamp("2026-11-17 12:25")
ON = {"exch_stops": True, "exch_stop_pct": 0.20}


@pytest.fixture(autouse=True)
def here(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    def boom(*a, **k):
        raise AssertionError("a test tried to use the network")
    monkeypatch.setattr(ccxt.hyperliquid, "fetch", boom)
    monkeypatch.setattr("requests.post", boom)
    monkeypatch.setattr("requests.Session.request", boom)
    return tmp_path


def rec(days, mean, sd=0.002, seed=1, end=DAY - pd.Timedelta(days=1)):
    rng = np.random.default_rng(seed)
    return pd.Series(rng.normal(mean, sd, days), index=pd.date_range(end=end, periods=days, freq="D"))


def none():
    return pd.Series(dtype=float)


def legacy_admits(r: pd.Series) -> bool:
    """dynamic.decide's legacy bar, as it stands (Audit S07's baseline)."""
    st = D.stats(r)
    return (st["days"] >= D.MIN_DAYS and st["active"] >= D.ADMIT_ACTIVE and st["sharpe"] >= D.ADMIT_SHARPE and st["total"] > 0
            and st["dd"] < D.ADMIT_DD)


# ------------------------------------------------------------------------------------------------ the tight admission bar
def test_the_tight_bar_holds_the_offline_calibrators_registered_thresholds():
    from apex import stack_admission_calibrator as cal
    from apex.trials import REGISTRY_TRIALS
    c = cal.TightAdmissionConfig()
    assert (D.TIGHT_MIN_OBS, D.TIGHT_MIN_ACTIVE, D.TIGHT_MIN_COVERAGE) == (c.min_obs, c.min_active_obs, c.min_coverage_ratio)
    assert (D.TIGHT_MIN_SHARPE, D.TIGHT_MIN_T, D.TIGHT_MAX_DD, c.min_dsr, c.min_total_return) == (c.min_sharpe, c.min_t_stat, c.max_drawdown,
                                                                                                    Decimal("0.50"), Decimal("0"))
    assert c.n_trials == REGISTRY_TRIALS == 320 and c.max_stale_days == D.STALE_DAYS
    assert abs(D.TIGHT_SR0_DAILY - Decimal(repr(cal.expected_max_sharpe_per_period()))) < Decimal("1e-15")


def test_the_tight_bar_agrees_with_the_offline_calibrator_record_by_record():
    from apex import stack_admission_calibrator as cal
    rng = np.random.default_rng(20261129)
    seen = {True: 0, False: 0}
    for i in range(120):
        n = (90, 180, 365)[i % 3]
        sr_ann, vol = (0.0, 1.5, 3.0, 4.5)[i % 4], (0.004, 0.03)[i % 2]
        r = rng.normal(sr_ann / math.sqrt(365) * vol, vol, n)
        dates = tuple(str(d.date()) for d in pd.date_range("2026-01-01", periods=n, freq="D"))
        want = cal.evaluate_sleeve_admission(cal.SleeveReturnRecord(f"s{i}", dates, tuple(Decimal(str(x)) for x in r))).admitted
        assert D.tight_admission_passes(r, n) is want, (i, D.tight_admission(r, n))
        seen[want] += 1
    assert seen[True] >= 15 and seen[False] >= 15                    # both outcomes are exercised


@pytest.mark.parametrize("tails", [None, 5])
def test_under_five_percent_of_zero_edge_sleeves_pass_the_tight_bar_against_a_third_on_the_legacy_bar(tails):
    rng = np.random.default_rng(20261129 + (tails or 0))
    n_sims, vol = 1200, 0.004

    def null(n):
        if tails is None:
            return rng.normal(0.0, vol, n)
        return rng.standard_t(tails, n) * vol * math.sqrt((tails - 2) / tails)
    for n in (90, 180):
        fp = sum(D.tight_admission_passes(null(n)) for _ in range(n_sims)) / n_sims
        assert fp < 0.05, (n, fp)
    idx = pd.date_range(end=DAY, periods=28, freq="D")
    legacy = sum(legacy_admits(pd.Series(null(28), index=idx)) for _ in range(n_sims)) / n_sims
    assert 0.30 <= legacy <= 0.45, legacy                            # S07's defect, reproduced on the live rule itself
    good = sum(D.tight_admission_passes(rng.normal(3.5 / math.sqrt(365) * vol, vol, 365)) for _ in range(300)) / 300
    assert good >= 0.80, good                                        # and a real edge still gets in


def test_the_tight_bar_fails_closed():
    good = rec(120, 0.003, 0.002).to_numpy()
    assert D.tight_admission(good)[0] and D.tight_admission_passes(good, 125)
    bad_values = (float("nan"), float("inf"), -float("inf"), None, True, "x", Decimal("NaN"), Decimal("sNaN"), -1.0, -1.5)
    for b in bad_values:
        r = list(good)
        r[50] = b
        ok, why = D.tight_admission(r)
        assert not ok and "finite number" in why, b
    assert D.tight_admission(good[:89]) == (False, "89 of 90 days")
    sparse = good.copy()
    sparse[:70] = 0.0
    assert not D.tight_admission_passes(sparse) and "with a position" in D.tight_admission(sparse)[1]
    assert "covered" in D.tight_admission(good, 200)[1]                                   # 120 scored days over 200: 60 %
    for span in (119, True, 120.0, "120", -1):
        assert not D.tight_admission_passes(good, span), span                             # a span the record cannot have
    assert D.tight_admission(good, stale=True) == (False, "the scorer is stale")
    assert "not above zero" in D.tight_admission(-good)[1]
    assert "not above zero" in D.tight_admission([0.01, -0.01 / 1.01] * 60)[1]           # exactly flat: zero is not a gain
    crash = np.r_[np.full(40, 0.02), np.full(20, -0.02), np.full(60, 0.01)]
    assert "drawdown" in D.tight_admission(crash)[1]
    assert D.tight_admission([Decimal("0.001")] * 120)[1] == "no variance"
    weak = [0.011, -0.01] * 60                                                           # a gain, a shallow drawdown, t about 0.5
    assert "under the bar" in D.tight_admission(weak)[1]
    assert D.tight_admission([]) == (False, "0 of 90 days")


def _prefix_sha256(r, cut: int) -> str:
    h = hashlib.sha256()
    for k in range(1, cut + 1):
        ok, why = D.tight_admission(r[:k])
        h.update(f"{k}|{ok}|{why}\n".encode())
    return h.hexdigest()


def test_the_tight_bar_is_causal_prefix_sha256_unchanged_by_any_future():
    r = list(rec(140, 0.003, 0.002, seed=7).to_numpy())
    cut = 110
    want = _prefix_sha256(r, cut)
    assert any(D.tight_admission(r[:k])[0] for k in range(90, cut + 1))                   # the prefix holds admissions, not a constant
    rng = np.random.default_rng(3)
    for future in (list(rng.permutation(r[cut:])), [float("nan")] * 30, [-0.5] * 30, []):
        assert _prefix_sha256(r[:cut] + future, cut) == want


def test_decide_keeps_the_legacy_bar_by_default_and_the_tight_bar_only_when_selected():
    short_strong, long_strong = rec(30, 0.003), rec(120, 0.003)
    base = dict(prev={}, day=DAY, verd={}, carry=none(), turbo=none())
    dflt = D.decide(recs={"lab_super_volume": short_strong}, **base)
    assert dflt == D.decide(recs={"lab_super_volume": short_strong}, admission_mode="legacy", **base)
    assert dflt["sleeves"]["lab_super_volume"]["share"] == D.ADMIT_SHARE                  # the legacy bar admits 30 days, as before
    tight = D.decide(recs={"lab_super_volume": short_strong}, admission_mode="tight", **base)
    s = tight["sleeves"]["lab_super_volume"]
    assert s["share"] == 0.0 and s["why"] == "waiting (tight bar): 30 of 90 days"
    held = [k for k, v in D.START.items() if v]                                         # every sleeve already in the stack: untouched
    assert held and all(tight["sleeves"][k] == dflt["sleeves"][k] for k in held) and tight["carry"] == dflt["carry"]
    assert all(tight["sleeves"][k]["share"] == dflt["sleeves"][k]["share"] == 0.0 for k, v in D.START.items() if not v and k != "lab_super_volume")
    got = D.decide(recs={"lab_super_volume": long_strong}, admission_mode="tight", **base)["sleeves"]["lab_super_volume"]
    assert got["share"] == D.ADMIT_SHARE and got["why"] == "admitted on its record (tight bar)"
    conf = D.decide(recs={"lab_super_volume": long_strong}, admission_mode="tight", confirm=True, **base)["sleeves"]["lab_super_volume"]
    assert conf["share"] == 0.0 and conf["why"].startswith("READY")
    stale = D.decide(recs={"lab_super_volume": long_strong}, admission_mode="tight", ran={"lab_super_volume": DAY - pd.Timedelta(days=5)},
                     **base)["sleeves"]["lab_super_volume"]
    assert stale["share"] == 0.0 and "stale" in stale["why"]
    gap = long_strong.copy()
    gap.index = pd.date_range(end=DAY - pd.Timedelta(days=1), periods=120, freq="2D")    # 120 days stored over 239: half covered
    assert "covered" in D.decide(recs={"lab_super_volume": gap}, admission_mode="tight", **base)["sleeves"]["lab_super_volume"]["why"]
    cut = D.decide(recs={"lab_super_volume": long_strong}, admission_mode="tight", **{**base, "verd": {"lab_super_volume": "FAILED"}})
    assert cut["sleeves"]["lab_super_volume"]["why"] == "cut: verdict FAILED"             # a cut stands before any admission
    with pytest.raises(ValueError):
        D.decide(recs={}, admission_mode="loose", **base)


def test_allocate_reuses_a_decision_only_under_the_same_admission_mode(tmp_path, monkeypatch):
    monkeypatch.setattr(D, "CARRY_RECORD", tmp_path / "none.parquet")          # the cwd is tmp_path: every other state path is missing too
    monkeypatch.setattr(D, "TURBO_RECORD", tmp_path / "none.parquet")
    path = tmp_path / "lab.parquet"
    pd.DataFrame({"net": rec(30, 0.003)}).to_parquet(path)
    recs, state = {"lab_super_volume": path}, tmp_path / "dyn"
    a = D.allocate(DAY + pd.Timedelta(hours=3), state=state, records=recs)
    assert "admission_mode" not in a and a["sleeves"]["lab_super_volume"]["share"] == D.ADMIT_SHARE
    assert D.allocate(DAY + pd.Timedelta(hours=4), state=state, records=recs) == a          # once a day, as before
    b = D.allocate(DAY + pd.Timedelta(hours=5), state=state, records=recs, admission_mode="tight")
    assert b["admission_mode"] == "tight" and b["sleeves"]["lab_super_volume"]["share"] == 0.0     # made again from yesterday's
    assert D.allocate(DAY + pd.Timedelta(hours=6), state=state, records=recs, admission_mode="tight") == b
    c = D.allocate(DAY + pd.Timedelta(hours=7), state=state, records=recs)
    assert "admission_mode" not in c and c["sleeves"]["lab_super_volume"]["share"] == D.ADMIT_SHARE
    assert len((state / "allocation_history.jsonl").read_text().splitlines()) == 3
    with pytest.raises(ValueError):
        D.allocate(DAY, state=state, records=recs, admission_mode="TIGHT")


# ------------------------------------------------------------------------------------------------ the regime throttle
def test_the_regime_scale_is_calm_one_stress_half_crisis_a_quarter():
    S = D.regime_throttle_scale
    assert S(True, Decimal("35"), Decimal("0")) == Decimal("1") and isinstance(S(True, 35, 0.0), Decimal)
    assert S(True, Decimal("99.99"), 0.10) == Decimal("1")                                  # a drawdown alone no longer throttles
    assert S(False, 35, 0.0) == Decimal("0.50") and S(True, 100, 0.0) == Decimal("0.50") and S(True, "100", 0) == Decimal("0.50")
    assert S(False, 100, 0.0) == Decimal("0.25") and S(True, 130, 0.0) == Decimal("0.25") and S(np.False_, 129.9, 0.0) == Decimal("0.25")
    assert S(True, -20, 0.0) == Decimal("1")
    assert S(True, 35, 0.25) == Decimal("0") and S(True, 35, 0.9) == Decimal("0")          # at the legacy throttle's zero, zero
    assert S(np.True_, 35, 0.2499) == Decimal("1")


def test_the_regime_scale_fails_closed_on_missing_or_broken_telemetry():
    S, floor = D.regime_throttle_scale, D.REGIME_FLOOR
    assert floor == Decimal("0.25")
    for box in (None, float("nan"), float("inf"), -float("inf"), Decimal("NaN"), "n/a", True, [100]):
        assert S(True, box, 0.0) == floor, box
    for btc in (None, 1, 0, "yes", float("nan")):
        assert S(btc, 35, 0.0) == floor, btc
    for dd in (None, float("nan"), float("inf"), -0.01, 1.01, True, "x", Decimal("Infinity")):
        assert S(True, 35, dd) == floor, dd
    for btc, box in ((None, 35), (True, None), ("yes", float("nan"))):
        assert S(btc, box, 0.25) == Decimal("0") == S(btc, box, 0.6), (btc, box)            # broken telemetry never lifts the drawdown's zero
    rng = np.random.default_rng(5)
    pool = [None, float("nan"), float("inf"), True, False, "x", -1, 0, 0.1, 0.3, 50, 100, 130, 500, Decimal("0.2"), np.True_]
    for _ in range(3000):                                                                    # a multiplier in [0, 1], whatever it is given
        v = S(pool[rng.integers(len(pool))], pool[rng.integers(len(pool))], pool[rng.integers(len(pool))])
        assert isinstance(v, Decimal) and Decimal(0) <= v <= Decimal(1)


def test_the_regime_scale_never_blocks_a_reduction_halt_or_flatten():
    S = D.regime_throttle_scale
    for kw in ({"reduce_only": True}, {"action": "HALT"}, {"action": "flatten"}, {"action": " Flatten "}, {"reduce_only": 1, "action": None}):
        assert S(None, float("nan"), 0.9, **kw) == Decimal("1"), kw                         # broken telemetry and a deep drawdown: still whole
    assert S(True, 35, 0.9, action="BUY") == Decimal("0") and S(True, 35, 0.9, reduce_only=False) == Decimal("0")


def test_the_throttle_and_carry_hooks_are_legacy_unless_regime_is_selected(tmp_path, monkeypatch):
    (tmp_path / "risk.json").write_text(json.dumps({"peak": 10000.0, "day_start": 9000.0}))           # 10 % down
    assert D.throttle(tmp_path) == pytest.approx(0.6) == D.throttle(tmp_path, throttle_mode="legacy")
    calm = {"btc_above_ma200": True, "box_stress_bp": Decimal("35")}
    assert D.throttle(tmp_path, throttle_mode="regime", regime=calm) == 1.0
    assert D.throttle(tmp_path, throttle_mode="regime", regime={"btc_above_ma200": False, "box_stress_bp": 35}) == 0.5
    assert D.throttle(tmp_path, throttle_mode="regime") == 0.25 and D.throttle(tmp_path, throttle_mode="regime", regime="calm") == 0.25
    assert D.throttle(tmp_path, 7400.0, "regime", calm) == 0.0                                           # 26 % down: zero, as legacy
    assert D.throttle(tmp_path / "missing") == 1.0 and D.throttle(tmp_path / "missing", throttle_mode="regime", regime=calm) == 0.25
    (tmp_path / "bad").mkdir()
    (tmp_path / "bad" / "risk.json").write_text(json.dumps({"peak": "NaN", "day_start": 9000.0}))
    assert D.throttle(tmp_path / "bad", throttle_mode="regime", regime=calm) == 0.25                    # a peak that is no number
    with pytest.raises(ValueError):
        D.throttle(tmp_path, throttle_mode="REGIME")
    monkeypatch.setattr(D, "allocate", lambda now=None, **k: {"sleeves": {}, "carry": {"mult": 2.0}})
    assert D.carry_scale(DAY, state=tmp_path) == (pytest.approx(1.2), "carry at 2.00x, throttled to 1.20x by the drawdown")
    assert D.carry_scale(DAY, state=tmp_path, throttle_mode="regime", regime=calm) == (2.0, "carry at 2.00x")
    assert D.carry_scale(DAY, state=tmp_path, throttle_mode="regime") == (0.5, "carry at 2.00x, throttled to 0.50x by the regime throttle")
    assert D.combo_carry(DAY, state=tmp_path)[0] == pytest.approx(1.5 * 0.6)
    assert D.combo_carry(DAY, state=tmp_path, throttle_mode="regime", regime=calm)[0] == 1.5


# ------------------------------------------------------------------------------------------------ the 4x ATR(20) stop distance
def test_the_atr_distance_is_four_atrs_inside_ten_to_fifty_percent_exact_in_decimal():
    f = xs.compute_atr_stop_pct
    assert f(Decimal("0.03")) == Decimal("0.12") and f(0.03) == Decimal("0.12") and f("0.0625") == Decimal("0.2500")
    assert f(Decimal("0.01")) == Decimal("0.1") and f(Decimal("0.2")) == Decimal("0.5")
    assert f(Decimal("0.03"), mult=Decimal("3")) == Decimal("0.1") and f(Decimal("0.05"), mult=Decimal("3")) == Decimal("0.15")
    assert f(Decimal("0.05"), min_pct=Decimal("0.15"), max_pct=Decimal("0.18")) == Decimal("0.18")
    for bad in (None, float("nan"), float("inf"), -float("inf"), 0, 0.0, -0.02, Decimal("NaN"), Decimal("-Infinity"), "abc", True, [0.03]):
        assert f(bad) == Decimal("0.1"), bad                                                 # the floor: a stop is never dropped
    for kw in ({"mult": 4.0}, {"mult": Decimal("0")}, {"mult": Decimal("NaN")}, {"min_pct": Decimal("0.05")}, {"max_pct": Decimal("0.6")},
               {"min_pct": Decimal("0.3"), "max_pct": Decimal("0.2")}, {"min_pct": 0.1}):
        with pytest.raises(ValueError):
            f(Decimal("0.03"), **kw)
    rng = np.random.default_rng(11)
    for x in list(rng.normal(0.03, 0.05, 2000)) + [None, float("nan"), 1e300, -1e300, 5e-324]:
        v = f(x)
        assert isinstance(v, Decimal) and Decimal("0.1") <= v <= Decimal("0.5")


def test_the_atr_mode_is_off_unless_the_exact_string_and_off_changes_nothing():
    assert not xs.atr_mode_on({}) and not xs.atr_mode_on({"exch_stop_mode": "ATR4X"}) and not xs.atr_mode_on({"exch_stop_mode": True})
    assert xs.atr_mode_on({"exch_stop_mode": "atr4x"}) and not xs.atr_mode_on(None) and xs.STOP_MODES == ("legacy", "atr4x")
    pos, mids, atr = {"BTC": 0.01, "ETH": -2.0}, {"BTC": 100000.0, "ETH": 3000.0}, {"BTC": 0.03, "ETH": 0.08}
    plain, given = V(), V()
    a = xs.sync(plain, pos, mids, ON, state="a", now=NOW)
    b = xs.sync(given, pos, mids, ON, state="b", now=NOW, atr_pcts=atr)                     # ATRs given, mode not selected: ignored
    assert plain.ex.sends() == given.ex.sends() and "atr" not in b and a["placed"] == b["placed"] == ["BTC", "ETH"]
    assert xs.sync(V(), pos, mids, {"exch_stops": False, "exch_stop_mode": "atr4x"}, state="c", now=NOW, atr_pcts=atr) == {"on": False}


def test_the_atr_mode_places_each_legs_stop_at_four_atrs_and_the_floor_where_no_atr_is_known():
    v = V()
    cfg = {**ON, "exch_stop_mode": "atr4x"}
    pos, mids = {"BTC": 0.01, "ETH": -2.0, "SOL": 3.0, "FLAT": 0.0}, {"BTC": 100000.0, "ETH": 3000.0, "SOL": 150.0, "FLAT": 1.0}
    out = xs.sync(v, pos, mids, cfg, state="s", now=NOW, atr_pcts={"BTC": Decimal("0.03"), "ETH": 0.08, "SOL": float("nan")})
    assert out["placed"] == ["BTC", "ETH", "SOL"] and not out["failed"]                      # every position keeps a stop
    assert out["atr"] == {"mult": "4", "pcts": {"BTC": "0.12", "ETH": "0.32", "SOL": "0.1"}}
    placed = {e[1]: e for e in v.ex.sends() if e[0] == "place"}
    assert placed["BTC"][2:5] == ("sell", 0.01, 88000.0) and placed["ETH"][2:5] == ("buy", 2.0, 3960.0) and placed["SOL"][2:5] == ("sell", 3.0, 135.0)
    n = len(v.ex.sends())
    again = xs.sync(v, pos, mids, cfg, state="s", now=NOW, atr_pcts={"BTC": Decimal("0.03"), "ETH": 0.08, "SOL": None})
    assert again["kept"] == ["BTC", "ETH", "SOL"] and len(v.ex.sends()) == n                # recognised as fresh next pass
    blind = xs.sync(V(), {"BTC": 0.01}, {"BTC": 100000.0}, cfg, state="t", now=NOW)
    assert blind["placed"] == ["BTC"] and blind["atr"]["pcts"] == {"BTC": "0.1"} and any("no ATR was given" in x for x in blind["notes"])
    junk = xs.sync(V(), {"BTC": 0.01}, {"BTC": 100000.0}, cfg, state="j", now=NOW, atr_pcts=[0.03])      # not a mapping: the floor, no crash
    assert junk["placed"] == ["BTC"] and junk["atr"]["pcts"] == {"BTC": "0.1"}


def test_the_atr_mode_with_stops_by_weight_takes_the_nearer_and_an_unknown_mode_is_the_flat_distance_said_so():
    cfg = {**ON, "exch_stop_mode": "atr4x", "exch_stop_by_weight": True}
    v = V()
    out = xs.sync(v, {"ETH": 0.2, "BTC": 0.001}, {"ETH": 2000.0, "BTC": 60000.0}, cfg, state="s", now=NOW, equity=10_000.0,
                  atr_pcts={"ETH": 0.06, "BTC": 0.03})
    placed = {e[1]: e[4] for e in v.ex.sends() if e[0] == "place"}
    assert placed["ETH"] == pytest.approx(2000.0 * (1 - 0.125))                              # by weight 12.5 % is nearer than 4 x 6 % = 24 %
    assert placed["BTC"] == pytest.approx(60000.0 * (1 - 0.12))                              # 4 x 3 % = 12 % is nearer than the weight's 20 %
    w = V()
    odd = xs.sync(w, {"BTC": 0.01}, {"BTC": 100000.0}, {**ON, "exch_stop_mode": "atr3x"}, state="u", now=NOW, atr_pcts={"BTC": 0.03})
    assert "atr" not in odd and any("not one of" in x for x in odd["notes"]) and [e[4] for e in w.ex.sends()] == [80000.0]

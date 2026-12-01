"""full_stack's paper runner: full size, funding charged, the weekend trade on and off at its hours, its own limits, and no way to anything but paper."""
import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from apex import hl_status as hs
from apex import hl_xyz as x
from apex.fund import xyz_shadow as z
from apex.live import hl_core_exec as hx
from apex.live import stack_exec as s

REAL_MODES = s.margin_modes


REAL_RATES = s.usdc_rates


@pytest.fixture(autouse=True)
def _no_venue_meta(monkeypatch, tmp_path):
    """The runner reads margin modes and USDC rates from the venue. Tests must not reach it, nor a testnet switch set on this machine."""
    for k in ("APEX_STACK_TESTNET", "HL_TESTNET_ADDRESS", "HL_TESTNET_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(s, "margin_modes", lambda *a, **k: {})
    monkeypatch.setattr(s, "usdc_rates", lambda *a, **k: {"supply": 0.03, "borrow": 0.05})
    monkeypatch.setattr(s, "LOCK", tmp_path / ".lock")                                 # never the live lock the hourly tick holds


def test_idle_cash_is_what_the_spot_and_isolated_legs_leave_and_rates_are_cached(tmp_path):
    t = {"binance_sleeve_perps": {"BTC": 0.5, "xyz:AAA": -0.6}, "hype_sleeve": {"spot_HYPE": 1.0}}
    assert s.idle_cash(t, {"BTC": {"mode": "cross", "lev": 40, "delisted": False}}) == pytest.approx(-0.6 / s.ISO_LEV)     # borrowed
    assert s.idle_cash({"binance_sleeve_perps": {"BTC": 0.4}, "hype_sleeve": {"spot_HYPE": 1 / 3}}, {}) == pytest.approx(2 / 3)
    calls = []

    class R:
        def raise_for_status(self):
            pass

        def json(self):
            return {"supplyYearlyRate": "0.0314", "borrowYearlyRate": "0.05"}
    p, now = tmp_path / "r.json", pd.Timestamp("2026-11-08")
    assert REAL_RATES(p, now, lambda url, json, timeout: calls.append(1) or R()) == {"supply": 0.0314, "borrow": 0.05}
    REAL_RATES(p, now + pd.Timedelta(hours=3), lambda url, json, timeout: calls.append(1) or R())
    assert len(calls) == 1

HOUR = pd.Timedelta(hours=1)
SUN = pd.Timestamp("2026-11-08")
MON = pd.Timestamp("2026-11-09")
BASE = {"as_of": "2026-11-07", "capital": 0, "binance_sleeve_perps": {"BTC": 0.1, "ETH": -0.1}, "hype_sleeve": {"spot_HYPE": 0.33333, "perp_HYPE": -0.33333}}
MIDS = {"HYPE": 50.0, "BTC": 100.0, "ETH": 10.0, "xyz:AAA": 103.0, "xyz:BBB": 97.0, "xyz:CCC": 100.2}


def world():
    idx = pd.date_range("2026-09-01", "2026-11-07", freq="D")
    c = ["xyz:AAA", "xyz:BBB", "xyz:CCC"]
    rng = np.random.default_rng(5)
    P = pd.DataFrame(100.0 * np.exp(rng.normal(0, 0.01, (len(idx), 3)).cumsum(axis=0)), index=idx, columns=c)
    return {"P": P, "Q": pd.DataFrame(5e7, index=idx, columns=c), "H4": pd.DataFrame(100.0, index=pd.date_range(idx[0], "2026-11-07 20:00", freq="4h"), columns=c), "growth": pd.Series({n: True for n in c})}


class Setup:
    def __init__(self, path, mids=None, rate=0.0):
        self.path, self.mids, self.rate = path, dict(mids or MIDS), rate
        self.targets = path / "targets.json"
        self.targets.write_text(json.dumps(BASE), encoding="utf-8")

    def go(self, now, **k):
        v = s.FundedPaperVenue(self.path, lambda: self.mids, lambda: {c: self.rate for c in self.mids}, now)
        k.setdefault("loader", lambda n: world())
        return s.run(self.path, now, built=(v, hx.PaperSpot(self.path)), targets_path=self.targets, **k), v

    def qty(self):
        return json.loads((self.path / "paper_venue.json").read_text(encoding="utf-8"))["qty"]


def test_each_book_gets_the_whole_of_capital_and_the_fade_comes_on_top():
    t = s.stack_targets(BASE, {"xyz:AAA": -0.6, "BTC": 0.05})
    assert t["binance_sleeve_perps"] == pytest.approx({"BTC": 0.25, "ETH": -0.2, "xyz:AAA": -0.6})
    assert t["hype_sleeve"] == {"spot_HYPE": 1.0, "perp_HYPE": -1.0}


def test_no_hedge_when_the_carry_rule_is_out():
    t = s.stack_targets({**BASE, "hype_sleeve": {"spot_HYPE": 0.0, "perp_HYPE": 0.0}}, {})
    assert t["hype_sleeve"]["spot_HYPE"] == 0.0


def test_the_weekend_window():
    assert s.weekend_of(SUN + 19 * HOUR) == (SUN, False, False)
    assert s.weekend_of(SUN + 20 * HOUR) == (SUN, True, True)
    assert s.weekend_of(SUN + 22 * HOUR) == (SUN, False, True)
    assert s.weekend_of(MON + 3 * HOUR) == (SUN, False, True)
    assert s.weekend_of(MON + 4 * HOUR) == (SUN, False, False)
    assert s.weekend_of(pd.Timestamp("2026-11-11 12:00"))[1:] == (False, False)


def test_a_full_book_is_built_with_the_hedge_equal_to_its_spot(tmp_path):
    u = Setup(tmp_path)
    r, v = u.go(pd.Timestamp("2026-11-08 09:00"))
    assert r["status"] == "traded" and abs(r["hedge_gap"]) < 0.001
    assert u.qty()["HYPE"] == pytest.approx(-10_000 / 50, rel=0.01) and hx.PaperSpot(tmp_path).holding() == pytest.approx(10_000 / 50, rel=0.01)
    assert u.qty()["BTC"] * 100 / 10_000 == pytest.approx(0.2, rel=0.02)


def test_the_fade_goes_on_at_its_hour_comes_off_at_its_hour_and_the_rest_stays(tmp_path):
    u = Setup(tmp_path)
    u.go(SUN + 1 * HOUR)
    assert u.go(SUN + 19 * HOUR)[0]["status"] == "watched"
    on, _ = u.go(SUN + 20 * HOUR + pd.Timedelta(minutes=6))
    q = u.qty()
    assert on["trigger"] == "fade" and q["xyz:AAA"] < 0 and q["xyz:BBB"] > 0 and "xyz:CCC" not in q       # up is shorted, down is bought, under 1 % is left alone
    assert u.go(SUN + 23 * HOUR)[0]["status"] == "watched"                                                     # held, and not re-signalled
    u.mids["xyz:AAA"] = 90.0
    assert u.go(MON + 3 * HOUR)[0]["status"] == "watched" and u.qty()["xyz:AAA"] == q["xyz:AAA"]
    off, _ = u.go(MON + 4 * HOUR + pd.Timedelta(minutes=6))
    q2 = u.qty()
    assert off["trigger"] == "fade" and not any(c.startswith("xyz:") for c in q2) and q2["HYPE"] < 0 and q2["BTC"] > 0


def test_a_missed_entry_is_not_chased(tmp_path):
    u = Setup(tmp_path)
    u.go(pd.Timestamp("2026-11-08 09:00"))
    r, _ = u.go(SUN + 22 * HOUR + pd.Timedelta(minutes=6))
    assert not any(c.startswith("xyz:") for c in u.qty())


def test_a_weekend_without_fridays_data_takes_no_fade_and_says_nothing_is_wrong(tmp_path):
    u = Setup(tmp_path)
    u.go(pd.Timestamp("2026-11-08 09:00"))

    def old(n):
        d = world()
        d["H4"] = d["H4"][d["H4"].index < SUN - 28 * HOUR]
        return d
    u.go(SUN + 20 * HOUR + pd.Timedelta(minutes=6), loader=old)
    assert not any(c.startswith("xyz:") for c in u.qty())


def test_funding_is_charged_to_longs_and_paid_to_shorts(tmp_path):
    v = s.FundedPaperVenue(tmp_path, lambda: {"AAA": 100.0, "BBB": 100.0}, lambda: {"AAA": 0.001, "BBB": 0.001}, pd.Timestamp("2026-11-07 00:00"), equity=10_000.0)
    v.account()
    v.s["qty"], v.s["px"] = {"AAA": 10.0}, {"AAA": 100.0}
    v.now = pd.Timestamp("2026-11-07 02:00")
    assert v.account()[0] == pytest.approx(10_000 - 10 * 100 * 0.001 * 2)
    v.s["qty"] = {"BBB": -10.0}
    v.s["px"]["BBB"] = 100.0
    v.now = pd.Timestamp("2026-11-07 03:00")
    assert v.account()[0] == pytest.approx(10_000 - 2.0 + 1.0)


def test_a_failed_rate_read_leaves_the_hours_owed_and_a_long_gap_is_capped(tmp_path):
    import requests
    fails = {"on": True}

    def rates():
        if fails["on"]:
            raise requests.ConnectionError("down")
        return {"AAA": 0.001}
    v = s.FundedPaperVenue(tmp_path, lambda: {"AAA": 100.0}, rates, pd.Timestamp("2026-11-07 00:00"), equity=10_000.0)
    v.account()
    v.s["qty"], v.s["px"] = {"AAA": 10.0}, {"AAA": 100.0}
    v.now = pd.Timestamp("2026-11-07 01:00")
    assert v.account()[0] == pytest.approx(10_000.0)
    fails["on"] = False
    v.now = pd.Timestamp("2026-11-07 02:00")
    assert v.account()[0] == pytest.approx(10_000 - 2.0)
    v.now = pd.Timestamp("2026-11-12 02:00")
    assert v.account()[0] == pytest.approx(10_000 - 2.0 - s.MAX_ACCRUE_H)


def test_a_book_this_size_would_be_refused_by_hl_cores_limits_but_not_its_own(tmp_path):
    assert s.LIMITS.max_coin > 1.0 and s.LIMITS.max_gross > 3.0 and hx.LIMITS.max_coin < 1.0
    assert hx.MAX_DD == 0.10 and s.MAX_DD == 0.25


def test_its_own_drawdown_limit_flattens_and_stays_flat_at_25_not_10(tmp_path, monkeypatch):
    monkeypatch.setattr(hx, "CONFIRM_S", 0)
    monkeypatch.setattr(hx.time, "sleep", lambda _: None)
    u = Setup(tmp_path)
    u.go(pd.Timestamp("2026-11-08 09:00"))
    p = tmp_path / "paper_venue.json"

    def lose(share):
        j = json.loads(p.read_text(encoding="utf-8"))
        j["equity"] -= share * 10_000
        p.write_text(json.dumps(j), encoding="utf-8")
    lose(0.05)
    u.go(pd.Timestamp("2026-11-08 09:00"))
    lose(0.07)
    r, _ = u.go(pd.Timestamp("2026-11-09 09:00"))
    assert "tripped" not in hx._load(tmp_path / "risk.json")                                                   # past hl_core's 10 %, and within this book's
    lose(0.15)
    r, _ = u.go(pd.Timestamp("2026-11-10 09:00"))
    assert hx._load(tmp_path / "risk.json").get("tripped") and u.qty() == {} and hx.PaperSpot(tmp_path).holding() == pytest.approx(0.0, abs=1e-6)
    assert u.go(pd.Timestamp("2026-11-12 09:00"))[1].account()[1] == {}


def test_a_flatten_needs_no_targets_file_and_a_damaged_file_holds_otherwise(tmp_path, monkeypatch):
    monkeypatch.setattr(hx.time, "sleep", lambda _: None)
    u = Setup(tmp_path)
    u.go(pd.Timestamp("2026-11-08 09:00"))
    u.targets.write_text("{ damaged", encoding="utf-8")
    assert u.go(pd.Timestamp("2026-11-08 12:00"))[0]["status"] == "no_targets"
    (tmp_path / "FLATTEN").write_text("x")
    r, _ = u.go(pd.Timestamp("2026-11-08 13:00"))
    assert r["status"] == "flattened" and u.qty() == {}


def test_a_limit_pass_does_not_touch_a_weekend_position_or_trade_on_schedule(tmp_path):
    u = Setup(tmp_path)
    u.go(pd.Timestamp("2026-11-08 09:00"))
    u.go(SUN + 20 * HOUR + pd.Timedelta(minutes=6))
    q = u.qty()
    assert u.go(MON + 4 * HOUR + pd.Timedelta(minutes=1), limits_only=True)[0]["status"] == "watched"
    assert u.qty() == q


def test_a_large_hype_move_on_a_limit_pass_resizes_the_hedge_and_keeps_the_weekend_position(tmp_path):
    u = Setup(tmp_path)
    u.go(SUN + 1 * HOUR)
    u.go(SUN + 20 * HOUR + pd.Timedelta(minutes=6))
    q = u.qty()
    u.mids["HYPE"] = 70.0                                                               # 40 % from its reference
    r, _ = u.go(SUN + 21 * HOUR, limits_only=True)
    after = u.qty()
    assert r["trigger"].startswith(hx.MOVE_PREFIX) and after["HYPE"] != q["HYPE"]
    assert after["xyz:AAA"] == pytest.approx(q["xyz:AAA"], rel=0.05) and after["xyz:BBB"] == pytest.approx(q["xyz:BBB"], rel=0.05)


def test_a_limit_pass_never_trades_on_schedule(tmp_path):
    u = Setup(tmp_path)
    u.go(pd.Timestamp("2026-11-08 09:00"))
    assert u.go(pd.Timestamp("2026-11-08 12:00"), limits_only=True)[0]["status"] == "watched"            # the day's trade is due, and this pass leaves it


def test_stack_exec_holds_no_signing_code_and_the_testnet_lives_apart():
    src = Path("apex/live/stack_exec.py").read_text(encoding="utf-8")
    assert "HyperliquidTestnetVenue" not in src and "HL_TESTNET" not in src and "testnet: bool" not in src and "create_order" not in src
    t = Path("apex/live/stack_testnet.py").read_text(encoding="utf-8")
    assert "api.hyperliquid.xyz" not in t and "HL_MAINNET" not in t and "set_sandbox_mode(False)" not in t     # mainnet prices come only through stack_exec's readers


def test_margin_use_counts_every_leg_against_what_the_hype_can_back():
    t = {"binance_sleeve_perps": {"BTC": 0.5, "ETH": -0.5, "xyz:AAA": -1.0}, "hype_sleeve": {"spot_HYPE": 1.0, "perp_HYPE": -1.0}}
    cross = {"BTC": {"mode": "cross", "lev": 40, "delisted": False}, "ETH": {"mode": "cross", "lev": 25, "delisted": False}, "xyz:AAA": {"mode": "cross", "lev": 10, "delisted": False}}
    assert s.margin_use(t, cross) == pytest.approx((2.0 / 5 + 1 / 10) / 0.65)
    iso = {**cross, "xyz:AAA": {"mode": "noCross", "lev": 10, "delisted": False}}
    assert s.margin_use(t, iso) == pytest.approx((1.0 / 5 + 1.0 / s.ISO_LEV + 1 / 10) / 0.65)       # the isolated leg's cash at 3x
    assert s.margin_use(t) == s.margin_use(t, iso)                    # a builder market the venue has not described counts as isolated
    assert s.margin_use({"binance_sleeve_perps": {}, "hype_sleeve": {"spot_HYPE": 0.0}}) == 0.0
    assert s.margin_use({"binance_sleeve_perps": {"BTC": 1.0}, "hype_sleeve": {"spot_HYPE": 0.0}}) == float("inf")


def test_all_mids_survive_losing_the_builder_prices():
    import requests

    class R:
        def __init__(self, j):
            self.j = j

        def raise_for_status(self):
            pass

        def json(self):
            return self.j

    def post(url, json, timeout):
        if json.get("dex"):
            raise requests.ConnectionError("down")
        return R({"BTC": "100", "@1": "5"})
    assert s.all_mids(post) == {"BTC": 100.0}
    assert s.all_mids(lambda url, json, timeout: R({"xyz:AAA": "3"} if json.get("dex") else {"BTC": "100"})) == {"BTC": 100.0, "xyz:AAA": 3.0}


def test_the_live_legs_match_the_backtests_on_the_same_prices():
    d = world()
    prices = pd.Series({"xyz:AAA": 103.0, "xyz:BBB": 97.0, "xyz:CCC": 100.2})
    d["H4"].loc[SUN + 16 * HOUR] = prices
    pd.testing.assert_frame_equal(x.fade_legs(d, SUN), x.fade_from_prices(d, SUN, prices))


def test_the_stacked_return_adds_up():
    days = pd.date_range("2026-11-07", periods=3, freq="D")
    r = x.stack_return(pd.Series(0.001, index=days), pd.Series([0.01], index=[days[1]]))
    daily = x.STACK_RESERVE * 0.05 / 365
    assert r.tolist() == pytest.approx([0.002 - daily, 0.012 - daily, 0.002 - daily])


def test_full_stack_fails_at_its_own_limit_and_not_at_ten():
    fall = pd.Series([-0.12] + [0.001] * 6, index=pd.date_range(z.START, periods=7, freq="D"))
    assert z.verdict("full_stack", fall, z.START + pd.Timedelta(days=10))["verdict"] == "COLLECTING"
    assert z.verdict("multi_fade_100", fall, z.START + pd.Timedelta(days=10))["verdict"] == "FAILED"
    deeper = pd.Series([-0.26] + [0.001] * 6, index=pd.date_range(z.START, periods=7, freq="D"))
    assert z.verdict("full_stack", deeper, z.START + pd.Timedelta(days=10))["verdict"] == "FAILED"


def test_isolated_cash_and_delisted_legs():
    t = {"binance_sleeve_perps": {"BTC": 0.5, "xyz:AAA": -0.6, "xyz:BBB": 0.3, "xyz:OLD": 0.1}, "hype_sleeve": {"spot_HYPE": 1.0}}
    m = {"BTC": {"mode": "cross", "lev": 40, "delisted": False}, "xyz:AAA": {"mode": "noCross", "lev": 10, "delisted": False},
         "xyz:BBB": {"mode": "cross", "lev": 10, "delisted": False}, "xyz:OLD": {"mode": "strictIsolated", "lev": 3, "delisted": True}}
    assert s.isolated_cash(t, m) == pytest.approx(0.7 / s.ISO_LEV)
    assert s.delisted_legs(t, m) == ["xyz:OLD"]


def test_margin_modes_are_read_once_a_day_and_a_failed_read_keeps_the_last(tmp_path):
    calls = []

    class R:
        def __init__(self, body):
            self.body = body

        def raise_for_status(self):
            pass

        def json(self):
            return {"universe": [{"name": "BTC", "maxLeverage": 40}]} if "dex" not in self.body else {"universe": [{"name": "xyz:AAA", "maxLeverage": 10, "marginMode": "noCross", "isDelisted": True}]}

    def post(url, json, timeout):
        calls.append(json)
        return R(json)
    p, now = tmp_path / "modes.json", pd.Timestamp("2026-11-08 10:00")
    m = REAL_MODES(p, now, post)
    assert m["BTC"]["mode"] == "cross" and m["xyz:AAA"] == {"mode": "noCross", "lev": 10, "delisted": True} and len(calls) == 2
    REAL_MODES(p, now + pd.Timedelta(hours=5), post)
    assert len(calls) == 2                                             # cached inside a day

    def down(url, json, timeout):
        import requests
        raise requests.ConnectionError("x")
    assert REAL_MODES(p, now + pd.Timedelta(days=2), down) == m


def test_status_shows_the_runner_and_alerts_on_margin(tmp_path):
    sh, ex = tmp_path / "shadow", tmp_path / "x"
    sh.mkdir()
    (ex / "stack").mkdir(parents=True)
    (sh / "summary.json").write_text(json.dumps({"ran": "2026-11-10T00:00:00", "start": "2026-11-05"}), encoding="utf-8")
    now = pd.Timestamp("2026-11-10 01:00")

    def write(use):
        (ex / "stack" / "last_run.json").write_text(json.dumps({"ran": "2026-11-10T00:00:00", "last_traded": "2026-11-10T00:00:00", "status": "traded", "hedge_gap": 0.0, "margin_use": use, "fade_legs": 3, "funding_paid": -1.5}), encoding="utf-8")
        return hs.check(now=now, shadow=sh, exec_dir=ex, tape=tmp_path / "t", commit_gb=30.0)
    lines, bad = write(0.7)
    assert any("Runner stack" in l for l in lines) and any("3 weekend legs" in l for l in lines) and not any("margin" in b for b in bad)
    assert any("margin" in b for b in write(1.2)[1])


def test_ticks_run_it_with_limits_first_and_orders_after_scoring():
    t = Path("scripts/hl_tick.py").read_text(encoding="utf-8")
    assert t.index('"hl_limits": hl_limits') < t.index('"stack_limits": stack_limits') < t.index('"hl_books": hl_books') < t.index('"stack": stack')
    f = Path("scripts/fund_tick.py").read_text(encoding="utf-8")
    assert f.index('isolated("stack_limits"') < f.index('isolated("hl_books"') < f.index('isolated("stack", stack)')


def test_only_a_leg_paying_at_the_emergency_rate_is_closed(tmp_path):
    fade = {"xyz:AAA": -0.5, "xyz:BBB": 0.5, "xyz:CCC": 0.1}
    (tmp_path / "fade_legs.json").write_text(json.dumps({"sunday": "2026-11-08", "targets": fade}), encoding="utf-8")
    # 0.0040 (0.40%/h) catches HL's measured +/-0.50%/h funding cap; 0.0039 stays open.
    kept, out = s.emergency_exits(tmp_path, fade, {"xyz:AAA": -0.005, "xyz:BBB": 0.004, "xyz:CCC": 0.0039})     # a short pays when negative, a long when positive
    assert out == ["xyz:AAA", "xyz:BBB"] and kept == {"xyz:CCC": 0.1}
    assert json.loads((tmp_path / "fade_legs.json").read_text(encoding="utf-8"))["targets"] == {"xyz:CCC": 0.1}
    assert s.emergency_exits(tmp_path, {"xyz:AAA": -0.5}, {"xyz:AAA": 0.05}) == ({"xyz:AAA": -0.5}, [])      # a short is being paid


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf"), None, True, "unreadable"])
def test_emergency_paying_requires_finite_numbers(bad):
    assert s.paying(0.5, bad) is False
    assert s.paying(bad, 0.005) is False


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), None, True, "unreadable"])
@pytest.mark.parametrize("limits_only", [False, True])
def test_emergency_checks_warn_and_keep_unreadable_legs(tmp_path, caplog, bad, limits_only):
    fade = {"xyz:AAA": -0.5, "xyz:BBB": 0.5, "xyz:CCC": 0.1}
    rates = {"xyz:AAA": -0.004, "xyz:BBB": bad, "xyz:UNHELD": bad}
    saved = tmp_path / "fade_legs.json"
    hx._save(saved, {"sunday": "2026-11-08", "targets": fade})
    kept = {"xyz:BBB": 0.5, "xyz:CCC": 0.1}
    if limits_only:
        venue = SimpleNamespace(account=lambda: (10_000.0, fade))
        assert s.emergency_legs(tmp_path, venue, set(fade) | {"xyz:UNHELD"}, rates) == ["xyz:AAA"]
    else:
        assert s.emergency_exits(tmp_path, fade, rates) == (kept, ["xyz:AAA"])
    assert hx._load(saved)["targets"] == kept
    assert caplog.record_tuples == [
        (s.__name__, logging.WARNING, "weekend funding emergency: missing or invalid rates for xyz:BBB, xyz:CCC"),
    ]


@pytest.mark.parametrize("raw", [True, "NaN", "Infinity", "unreadable"])
def test_unreadable_venue_funding_rates_are_unknown(raw):
    assert s._rate({"funding": raw}) is None
    assert s._rate({"funding": "0.004"}) == 0.004


@pytest.mark.parametrize("limits_only", [False, True])
def test_emergency_warning_is_recorded_with_or_without_a_trade(tmp_path, limits_only):
    u = Setup(tmp_path)
    u.go(SUN + HOUR)
    u.go(SUN + 20 * HOUR + pd.Timedelta(minutes=6))
    held = u.qty()
    assert held["xyz:BBB"] > 0
    rates = {c: 0.0 for c in held}
    rates["xyz:BBB"] = float("nan")
    result, _ = u.go(SUN + 20 * HOUR + pd.Timedelta(minutes=30), limits_only=limits_only, rates=rates)
    assert result["status"] == "watched"
    assert u.qty() == held
    warning = "weekend funding emergency: missing or invalid rates for xyz:BBB"
    assert warning in result["notes"]
    assert warning in hx._load(tmp_path / "last_watch.json")["notes"]

    rates["xyz:AAA"] = -0.004
    result, _ = u.go(SUN + 20 * HOUR + pd.Timedelta(minutes=35), limits_only=limits_only, rates=rates)
    assert "xyz:AAA" not in u.qty() and u.qty()["xyz:BBB"] > 0
    assert warning in result["notes"]
    assert warning in hx._load(tmp_path / "last_run.json")["notes"]


def test_an_emergency_rate_closes_a_held_leg_and_it_stays_closed(tmp_path):
    u = Setup(tmp_path)
    u.go(SUN + 1 * HOUR)
    u.go(SUN + 20 * HOUR + pd.Timedelta(minutes=6))
    assert u.qty()["xyz:BBB"] > 0
    u.rate = 0.02                                                                       # BBB is long, and longs pay
    u.go(SUN + 21 * HOUR)
    assert "xyz:BBB" not in u.qty()                                                     # in that same hour
    u.rate = 0.0
    u.go(SUN + 22 * HOUR)
    q = u.qty()
    assert "xyz:BBB" not in q and q["xyz:AAA"] < 0


def test_a_held_market_with_no_price_is_recorded_and_alerted(tmp_path):
    u = Setup(tmp_path)
    u.go(SUN + 1 * HOUR)
    u.go(SUN + 20 * HOUR + pd.Timedelta(minutes=6))
    del u.mids["xyz:AAA"]
    u.go(SUN + 21 * HOUR)
    assert json.loads((tmp_path / "last_watch.json").read_text(encoding="utf-8"))["no_price"] == ["xyz:AAA"]
    sh, ex = tmp_path / "shadow", tmp_path / "x"
    sh.mkdir()
    (ex / "stack").mkdir(parents=True)
    (sh / "summary.json").write_text(json.dumps({"ran": "2026-11-10T00:00:00", "start": "2026-11-05"}), encoding="utf-8")
    (ex / "stack" / "last_run.json").write_text(json.dumps({"ran": "2026-11-10T00:00:00", "last_traded": "2026-11-10T00:00:00", "status": "traded", "hedge_gap": 0.0}), encoding="utf-8")
    (ex / "stack" / "last_watch.json").write_text(json.dumps({"ran": "2026-11-10T00:00:00", "no_price": ["xyz:AAA"]}), encoding="utf-8")
    assert any("no price" in b for b in hs.check(now=pd.Timestamp("2026-11-10 01:00"), shadow=sh, exec_dir=ex, tape=tmp_path / "t", commit_gb=30.0)[1])


def test_the_guard_cuts_each_sleeve_in_proportion_to_its_own_drawdown_from_the_next_day():
    days = pd.date_range("2026-11-07", periods=4, freq="D")
    core = pd.Series([0.0, -0.025, 0.01, 0.0], index=days)                               # doubled, a 5 % fall: half of the 10 % limit
    fade = pd.Series([0.0, 0.0, 0.02, 0.0], index=days)
    r = x.stack_guard(core, fade) + x.STACK_RESERVE * 0.05 / 365
    assert r.iloc[1] == pytest.approx(-0.05)                                             # the fall itself is taken whole, as the cut reads the prior day
    assert r.iloc[2] == pytest.approx(0.02 * 0.5 + 0.02)                                 # the core at half, and the fade with no drawdown of its own at full
    assert x.stack_guard(core * 0, fade).iloc[2] == pytest.approx(x.stack_return(core * 0, fade).iloc[2])


def test_the_guard_can_reach_nothing_and_a_sleeve_can_earn_its_way_back():
    days = pd.date_range("2026-11-07", periods=4, freq="D")
    core = pd.Series([-0.06, 0.05, 0.06, 0.01], index=days)                              # doubled, -12 %: past the limit
    r = x.stack_guard(core, pd.Series(dtype=float, index=pd.DatetimeIndex([]))) + x.STACK_RESERVE * 0.05 / 365
    assert r.iloc[1] == pytest.approx(0.0)
    assert r.iloc[3] == pytest.approx(0.02)                                              # its paper record has recovered its peak by then


def test_the_guard_matches_the_plain_book_when_nothing_has_fallen():
    days = pd.date_range("2026-11-07", periods=3, freq="D")
    core = pd.Series(0.001, index=days)
    assert x.stack_guard(core, pd.Series(0.01, index=days)).tolist() == pytest.approx(x.stack_return(core, pd.Series(0.01, index=days)).tolist())



def test_the_fade_comes_off_on_monday_even_when_the_carry_targets_are_stale(tmp_path):
    """Binance's archive runs about 45 hours behind, so one late day takes the carry targets past 48 hours. That must hold the carry, not keep a weekend leg into the week."""
    u = Setup(tmp_path)
    u.targets.write_text(json.dumps({**BASE, "as_of": "2026-11-06"}), encoding="utf-8")    # 44 h old at entry, 52 h at exit
    u.go(SUN + 1 * HOUR)
    on, _ = u.go(SUN + 20 * HOUR + pd.Timedelta(minutes=6))
    assert on["status"] == "traded" and any(c.startswith("xyz:") for c in u.qty())
    before = {c: q for c, q in u.qty().items() if not c.startswith("xyz:")}
    off, _ = u.go(MON + 4 * HOUR + pd.Timedelta(minutes=6))
    after = u.qty()
    assert off["status"] == "exited" and not any(c.startswith("xyz:") for c in after)
    assert after == pytest.approx(before)                                                   # the stale carry is left where it was
    assert json.loads((tmp_path / "last_run.json").read_text(encoding="utf-8"))["last_traded"] != (MON + 4 * HOUR + pd.Timedelta(minutes=6)).isoformat()
    assert u.go(MON + 5 * HOUR + pd.Timedelta(minutes=6))[0]["status"] in ("watched", "held")


def test_an_entry_held_in_its_window_is_not_opened_after_the_markets_reopen(tmp_path):
    u = Setup(tmp_path)
    u.go(pd.Timestamp("2026-11-08 09:00"))
    u.targets.write_text(json.dumps({**BASE, "as_of": "2026-11-05"}), encoding="utf-8")    # too old: the entry cycle is held
    held, _ = u.go(SUN + 20 * HOUR + pd.Timedelta(minutes=6))
    assert held["status"] == "held" and not any(c.startswith("xyz:") for c in u.qty())
    u.targets.write_text(json.dumps(BASE), encoding="utf-8")                                # fresh again at 23:00
    late, _ = u.go(SUN + 23 * HOUR + pd.Timedelta(minutes=6))
    assert not any(c.startswith("xyz:") for c in u.qty())



EXTRA = {"BTC": 0.2, "xyz:SP500": 0.3}


def maxed(path):
    u = Setup(path, mids={**MIDS, "xyz:SP500": 50.0})
    return u, lambda now: (dict(EXTRA), [])


def test_the_max_book_adds_its_sleeves_on_top_of_the_capped_stack(tmp_path):
    u, ex = maxed(tmp_path)
    r, _ = u.go(pd.Timestamp("2026-11-08 09:00"), extras=ex, limits=s.LIMITS_MAX)
    q = u.qty()
    assert r["status"] == "traded" and abs(r["hedge_gap"]) < 0.001
    assert q["BTC"] * 100 / 10_000 == pytest.approx(0.2 + 0.2, rel=0.02)          # twice the file's 0.1, plus trend and ML's 0.2
    assert q["xyz:SP500"] * 50 / 10_000 == pytest.approx(0.3, rel=0.02)


def test_a_sleeve_on_a_builder_market_is_not_a_weekend_leg(tmp_path):
    """The macro book holds builder markets all week. Counting them as weekend legs would re-run the cycle every hour and close them on Monday."""
    u, ex = maxed(tmp_path)
    u.go(SUN + 1 * HOUR, extras=ex, limits=s.LIMITS_MAX)
    assert u.go(SUN + 19 * HOUR, extras=ex, limits=s.LIMITS_MAX)[0]["status"] == "watched"
    u.go(SUN + 20 * HOUR + pd.Timedelta(minutes=6), extras=ex, limits=s.LIMITS_MAX)
    assert u.qty()["xyz:AAA"] < 0 and u.qty()["xyz:SP500"] > 0
    assert u.go(SUN + 23 * HOUR, extras=ex, limits=s.LIMITS_MAX)[0]["status"] == "watched"
    held = dict(u.qty())
    lim, _ = u.go(MON + 1 * HOUR, extras=ex, limits=s.LIMITS_MAX, limits_only=True, force=True)
    assert {c: q for c, q in u.qty().items() if c.startswith("xyz:")} == pytest.approx({c: q for c, q in held.items() if c.startswith("xyz:")}, rel=1e-6)
    u.go(MON + 4 * HOUR + pd.Timedelta(minutes=6), extras=ex, limits=s.LIMITS_MAX)
    q = u.qty()
    assert "xyz:AAA" not in q and "xyz:BBB" not in q and q["xyz:SP500"] * 50 / 10_000 == pytest.approx(0.3, rel=0.05)
    assert u.go(MON + 6 * HOUR, extras=ex, limits=s.LIMITS_MAX)[0]["status"] == "watched"


def test_a_missing_or_stale_sleeve_adds_nothing_and_inverted_markets_flip(tmp_path):
    now = pd.Timestamp("2026-11-08 12:00")
    (tmp_path / "trend.json").write_text(json.dumps({"as_of": "2026-11-07", "perps": {"BTC": 0.1, "ETH": -0.05}}), encoding="utf-8")
    (tmp_path / "ml.json").write_text(json.dumps({"as_of": "2026-11-01", "perps": {"BTC": 0.5}}), encoding="utf-8")
    (tmp_path / "macro.json").write_text(json.dumps({"last_signal_day": "2026-11-06", "targets": {"SPY": 0.1, "FXY": 0.2, "BTCUSDT": 0.05}}), encoding="utf-8")
    sl = (("trend", tmp_path / "trend.json"), ("ml", tmp_path / "ml.json"), ("gone", tmp_path / "none.json"))
    out, notes = s.max_extras(now, sl, tmp_path / "macro.json")
    assert out == pytest.approx({"BTC": 0.15, "ETH": -0.05, "xyz:SP500": 0.1, "xyz:JPY": -0.2})
    assert any(n.startswith("ml: targets") for n in notes) and any(n.startswith("gone: no targets") for n in notes)
    out, notes = s.max_extras(now + pd.Timedelta(days=4), sl, tmp_path / "macro.json")
    assert out == {} and any(n.startswith("macro: signal") for n in notes)


def test_the_max_runner_is_wired_into_both_ticks_after_its_limit_pass():
    for f in ("scripts/hl_tick.py", "scripts/fund_tick.py"):
        t = Path(f).read_text(encoding="utf-8")
        assert "maxed=True" in t and t.index("limits_only=True, maxed=True") < t.index("stack_exec.hourly(maxed=True)")



def test_a_stack_that_would_not_fit_is_cut_to_fit_fade_first():
    base = {"as_of": "2026-11-07", "binance_sleeve_perps": {"BTC": 0.5, "ETH": -0.5}, "hype_sleeve": {"spot_HYPE": 0.5, "perp_HYPE": -0.5}}
    fade = {"xyz:AAA": -0.6, "xyz:BBB": 0.6}
    raw = s.stack_targets(base, fade)
    assert s.margin_use(raw, {}) > 1.0
    t, k = s.fit_margin(base, fade, {}, {})
    assert s.margin_use(t, {}) == pytest.approx(s.MARGIN_CAP, abs=1e-3) and 0 < k["fade"] < 1 and k["carry"] == 1.0
    assert t["hype_sleeve"] == {"spot_HYPE": 1.0, "perp_HYPE": -1.0}                          # the hedge is what backs the rest, so it is never cut
    big = {"xyz:AAA": -5.0}
    t, k = s.fit_margin(base, big, {"xyz:SP500": 3.0}, {})
    assert k["fade"] == 0.0 and k["extra"] < 1.0 and s.margin_use(t, {}) <= s.MARGIN_CAP + 1e-9
    t, k = s.fit_margin(base, {"xyz:AAA": -0.01}, {}, {})
    assert k == {"fade": 1.0, "extra": 1.0, "carry": 1.0} and t == s.stack_targets(base, {"xyz:AAA": -0.01})


def test_the_runner_trades_the_fitted_book_and_says_so(tmp_path):
    u, _ = maxed(tmp_path)
    ex = lambda now: ({"xyz:SP500": 2.0}, [])
    u.go(SUN + 1 * HOUR, extras=ex, limits=s.LIMITS_MAX)
    r, _ = u.go(SUN + 20 * HOUR + pd.Timedelta(minutes=6), extras=ex, limits=s.LIMITS_MAX)
    run = json.loads((tmp_path / "last_run.json").read_text(encoding="utf-8"))
    assert run["margin_use"] <= s.MARGIN_CAP + 1e-3 and run["margin_fit"]["fade"] < 1.0
    assert any(n.startswith("cut to fit the margin") for n in run["notes"])


def test_the_lab_sleeve_is_one_fixed_slot_per_family_and_coin(tmp_path, monkeypatch):
    from apex.fund import estate_shadow as es
    monkeypatch.setattr(es, "lab_positions", lambda now, root=None: {"bayesian_trend": {"BTC": 1, "ETH": -1}, "scalp_slayer": {"BTC": 1}, "super_volume": {},
                                                                     "scalper_dd": {"BTC": 0}, "robot_momentum": {"ETH": -1}})
    w, notes = es.lab_extras(pd.Timestamp("2026-11-09"))
    slot = es.LAB_WEIGHT / len(es.LAB) / len(es.LAB_COINS)
    assert w == pytest.approx({"BTC": 2 * slot, "ETH": -2 * slot})
    assert any("coins without fresh bars" in n for n in notes)
    assert "lab=True" in Path("scripts/hl_tick.py").read_text(encoding="utf-8") and 'isolated("stack_lab", stack_lab)' in Path("scripts/fund_tick.py").read_text(encoding="utf-8")


def test_sleeves_moved_needs_a_real_change():
    assert not s.sleeves_moved({"BTC": 0.05}, {"BTC": 0.055})
    assert s.sleeves_moved({"BTC": 0.05}, {"BTC": 0.07})
    assert s.sleeves_moved({"BTC": 0.004}, {"BTC": -0.004})          # a flip trades however small
    assert s.sleeves_moved({}, {"ETH": 0.02}) and s.sleeves_moved({"ETH": 0.02}, {})


def test_a_band_sized_entry_or_exit_is_a_move_at_the_stack_weight():
    """bayes_band at 0.12 never wants more than about 0.012 of equity in a coin, so the drift alone would leave entries and exits to the schedule."""
    assert s.sleeves_moved({}, {"BTC": -0.005}) and s.sleeves_moved({"BTC": -0.005}, {})
    assert not s.sleeves_moved({}, {"BTC": 0.001})                   # under the executioner's band it would place no order anyway
    assert not s.sleeves_moved({"BTC": -0.005}, {"BTC": -0.007})     # a resize still waits for the drift


def test_a_sleeve_that_changes_its_mind_is_traded_within_the_hour(tmp_path):
    """The 4-hour sleeves must not wait for the carry book's 20-hour schedule."""
    u = Setup(tmp_path, mids={**MIDS, "xyz:SP500": 50.0})
    want = {"BTC": 0.2}
    ex = lambda now: (dict(want), [])
    t0 = pd.Timestamp("2026-11-08 09:00")
    assert u.go(t0, extras=ex, limits=s.LIMITS_MAX)[0]["status"] == "traded"
    assert u.go(t0 + HOUR, extras=ex, limits=s.LIMITS_MAX)[0]["status"] == "watched"      # nothing moved
    want["BTC"] = -0.1
    r, _ = u.go(t0 + 2 * HOUR, extras=ex, limits=s.LIMITS_MAX)
    assert r["status"] == "traded" and r["trigger"] == "sleeves"
    assert u.go(t0 + 3 * HOUR, extras=ex, limits=s.LIMITS_MAX)[0]["status"] == "watched"


def test_the_added_sleeves_net_direction_is_capped_in_proportion_and_a_fixed_fade_is_not_cut():
    extra = {"BTC": 0.3, "ETH": -0.1, "xyz:SP500": 0.3, "xyz:EUR": -0.1}
    e, f, k = s.net_caps(extra, {"xyz:AAA": 0.05})
    assert sum(w for c, w in e.items() if not c.startswith("xyz:")) == pytest.approx(s.NET_CRYPTO_CAP)
    assert sum(w for c, w in {**e, "xyz:AAA": f["xyz:AAA"]}.items() if c.startswith("xyz:")) == pytest.approx(s.NET_XYZ_CAP)
    assert e["BTC"] / e["ETH"] == pytest.approx(-3.0) and f["xyz:AAA"] / e["xyz:SP500"] == pytest.approx(0.05 / 0.3)     # proportional
    e, f, k = s.net_caps(extra, {"xyz:AAA": 0.05}, fade_fixed=True)
    assert f == {"xyz:AAA": 0.05} and e["xyz:SP500"] + e["xyz:EUR"] + 0.05 == pytest.approx(s.NET_XYZ_CAP)
    e, f, k = s.net_caps({"BTC": 0.05, "xyz:SP500": -0.08}, {})
    assert k == {"crypto": 1.0, "xyz": 1.0} and e == {"BTC": 0.05, "xyz:SP500": -0.08}
    assert s.net_caps({"xyz:SP500": 0.1}, {"xyz:AAA": 0.3}, fade_fixed=True)[2]["xyz"] == 0.0          # a fixed fade past the cap leaves the sleeves nothing


def test_the_runner_trades_the_capped_sleeves(tmp_path):
    u, ex = maxed(tmp_path)
    u.go(pd.Timestamp("2026-11-08 09:00"), extras=ex, limits=s.LIMITS_MAX, net_cap=(s.NET_CRYPTO_CAP, s.NET_XYZ_CAP))
    q = u.qty()
    assert q["BTC"] * 100 / 10_000 == pytest.approx(0.2 + 0.1, rel=0.02) and q["xyz:SP500"] * 50 / 10_000 == pytest.approx(0.1, rel=0.02)
    run = json.loads((tmp_path / "last_run.json").read_text(encoding="utf-8"))
    assert run["net_cap"] == {"crypto": 0.5, "xyz": pytest.approx(0.333, abs=1e-3)} and run["extra_applied"] == EXTRA    # the raw wants, for sleeves_moved


def test_max_and_lab_are_run_with_the_net_caps_and_max_with_its_margin_target(tmp_path, monkeypatch):
    (tmp_path / "last_run.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(s, "STATE_MAX", tmp_path)
    seen = []
    monkeypatch.setattr(s, "run", lambda **k: seen.append(k) or {})
    s.hourly(maxed=True)
    s.hourly(lab=True)
    s.hourly(capped=True)
    assert seen[0]["margin_target"] == s.MARGIN_TARGET == 0.80 and seen[0]["net_cap"] == (0.10, 0.10) and s.MARGIN_CAP == 0.90
    assert seen[1]["net_cap"] == (0.10, 0.10) and "margin_target" not in seen[1] and "net_cap" not in seen[2]


def test_the_max_book_fits_to_its_target_at_rest():
    base = {"as_of": "2026-11-07", "binance_sleeve_perps": {"BTC": 0.2, "ETH": -0.2}, "hype_sleeve": {"spot_HYPE": 0.5, "perp_HYPE": -0.5}}
    t, k = s.fit_margin(base, {}, {"xyz:SP500": 1.0}, {}, s.MARGIN_TARGET)
    assert s.margin_use(t, {}) == pytest.approx(s.MARGIN_TARGET, abs=1e-3) and 0 < k["extra"] < 1
    t, k2 = s.fit_margin(base, {"xyz:AAA": 0.5}, {"xyz:SP500": 1.0}, {}, s.MARGIN_TARGET, fixed=("fade",))
    assert k2["fade"] == 1.0 and k2["extra"] < k["extra"]                                      # a fixed fade is never cut; the sleeves give way


def test_the_hourly_watch_cuts_a_book_past_the_margin_cap_without_a_25_pct_hype_move(tmp_path, monkeypatch):
    monkeypatch.setattr(og, "MAX_ORDER_EQUITY", 3.0)                          # a synthetic 2.0 sleeve, past the order gate's cap; this test is the margin cut
    u, _ = maxed(tmp_path)
    ex = lambda now: ({"xyz:SP500": 2.0}, [])
    t0 = pd.Timestamp("2026-11-08 09:00")
    u.go(t0, extras=ex, limits=s.LIMITS_MAX)
    sp = u.qty()["xyz:SP500"]
    venue = lambda: s.FundedPaperVenue(tmp_path, lambda: u.mids, lambda: {}, t0)
    assert s.held_margin_use(venue(), hx.PaperSpot(tmp_path), u.mids["HYPE"]) == pytest.approx(s.MARGIN_CAP, abs=0.01)
    u.mids["HYPE"] = 42.0                                                                    # -16 %: under the resize trigger, but the room falls with it
    assert s.held_margin_use(venue(), hx.PaperSpot(tmp_path), 42.0) > s.MARGIN_CAP
    r, _ = u.go(t0 + HOUR, extras=ex, limits=s.LIMITS_MAX, limits_only=True)
    assert r["trigger"].startswith(s.MARGIN_PREFIX) and r["status"] == "traded"
    assert s.held_margin_use(venue(), hx.PaperSpot(tmp_path), 42.0) <= s.MARGIN_CAP + 0.01
    assert u.go(t0 + 2 * HOUR, extras=ex, limits=s.LIMITS_MAX, limits_only=True)[0]["status"] == "watched"
    watch = json.loads((tmp_path / "last_watch.json").read_text(encoding="utf-8"))
    assert 0 < watch["margin_use"] <= s.MARGIN_CAP + 0.01 and u.qty()["xyz:SP500"] < 0.9 * sp            # the sleeve was cut, not only the spot bought back


def test_a_margin_trip_with_no_targets_file_holds_and_does_not_flatten(tmp_path):
    u, _ = maxed(tmp_path)
    ex = lambda now: ({"xyz:SP500": 2.0}, [])
    t0 = pd.Timestamp("2026-11-08 09:00")
    u.go(t0, extras=ex, limits=s.LIMITS_MAX)
    q = u.qty()
    u.targets.write_text("{ damaged", encoding="utf-8")
    u.mids["HYPE"] = 42.0
    assert u.go(t0 + HOUR, extras=ex, limits=s.LIMITS_MAX, limits_only=True)[0]["status"] == "no_targets" and u.qty() == q


def test_the_fade_is_sized_for_a_15_pct_move_at_entry_and_held_at_that_size(tmp_path):
    assert s.fade_stress_scale({"a": 0.6, "b": -0.4}) == pytest.approx(0.04 / 0.15) and s.fade_stress_scale({"a": 0.1}) == 1.0
    u = Setup(tmp_path, mids={**MIDS, "xyz:SP500": 50.0})
    want = {"BTC": 0.05}
    ex = lambda now: (dict(want), [])
    u.go(SUN + 1 * HOUR, extras=ex, limits=s.LIMITS_MAX)
    u.go(SUN + 20 * HOUR + pd.Timedelta(minutes=6), extras=ex, limits=s.LIMITS_MAX)
    legs = {c: q * u.mids[c] / 10_000 for c, q in u.qty().items() if c in ("xyz:AAA", "xyz:BBB")}
    assert legs and s.FADE_STRESS_MOVE * sum(abs(w) for w in legs.values()) <= s.FADE_STRESS_LOSS + 1e-3
    saved = json.loads((tmp_path / "fade_legs.json").read_text(encoding="utf-8"))
    assert saved["sized"] and s.fade_sized(tmp_path, SUN + 23 * HOUR)
    held = {c: u.qty()[c] for c in legs}
    want["xyz:SP500"] = 3.0                                                                  # a sleeve that would need the fade's margin mid-weekend
    r, _ = u.go(SUN + 23 * HOUR, extras=ex, limits=s.LIMITS_MAX)
    run = json.loads((tmp_path / "last_run.json").read_text(encoding="utf-8"))
    assert r["trigger"] == "sleeves" and run["margin_fit"]["fade"] == 1.0 and run["margin_fit"]["extra"] < 1.0
    assert {c: u.qty()[c] for c in legs} == pytest.approx(held)                              # the fade keeps its entry size


def test_a_limit_pass_keeps_the_last_scheduled_margin_cuts(tmp_path, monkeypatch):
    monkeypatch.setattr(og, "MAX_ORDER_EQUITY", 3.0)                          # a synthetic 2.0 sleeve, past the order gate's cap; this test is the margin cut
    u, _ = maxed(tmp_path)
    ex = lambda now: ({"xyz:SP500": 2.0}, [])
    t0 = pd.Timestamp("2026-11-08 09:00")
    u.go(t0, extras=ex, limits=s.LIMITS_MAX)
    fit = json.loads((tmp_path / "last_run.json").read_text(encoding="utf-8"))["margin_fit"]
    assert fit["extra"] < 1.0
    q = u.qty()
    r, _ = u.go(t0 + HOUR, extras=ex, limits=s.LIMITS_MAX, limits_only=True, force=True)
    assert u.qty()["xyz:SP500"] == pytest.approx(q["xyz:SP500"], rel=0.01)                   # not traded back to the uncut 2.0, which is 400
    after = json.loads((tmp_path / "last_run.json").read_text(encoding="utf-8"))["margin_fit"]
    assert (after["extra"], after["carry"]) == (fit["extra"], fit["carry"])


def test_a_skipped_sleeve_coin_is_not_recorded_as_applied_and_is_retried(tmp_path):
    u = Setup(tmp_path)
    ex = lambda now: ({"BTC": 0.2, "xyz:NOPE": 0.05}, [])                                     # no price for it on the venue
    t0 = pd.Timestamp("2026-11-08 09:00")
    r, _ = u.go(t0, extras=ex, limits=s.LIMITS_MAX)
    assert r["status"] == "traded" and "xyz:NOPE" in r["skipped"]
    assert json.loads((tmp_path / "last_run.json").read_text(encoding="utf-8"))["extra_applied"] == {"BTC": 0.2}
    assert s.applied_extras({"skipped": {"BTC:clip": "clipped", "ETH": "below venue minimum 10"}}, {"BTC": 0.5, "ETH": 0.02}, {"ETH": 0.01}) == {"BTC": 0.5, "ETH": 0.01}
    u.mids["xyz:NOPE"] = 20.0
    r, _ = u.go(t0 + HOUR, extras=ex, limits=s.LIMITS_MAX)
    assert r["trigger"] == "sleeves" and u.qty()["xyz:NOPE"] * 20 / 10_000 == pytest.approx(0.05, rel=0.05)


def test_stack_max_runs_eight_parts_and_keeps_the_fade_before_the_sleeves(tmp_path, monkeypatch):
    (tmp_path / "last_run.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(s, "STATE_MAX", tmp_path)
    seen = []
    monkeypatch.setattr(s, "run", lambda **k: seen.append(k) or {})
    s.hourly(maxed=True)
    k = seen[0]
    assert k["targets_path"] == s.TARGETS_N and k["extras"] is s._max_all_extras and k["cut_order"] == ("extra", "fade", "carry")
    base = {"as_of": "2026-11-07", "binance_sleeve_perps": {"BTC": 0.2, "ETH": -0.2}, "hype_sleeve": {"spot_HYPE": 0.5, "perp_HYPE": -0.5}}
    fade, extra = {"xyz:SP500": -0.3}, {"xyz:GOLD": 3.0}
    _, k1 = s.fit_margin(base, fade, extra, {}, 0.5, order=s.MAX_CUT_ORDER)
    _, k2 = s.fit_margin(base, fade, extra, {}, 0.5)
    assert k1["fade"] >= k2["fade"] and k1["extra"] <= k2["extra"]


def test_stack_max_extras_add_bayes_band(monkeypatch):
    import apex.fund.estate_shadow as es
    monkeypatch.setattr(s, "max_extras", lambda now: ({"BTC": 0.1}, ["m"]))
    monkeypatch.setattr(es, "bayes_band_extras", lambda now, weight: ({"BTC": 0.01, "ETH": -0.01}, ["b"]))
    w, notes = s._max_all_extras(pd.Timestamp("2026-11-09"))
    assert w == {"BTC": 0.11, "ETH": -0.01} and notes == ["m", "b"]


# The testnet copy (apex/live/stack_testnet.py), against a stand-in exchange and info endpoint: nothing here reaches a network.
import requests

from apex.desk.execution import VENUE_SKIP, Order, PaperVenue, is_venue_skip
from apex.live import stack_testnet as tn
from apex.live import order_gate as og

TESTNET = "https://api.hyperliquid-testnet.xyz"
TN_MIDS = {"HYPE": 51.0, "BTC": 120.0, "ETH": 11.0}           # the testnet's own prices, unlike the mainnet's
KEYS = {"HL_TESTNET_ADDRESS": "0xabc", "HL_TESTNET_KEY": "0x" + "1" * 64, "APEX_STACK_TESTNET": "stack_c"}
SAT = pd.Timestamp("2026-11-08 09:00")


class FakeEx:
    """ccxt's hyperliquid as the testnet copy uses it. A market order fills at once, 3 bp through the price sent, at a 4.5 bp fee."""

    def __init__(self, coins=("BTC", "ETH", "HYPE"), spot=True, url=TESTNET):
        self.urls = {"api": {"public": url, "private": url}}
        self.options = {"sandboxMode": True}
        self.markets = {f"{c}/USDC:USDC": {"swap": True, "quote": "USDC", "base": c, "active": True} for c in coins}
        if spot:
            self.markets["HYPE/USDC"] = {"spot": True, "quote": "USDC", "base": "HYPE"}
        self.pos, self.sent, self.open, self.fills = {}, [], [], []
        self.spot = {"USDC": 5_000.0, "HYPE": 0.0}

    def load_markets(self):
        return self.markets

    def amount_to_precision(self, sym, q):
        return f"{q:.6f}"

    def price_to_precision(self, sym, p):
        return f"{p:.6f}"

    def fetch_balance(self, params=None):
        return {"USDC": {"total": self.spot["USDC"], "free": self.spot["USDC"]}, "HYPE": {"total": self.spot["HYPE"]}}

    def fetch_open_orders(self, *a, **k):
        return list(self.open)

    def create_order(self, sym, kind, side, amount, price, params):
        assert kind == "market" and params["slippage"] == "0.005" and params["clientOrderId"].startswith("0x")
        sgn = 1 if side == "buy" else -1
        avg = price * (1 + sgn * 3e-4)
        self.sent.append(sym)
        if sym == "HYPE/USDC":
            self.spot["HYPE"] += sgn * amount
            self.spot["USDC"] -= sgn * amount * avg
        else:
            c = sym.split("/")[0]
            self.pos[c] = self.pos.get(c, 0.0) + sgn * amount
        self.fills.append({"coin": "@107" if sym == "HYPE/USDC" else sym.split("/")[0], "sz": str(amount), "side": "B" if sgn > 0 else "A",
                           "cloid": params["clientOrderId"], "oid": len(self.sent), "tid": len(self.sent),
                           "time": int(pd.Timestamp.now(tz="UTC").timestamp() * 1000), "fee": "0", "feeToken": "USDC"})
        return {"id": str(len(self.sent)), "filled": amount, "average": avg, "fee": {"cost": amount * avg * 4.5e-4}}


class Resp:
    def __init__(self, j):
        self.j = j

    def raise_for_status(self):
        pass

    def json(self):
        return self.j


def fake_info(ex, listed=("BTC", "ETH", "HYPE")):
    """The testnet's info endpoint over the stand-in exchange, with no builder dex. Any other URL fails the test."""
    def post(url, json, timeout):
        assert url == TESTNET + "/info", url
        t = json["type"]
        if t == "meta":
            if json.get("dex") == "xyz":
                raise requests.HTTPError("no builder dex on this testnet")
            return Resp({"universe": [{"name": n} for n in listed]})
        if t == "allMids":
            return Resp({k: str(v) for k, v in TN_MIDS.items()})
        if t == "clearinghouseState":
            return Resp({"marginSummary": {"accountValue": "10000"}, "assetPositions": [{"position": {"coin": c, "szi": str(q)}} for c, q in ex.pos.items() if q]})
        if t == "userFillsByTime":                              # startTime is inclusive, as on the venue (OMS M6 prunes ids older than it)
            return Resp([f for f in ex.fills if int(f.get("time", 0)) >= int(json.get("startTime", 0))])
        if t == "spotClearinghouseState":                       # the spot wallet, apart from the stand-in's spot leg (ex.spot)
            return Resp({"balances": [{"coin": "USDC", "total": str(getattr(ex, "spot_wallet_usdc", 0.0))}]})
        if t == "activeAssetData":                              # the leverage set for one market (ex.lev), cross unless the test says so
            return Resp({"leverage": {"type": getattr(ex, "lev_type", "cross"), "value": getattr(ex, "lev", {}).get(json["coin"], 10)}})
        if t == "l2Book":                                       # a deep book at the testnet's mid, unless the test gives its own (ex.books)
            m = float(TN_MIDS.get(json["coin"], 100.0))
            book = getattr(ex, "books", {}).get(json["coin"])
            return Resp({"coin": json["coin"], "levels": book if book is not None else
                         [[{"px": str(m * 0.9999), "sz": "1000000", "n": 1}], [{"px": str(m * 1.0001), "sz": "1000000", "n": 1}]]})
        raise AssertionError(t)
    return post


def tn_run(tmp_path, ex, now=SAT, env=KEYS, run_fn=None):
    state = tmp_path / "stack_c"
    targets = tmp_path / "targets.json"
    targets.parent.mkdir(parents=True, exist_ok=True)
    targets.write_text(json.dumps(BASE), encoding="utf-8")
    args = {"state": state, "targets_path": targets, "extras": lambda n: ({"xyz:AAA": 0.1}, [])}
    return tn.run_testnet("stack_c", args, run_fn or s.run, now=now, env=env, post=fake_info(ex), exchange=ex,
                          mids_fn=lambda: MIDS, rates_fn=lambda: {c: 0.0 for c in MIDS})


def tn_open(tmp_path, ex, env=KEYS):
    return tn.open_venue("stack_c", tmp_path / "stack_c" / "testnet", SAT, env, fake_info(ex), ex, lambda: MIDS, lambda: {})


def test_the_testnet_switch_is_off_by_default_and_names_one_runner(tmp_path, monkeypatch):
    assert tn.runner({}) is None and tn.runner({"APEX_STACK_TESTNET": "stack_maxx"}) is None and tn.runner({"APEX_STACK_TESTNET": " stack_max "}) == "stack_max"
    assert tn.one_pass({})["status"] == "off" and tn.one_pass({"APEX_STACK_TESTNET": "mainnet"})["status"] == "off"
    seen, calls = [], []
    monkeypatch.setattr(s, "run", lambda **k: seen.append(k) or {"status": "traded"})
    monkeypatch.setattr(tn, "run_testnet", lambda name, kw, run_fn, **k: calls.append((name, kw)) or {"status": "traded", "testnet": {"status": "ok"}})
    assert "testnet" not in s.hourly(capped=True)                                   # no switch in the environment
    assert "testnet" not in s.hourly(capped=True, env={"APEX_STACK_TESTNET": "stack_max"})
    assert not calls and len(seen) == 2
    out = s.hourly(capped=True, env={"APEX_STACK_TESTNET": "stack_c"})
    assert out["status"] == "traded" and out["testnet"]["status"] == "ok" and calls[0][0] == "stack_c" and calls[0][1]["state"] == s.STATE_C
    assert len(seen) == 3                                                           # the paper book ran as well

    def boom(*a, **k):
        raise ValueError("testnet down")
    monkeypatch.setattr(tn, "run_testnet", boom)
    out = s.hourly(capped=True, env={"APEX_STACK_TESTNET": "stack_c"})
    assert out["status"] == "traded" and out["testnet"]["status"] == "error" and "paper only" in out["testnet"]["reason"]


def test_without_keys_the_copy_does_not_start_and_says_so(tmp_path):
    ex = FakeEx()
    r = tn_run(tmp_path, ex, env={"APEX_STACK_TESTNET": "stack_c"})
    assert r["status"] == "fallback_paper" and "HL_TESTNET_ADDRESS" in r["reason"] and not ex.sent
    assert not (tmp_path / "stack_c" / "testnet" / tn.REFUSED).exists()          # a missing key is not a mismatch: nothing to clear by hand


def test_a_testnet_copy_trades_listed_legs_records_fills_and_keeps_missing_markets_on_a_shadow(tmp_path, monkeypatch):
    monkeypatch.setattr(tn, "PAPER_ON_TESTNET", frozenset())      # the real-HYPE path, as when the testnet spot is a market again
    ex = FakeEx()
    r = tn_run(tmp_path, ex)
    assert r["status"] == "traded" and r["venue"] == "hyperliquid-testnet" and r["testnet"]["status"] == "ok"
    assert set(ex.sent) == {"BTC/USDC:USDC", "ETH/USDC:USDC", "HYPE/USDC:USDC", "HYPE/USDC"}          # no builder market reached the testnet
    shadow = json.loads((tmp_path / "stack_c" / "testnet" / "shadow" / "paper_venue.json").read_text(encoding="utf-8"))
    assert shadow["qty"]["xyz:AAA"] > 0 and "xyz:AAA" not in ex.pos
    st = json.loads((tmp_path / "stack_c" / "testnet" / tn.STATUS).read_text(encoding="utf-8"))
    assert st["shadow_legs"] == ["xyz:AAA"] and {"BTC", "ETH", "HYPE"} <= set(st["real_legs"]) and st["spot"] == "testnet"
    fills = [json.loads(x) for x in (tmp_path / "stack_c" / tn.FILLS).read_text(encoding="utf-8").splitlines()]
    btc = next(f for f in fills if f["coin"] == "BTC")
    assert btc["ok"] and btc["mid"] == 120.0 and btc["slippage_bp"] == pytest.approx(3.0, abs=0.01) and btc["fee_bp"] == pytest.approx(4.5, abs=0.01)
    assert btc["filled"] > 0 and btc["avg_px"] == pytest.approx(120.036) and btc["cloid"].startswith("0x")
    assert any(f["kind"] == "spot" and f["ok"] for f in fills) and not any(f["coin"].startswith("xyz:") for f in fills)
    sh = [json.loads(x) for x in (tmp_path / "stack_c" / "testnet" / tn.SHADOW_FILLS).read_text(encoding="utf-8").splitlines()]
    assert [f["coin"] for f in sh] == ["xyz:AAA"]
    owned = json.loads((tmp_path / "stack_c" / "testnet" / tn.OWNED).read_text(encoding="utf-8"))
    assert owned["perp"] == pytest.approx(ex.pos) and owned["spot"] == pytest.approx(ex.spot["HYPE"]) and len(owned["cloids"]) == len(ex.sent)
    assert not (tmp_path / "stack_c" / "paper_venue.json").exists()               # the copy keeps to its own folder
    again = tn_run(tmp_path, ex, now=SAT + HOUR)                                    # what it left is its own, so it starts again
    assert again["testnet"]["status"] == "ok" and again["status"] == "watched"


def test_every_order_checks_the_testnet_url_and_a_mainnet_url_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(tn, "PAPER_ON_TESTNET", frozenset())      # the real-HYPE path, as when the testnet spot is a market again
    ex = FakeEx()
    venue, spot = tn_open(tmp_path, ex)
    o = Order("BTC", 1, 1.0, False, 120.0, "0x01")
    ex.urls["api"]["private"] = "https://api.hyperliquid.xyz"
    with pytest.raises(RuntimeError, match="testnet"):
        venue.submit(o)
    with pytest.raises(RuntimeError, match="testnet"):
        spot.trade(1, 1.0, 51.0, "0x02")
    ex.urls["api"]["private"] = TESTNET
    ex.options["sandboxMode"] = False                                               # ccxt would sign for the mainnet
    with pytest.raises(RuntimeError, match="sandbox"):
        venue.submit(o)
    assert not ex.sent
    main = FakeEx(url="https://api.hyperliquid.xyz")
    r = tn_run(tmp_path / "m", main)
    assert r["status"] == "refused" and "REFUSED" in r["reason"] and not main.sent
    assert (tmp_path / "m" / "stack_c" / "testnet" / tn.REFUSED).exists()
    good = FakeEx()
    r = tn_run(tmp_path / "m", good)                                                # held until the owner clears it, even once the URL is right
    assert r["status"] == "refused" and "earlier refusal" in r["reason"] and not good.sent


def test_a_foreign_or_stale_position_refuses_start(tmp_path, monkeypatch):
    monkeypatch.setattr(tn, "PAPER_ON_TESTNET", frozenset())      # the real-HYPE path, as when the testnet spot is a market again
    ex = FakeEx()
    ex.pos = {"BTC": 0.5}                                                           # never opened by this runner
    r = tn_run(tmp_path / "a", ex)
    assert r["status"] == "refused" and "BTC held 0.5" in r["reason"] and not ex.sent
    ex = FakeEx()
    ex.spot["HYPE"] = 3.0
    assert tn_run(tmp_path / "b", ex)["status"] == "refused"                       # spot HYPE it did not buy
    ex = FakeEx()
    ex.open = [{"clientOrderId": "0xzz"}]
    assert "open order" in tn_run(tmp_path / "c", ex)["reason"]
    d = tmp_path / "d" / "stack_c" / "testnet"                                       # a stale snapshot: a cycle stopped after its orders went out
    d.mkdir(parents=True)
    (d / tn.OWNED).write_text(json.dumps({"perp": {"BTC": 0.1}, "spot": 0.0, "cloids": ["0xaa"], "at_ms": 0}), encoding="utf-8")
    ex = FakeEx()
    ex.pos = {"BTC": 0.5}
    ex.fills = [{"coin": "BTC", "sz": "0.4", "side": "B", "cloid": "0xAA", "oid": 9, "tid": 9, "time": 1, "fee": "0"}]
    assert tn_open(tmp_path / "d", ex)                                               # its own fills explain the change
    ex.fills[0]["cloid"] = "0xbb"
    with pytest.raises(tn.Refused, match="BTC held 0.5, this runner left 0.1"):
        tn_open(tmp_path / "d", ex)                                                  # someone else's do not


def test_the_hype_hedge_stays_on_the_shadow_while_testnet_spot_is_not_a_market():
    assert "HYPE" in tn.PAPER_ON_TESTNET


def test_a_limit_pass_given_rates_closes_a_weekend_leg_paying_the_emergency_rate(tmp_path):
    """The fast watch passes the funding rates it read; the limit pass then closes the paying leg as the hourly pass would, and nothing else."""
    u = Setup(tmp_path)
    u.go(SUN + 1 * HOUR)
    u.go(SUN + 20 * HOUR + pd.Timedelta(minutes=6))
    q = u.qty()
    assert q["xyz:BBB"] > 0 and q["xyz:AAA"] < 0
    t = SUN + 20 * HOUR + pd.Timedelta(minutes=30)
    assert u.go(t, limits_only=True)[0]["status"] == "watched"                                    # no rates given: nothing to act on
    assert u.go(t, limits_only=True, rates={"xyz:BBB": 0.001})[0]["status"] == "watched"          # under the emergency rate
    r, _ = u.go(t, limits_only=True, rates={"xyz:BBB": 0.02, "xyz:AAA": 0.02})                     # BBB is long and pays; AAA is short and is paid
    after = u.qty()
    assert r["trigger"].startswith(s.EMERGENCY_PREFIX) and "xyz:BBB" not in after
    assert after["xyz:AAA"] == pytest.approx(q["xyz:AAA"], rel=0.05)
    assert "xyz:BBB" not in json.loads((tmp_path / "fade_legs.json").read_text(encoding="utf-8"))["targets"]
    u.go(SUN + 21 * HOUR)
    assert "xyz:BBB" not in u.qty()                                                                # not opened again by the hourly pass


def test_the_hourly_pass_waits_for_the_lock_and_never_runs_beside_the_fast_watch(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(s, "run", lambda **k: seen.append(k) or {})
    monkeypatch.setattr(s, "LOCK_WAIT_S", 0)
    with s.state_lock():
        with pytest.raises(s.Locked):
            s.hourly(capped=True)
    assert seen == []
    s.hourly(capped=True)
    assert len(seen) == 1 and not s.LOCK.exists()


def test_a_testnet_resize_under_the_venue_minimum_is_skipped_not_sent(tmp_path):
    from apex.desk.execution import Order
    v = tn.StackTestnetVenue.__new__(tn.StackTestnetVenue)
    v.state = tmp_path / "testnet"
    v.state.mkdir()
    v.real_coin = lambda c: True
    v.guard = lambda: (_ for _ in ()).throw(AssertionError("nothing may be sent"))
    f = v.submit(Order("AAVE", 1, 0.02, False, 300.0, "0xabc"))      # $6
    assert not f.ok and f.filled_qty == 0.0 and f.error.startswith(VENUE_SKIP) and (tmp_path / tn.SKIPPED).exists()


def test_a_small_partial_reduction_is_skipped_but_a_full_close_is_sent(tmp_path):
    from apex.desk.execution import Order
    v = tn.StackTestnetVenue.__new__(tn.StackTestnetVenue)
    v.state = tmp_path / "testnet"
    v.state.mkdir()
    v.real_coin = lambda c: True
    v.real_account = lambda: (1000.0, {"AAVE": -0.05})
    sent = []
    v.guard = lambda: sent.append(1) or (_ for _ in ()).throw(RuntimeError("stop here"))
    f = v.submit(Order("AAVE", 1, 0.02, True, 300.0, "0x1"))                          # part of the position, $6: skipped at submit
    assert not f.ok and f.error.startswith(VENUE_SKIP) and not sent
    with pytest.raises(RuntimeError):
        v.submit(Order("AAVE", 1, 0.05, True, 300.0, "0x2"))                           # all of it: goes to the venue
    assert sent


def test_an_order_past_the_venues_size_limit_is_a_venue_skip_and_lowers_leverage_only_with_the_owners_switch(tmp_path, monkeypatch):
    """AVAX and ICP, 2026-11-17 06:52: about $10,000 is all the testnet lets a 10x position hold. Not a fault of the system: a skip.
    With the owner's switch on, that market's leverage goes one notch down and the order goes again next cycle."""
    from apex.desk.execution import is_venue_skip
    from apex.live import testnet_check as tc
    switch = tmp_path / "LEVERAGE_AUTO"
    monkeypatch.setattr(tc, "LEVERAGE_SWITCH", switch)

    class Tiered(FakeEx):
        lev = {"ETH": 10}
        set = []

        def set_leverage(self, lev, sym, params):
            assert params == {"marginMode": "cross"}
            self.set.append((lev, sym))
            self.lev = {**self.lev, sym.split("/")[0]: lev}

        def create_order(self, sym, kind, side, amount, price, params):
            if sym.startswith("ETH/") and self.lev["ETH"] > 5 and not params["reduceOnly"]:
                raise ValueError('hyperliquid {"statuses":[{"error":"Order would exceed maximum position size for current leverage. Reduce leverage to increase maximum position size. asset=4"}]}')
            return super().create_order(sym, kind, side, amount, price, params)
    ex = Tiered()
    v, _ = tn_open(tmp_path, ex)
    f = v.submit(Order("ETH", 1, 5.0, False, 11.0, "0x0"))
    assert not f.ok and is_venue_skip(f) and "switch" in f.error and not ex.set       # switch off: skipped, nothing changed on the account
    switch.write_text("on", encoding="utf-8")
    f = v.submit(Order("ETH", 1, 5.0, False, 11.0, "0x1"))
    assert not f.ok and is_venue_skip(f) and "5x" in f.error and ex.set == [(5, "ETH/USDC:USDC")]
    assert v.real_coin("ETH") and not v.no_book()                                 # still a real market: nothing goes to the shadow
    assert v.submit(Order("ETH", 1, 5.0, False, 11.0, "0x2")).ok                  # the next cycle's order fits
    ex.lev, ex.lev_type = {"ETH": 10}, "isolated"                                # an isolated market is left alone; still the venue's limit
    f = v.submit(Order("ETH", 1, 5.0, False, 11.0, "0x3"))
    assert not f.ok and is_venue_skip(f) and len(ex.set) == 1
    ex.lev, ex.lev_type = {"ETH": 1}, "cross"                                    # nothing below 1x
    assert v.lower_leverage("ETH", "ETH/USDC:USDC") == (None, "already at 1x")


def test_the_testnet_signer_sends_a_leverage_cut_only_with_the_owners_switch(tmp_path, monkeypatch):
    from apex.live import testnet_check as tc
    switch = tmp_path / "LEVERAGE_AUTO"
    monkeypatch.setattr(tc, "LEVERAGE_SWITCH", switch)
    cut = {"type": "updateLeverage", "asset": 4, "isCross": True, "leverage": 5}
    assert not tc.leverage_cut_allowed(cut)
    switch.write_text("on", encoding="utf-8")
    assert tc.leverage_cut_allowed(cut)
    assert not tc.leverage_cut_allowed({**cut, "isCross": False}) and not tc.leverage_cut_allowed({**cut, "leverage": 50})
    assert not tc.leverage_cut_allowed({"type": "usdSend"}) and not tc.leverage_cut_allowed({"type": "withdraw3"}) and not tc.leverage_cut_allowed(None)


def test_a_simulated_leg_returns_to_the_account_when_its_testnet_book_can_take_it(tmp_path, monkeypatch):
    """BTC sat in simulation from 2026-11-15 although its testnet book was working: once on the shadow, a leg stayed until the strategy closed it."""
    monkeypatch.setattr(s, "margin_modes", lambda *a, **k: {"ETH": {"mode": "cross", "lev": 20}})
    ex = FakeEx()
    v, _ = tn_open(tmp_path, ex)
    v.listed.discard("ETH")                                                       # as after a no-book mark: the shadow holds the leg
    v._m = None
    assert v.submit(Order("ETH", -1, 5.0, False, MIDS["ETH"], "0x1")).ok and v.shadow.s["qty"]["ETH"] == -5.0 and not v.real_coin("ETH")
    (v.state / tn.NO_BOOK).write_text(json.dumps({"ETH": (pd.Timestamp.now(tz="UTC").tz_localize(None) - pd.Timedelta(minutes=30)).isoformat()}), encoding="utf-8")
    assert v.readmit() == [] and not v.real_coin("ETH")                           # too soon after its order found nobody
    later = pd.Timestamp.now(tz="UTC").tz_localize(None) + pd.Timedelta(hours=tn.READMIT_WAIT_H + 1)
    ex.books = {"ETH": [[{"px": str(TN_MIDS["ETH"] * 0.9999), "sz": "0.01", "n": 1}], [{"px": str(TN_MIDS["ETH"] * 1.0001), "sz": "0.01", "n": 1}]]}
    assert v.readmit(later) == []                                                 # a book that cannot take half the leg: it stays simulated
    near = MIDS["ETH"] * 1.02                                                     # a working book, priced within 5 % of mainnet
    ex.books = {"ETH": [[{"px": str(near * 0.9999), "sz": "1000000", "n": 1}], [{"px": str(near * 1.0001), "sz": "1000000", "n": 1}]]}
    assert v.readmit(later) == ["ETH"]
    assert v.real_coin("ETH") and "ETH" not in v.no_book(later)
    assert v.shadow.s["qty"]["ETH"] == -5.0 and "ETH" not in v.account()[1]       # the paper leg stays until the account holds it (lane A 5)
    assert v.mids()["ETH"] == TN_MIDS["ETH"]                                      # priced on the testnet again
    ex.books = {}                                                                 # the stand-in's usual book, at its own mid
    assert v.submit(Order("ETH", -1, 5.0, False, TN_MIDS["ETH"], "0x2")).ok and ex.sent[-1] == "ETH/USDC:USDC"   # and opened for real
    assert v.settle_returns() == (["ETH"], [], []) and not v.shadow.s["qty"].get("ETH") and v.real_coin("ETH")
    lines = [json.loads(x) for x in (v.state / tn.SHADOW_FILLS).read_text(encoding="utf-8").splitlines()]
    assert lines[-1]["coin"] == "ETH" and lines[-1]["reduce_only"] and "back to the account" in lines[-1]["note"]
    assert v.readmit(later) == []                                                 # nothing left in simulation that the testnet lists


def test_a_part_filled_leg_asks_the_next_hours_to_trade_and_stops_after_three(tmp_path):
    """A $9,000 leg in a market resting $4,500 a side fills in two or three hourly slices instead of waiting for the next signal change."""
    class Half(FakeEx):
        def create_order(self, sym, kind, side, amount, price, params):
            r = super().create_order(sym, kind, side, amount, price, params)
            return {**r, "filled": amount / 2} if sym.startswith("ETH/") else r
    ex = Half()
    v, _ = tn_open(tmp_path, ex)
    assert v.submit(Order("ETH", 1, 4.0, False, TN_MIDS["ETH"], "0x1")).filled_qty == 2.0 and v.partial == {"ETH"}
    assert v.submit(Order("BTC", 1, 1.0, False, TN_MIDS["BTC"], "0x2")).ok and v.partial == {"ETH"}       # a whole fill is not one
    assert v.submit(Order("ETH", -1, 1.0, True, TN_MIDS["ETH"], "0x3")).ok and v.partial == {"ETH"}       # nor is a reduction
    seen = []

    def run_fn(**k):
        seen.append(bool(k.get("force")))
        k["built"][0].__dict__.setdefault("partial", set()).update(part)
        return {"status": "traded", "cycle": "c", "ran": "r"}
    state = tmp_path / "stack_c"
    part = {"ETH"}
    for _ in range(5):
        tn.run_testnet("stack_c", {"state": state}, run_fn, now=SAT, env=KEYS, post=fake_info(ex), exchange=ex, mids_fn=lambda: MIDS, rates_fn=lambda: {})
    assert seen == [False, True, True, False, False]                 # asked for twice more, then left alone: three hours in all
    assert json.loads((state / "testnet" / tn.PARTIAL).read_text())["ETH"] == 5
    part = set()
    tn.run_testnet("stack_c", {"state": state}, run_fn, now=SAT, env=KEYS, post=fake_info(ex), exchange=ex, mids_fn=lambda: MIDS, rates_fn=lambda: {})
    assert json.loads((state / "testnet" / tn.PARTIAL).read_text()) == {}           # filled whole: the count starts again next time
    tn.run_testnet("stack_c", {"state": state}, run_fn, limits_only=True, now=SAT, env=KEYS, post=fake_info(ex), exchange=ex, mids_fn=lambda: MIDS, rates_fn=lambda: {})
    assert seen[-2:] == [False, False]


def test_a_market_priced_far_from_mainnet_or_isolated_stays_simulated(tmp_path, monkeypatch):
    modes = {"ETH": {"mode": "cross", "lev": 20}}
    monkeypatch.setattr(s, "margin_modes", lambda *a, **k: modes)
    ex = FakeEx()
    v, _ = tn_open(tmp_path, ex)
    v.listed.discard("ETH")
    v._m = None
    assert v.submit(Order("ETH", 1, 5.0, False, MIDS["ETH"], "0x1")).ok
    far = MIDS["ETH"] * 1.2                                                       # HYPE on the testnet, 2026-11-17: 47 % from mainnet
    ex.books = {"ETH": [[{"px": str(far * 0.9999), "sz": "1000000", "n": 1}], [{"px": str(far * 1.0001), "sz": "1000000", "n": 1}]]}
    assert v.readmit() == []
    near = MIDS["ETH"] * 1.02
    ex.books = {"ETH": [[{"px": str(near * 0.9999), "sz": "1000000", "n": 1}], [{"px": str(near * 1.0001), "sz": "1000000", "n": 1}]]}
    v.iso_only = {"ETH"}
    assert v.readmit() == []
    v.iso_only = set()
    modes["ETH"] = {"mode": "strictIsolated", "lev": 3}                           # isolated-only on mainnet (W, CASHCAT): balance_real keeps it on
    assert v.readmit() == []                                                      # the shadow, so bringing it back would only churn
    modes.clear()
    assert v.readmit() == []                                                      # the modes unreadable: nothing moves
    modes["ETH"] = {"mode": "cross", "lev": 20}
    assert v.readmit() == ["ETH"]                                                 # the same book in a cross-margin market: back


def test_a_testnet_market_with_no_book_goes_to_the_paper_shadow_for_a_day_unless_it_is_held(tmp_path):
    class NoBids(FakeEx):
        def create_order(self, sym, kind, side, amount, price, params):
            if sym.startswith("ETH/"):
                raise ValueError('hyperliquid {"statuses":[{"error":"Order could not immediately match against any resting orders. asset=95"}]}')
            return super().create_order(sym, kind, side, amount, price, params)
    ex = NoBids()
    v, _ = tn_open(tmp_path, ex)
    assert v.real_coin("ETH") and not v.no_book(SAT)
    f = v.submit(Order("ETH", -1, 5.0, False, 11.0, "0x1"))
    assert not f.ok and v.no_book() == {"ETH"}
    v, _ = tn_open(tmp_path, ex)                                                  # the next hour
    assert not v.real_coin("ETH") and v.real_coin("BTC") and v.mids()["ETH"] == MIDS["ETH"]      # on the shadow, at the mainnet price
    assert v.submit(Order("ETH", -1, 5.0, False, MIDS["ETH"], "0x2")).ok and "ETH/USDC:USDC" not in ex.sent[1:]
    later = pd.Timestamp.now() + pd.Timedelta(hours=tn.NO_BOOK_HOURS + 30)        # local or UTC, well past the day
    assert not v.no_book(later)
    v.listed.add("BTC")
    assert v.drop_no_book({"BTC": 1.0}) == set()                                  # nothing marked for BTC
    (v.state / tn.NO_BOOK).write_text(json.dumps({"BTC": pd.Timestamp.now(tz="UTC").tz_localize(None).isoformat()}), encoding="utf-8")
    assert v.drop_no_book({"BTC": 1.0}) == set() and v.real_coin("BTC")           # held for real: it stays where it is
    assert v.drop_no_book({}) == {"BTC"}



def test_a_testnet_market_priced_away_from_its_oracle_goes_to_the_shadow_like_one_with_no_book(tmp_path):
    class Away(FakeEx):
        def create_order(self, sym, kind, side, amount, price, params):
            if sym.startswith("ETH/"):
                raise ValueError('hyperliquid {"statuses":[{"error":"Price too far from oracle asset=3"}]}')
            return super().create_order(sym, kind, side, amount, price, params)
    v, _ = tn_open(tmp_path, Away())
    assert not v.submit(Order("ETH", -1, 5.0, False, 11.0, "0x1")).ok and v.no_book() == {"ETH"}

# ---- funding stop: a held perp leg paying FUNDING_STOP_RATE against it for two hourly prints is cut and held out

FS_T0 = pd.Timestamp("2026-11-10 09:06")


def test_the_funding_stop_needs_two_hourly_prints_not_one(tmp_path):
    pos = {"INIT": -500.0, "BTC": 1.0}
    hot = {"INIT": -0.0022, "BTC": 0.0}                                               # shorts pay a negative rate
    assert s.funding_stop_update(tmp_path, FS_T0, pos, hot) == ({}, [])
    assert s.funding_stop_update(tmp_path, FS_T0 + pd.Timedelta(minutes=50), pos, hot) == ({}, [])     # the same hour is the same print
    stopped, new = s.funding_stop_update(tmp_path, FS_T0 + HOUR, pos, hot)
    assert new == ["INIT"] and set(stopped) == {"INIT"} and stopped["INIT"]["side"] == -1
    assert s.stop_note("INIT", stopped["INIT"]) == "funding stop: INIT at -0.22 %/h"
    assert json.loads((tmp_path / s.FUNDING_STOP).read_text(encoding="utf-8"))["stopped"]["INIT"]["rate"] == -0.0022


def test_a_print_under_the_rate_or_a_gap_hour_restarts_the_count(tmp_path):
    pos = {"INIT": -500.0}
    s.funding_stop_update(tmp_path, FS_T0, pos, {"INIT": -0.0022})
    s.funding_stop_update(tmp_path, FS_T0 + HOUR, pos, {"INIT": -0.0009})               # under 0.1 %
    assert s.funding_stop_update(tmp_path, FS_T0 + 2 * HOUR, pos, {"INIT": -0.0022})[1] == []
    assert s.funding_stop_update(tmp_path, FS_T0 + 4 * HOUR, pos, {"INIT": -0.0022})[1] == []      # hour 3 was not read
    assert s.funding_stop_update(tmp_path, FS_T0 + 5 * HOUR, pos, {"INIT": -0.0022})[1] == ["INIT"]
    assert s.funding_stop_update(tmp_path / "long", FS_T0, {"INIT": 500.0}, {"INIT": -0.0022}) == ({}, [])   # a long is paid by it


def test_a_stop_is_released_only_after_24_hours_under_half_the_rate(tmp_path):
    pos = {"INIT": -500.0}
    s.funding_stop_update(tmp_path, FS_T0, pos, {"INIT": -0.0022})
    s.funding_stop_update(tmp_path, FS_T0 + HOUR, pos, {"INIT": -0.0022})
    flat = {}
    t = FS_T0 + 2 * HOUR
    s.funding_stop_update(tmp_path, t, flat, {"INIT": -0.0004})                         # under 0.05 %: calm from here
    s.funding_stop_update(tmp_path, t + 10 * HOUR, flat, {"INIT": -0.0006})             # back over half the rate: the clock restarts
    s.funding_stop_update(tmp_path, t + 11 * HOUR, flat, {"INIT": -0.0004})
    assert "INIT" in s.funding_stop_update(tmp_path, t + 34 * HOUR, flat, {"INIT": -0.0001})[0]       # 23 h calm
    assert "INIT" in s.funding_stop_update(tmp_path, t + 35 * HOUR, flat, None)[0]                     # no read changes nothing
    assert s.funding_stop_update(tmp_path, t + 35 * HOUR, flat, {"INIT": 0.0})[0] == {}
    assert json.loads((tmp_path / s.FUNDING_STOP).read_text(encoding="utf-8"))["released"][-1]["coin"] == "INIT"


def test_the_hedge_and_a_weekend_leg_are_never_funding_stopped(tmp_path):
    pos = {"HYPE": -200.0, "xyz:AAA": 10.0}
    rates = {"HYPE": -0.01, "xyz:AAA": 0.005}
    for k in range(4):
        assert s.funding_stop_update(tmp_path, FS_T0 + k * HOUR, pos, rates, skip={"xyz:AAA"}) == ({}, [])
    assert s.drop_stopped({"HYPE": -0.1, "BTC": 0.2}, {"HYPE": {}, "BTC": {}}) == {"HYPE": -0.1, "BTC": 0.0}


def test_a_funding_stopped_leg_is_cut_to_0_and_stays_0_until_released(tmp_path):
    u = Setup(tmp_path)
    t0 = pd.Timestamp("2026-11-08 09:00")
    u.go(t0)
    assert u.qty()["ETH"] < 0 and u.qty()["BTC"] > 0
    u.rate = -0.002                                                                     # ETH is short and pays; BTC is long and is paid; HYPE is the hedge
    assert u.go(t0 + HOUR)[0]["status"] == "watched"                                    # one print
    r, _ = u.go(t0 + 2 * HOUR)
    assert r["trigger"] == "funding stop: ETH at -0.20 %/h" and "ETH" not in u.qty() and u.qty()["BTC"] > 0 and u.qty()["HYPE"] < 0
    assert json.loads((tmp_path / "last_run.json").read_text(encoding="utf-8"))["funding_stopped"] == ["ETH"]
    u.rate = 0.0
    for k in (3, 10, 20):
        r, _ = u.go(t0 + k * HOUR, force=True)                                          # a full rebuild keeps it out
        assert "ETH" not in u.qty() and any("holds out ETH" in n for n in r.get("notes", []))
    u.go(t0 + 3 * HOUR + 25 * HOUR, limits_only=True, rates={"ETH": 0.0})               # a limit pass does not bring it back either
    assert "ETH" not in u.qty()
    u.go(t0 + 3 * HOUR + 26 * HOUR, force=True)                                         # 24 h under half the rate: released, and back in
    assert u.qty()["ETH"] < 0 and s.funding_stopped(tmp_path) == {}


def test_a_limit_pass_cuts_a_funding_stopped_leg(tmp_path):
    u = Setup(tmp_path)
    t0 = pd.Timestamp("2026-11-08 09:00")
    u.go(t0)
    u.go(t0 + HOUR, limits_only=True, rates={"ETH": -0.0015})
    assert "ETH" in u.qty()
    r, _ = u.go(t0 + 2 * HOUR, limits_only=True, rates={"ETH": -0.0015})
    assert r["trigger"].startswith("funding stop: ETH") and "ETH" not in u.qty() and u.qty()["BTC"] > 0


# ---- testnet tracking fixes (2026-11-12): the sleeves trigger's venue floor (F8), spot USDC at start (F9), and the journal's marks

def test_the_sleeves_trigger_ignores_drift_the_venue_cannot_trade_only_when_given_a_floor():
    applied, want = {"BTC": 0.02}, {"BTC": 0.02, "AAA": 0.005, "BBB": 0.03}
    assert s.sleeves_moved(applied, want)                                    # AAA's entry at 0.5 % is over the band; BBB's 3 % drift too
    assert s.sleeves_moved(applied, {"BTC": 0.02, "AAA": 0.005})
    assert not s.sleeves_moved(applied, {"BTC": 0.02, "AAA": 0.005}, floor=10 / 980)     # $4.90 at $980 is under the venue's $10
    assert s.sleeves_moved(applied, want, floor=10 / 980)                    # $29 is not
    assert not s.sleeves_moved({"AAA": 0.004}, {"AAA": -0.004}, floor=10 / 980)          # a flip of $8 in all
    for a, w in (({}, {"X": 0.004}), ({"X": 0.02}, {"X": 0.031}), ({"X": 0.01}, {"X": -0.001}), ({"X": 0.005}, {})):
        assert s.sleeves_moved(a, w) == s.sleeves_moved(a, w, floor=0.0)     # paper's floor of 0 changes nothing


def test_a_market_the_venue_cannot_trade_at_all_does_not_make_every_hour_a_trading_hour():
    """2026-11-17, the $203k account: MORPHO (empty book) and AVAX, PUMP (at the size their leverage allows) were skipped each pass, kept
    their old records, and so each hour re-traded the whole book. The day before, with $1,000, the copy traded four times in twenty hours."""
    from apex.desk.execution import BOOK_SKIP, TIER_SKIP
    want, before = {"MORPHO": -0.03, "AVAX": 0.05, "ETH": 0.02}, {"MORPHO": 0.0, "AVAX": 0.01, "ETH": 0.02}
    rec = {"skipped": {"MORPHO": BOOK_SKIP + " within 0.9% of the price on this book", "AVAX": TIER_SKIP + ": the position stays at the size the testnet allows"}}
    held = s.applied_extras(rec, want, before, under_min=True)
    assert held == want and not s.sleeves_moved(held, want)                     # recorded as applied: the next hour only watches
    assert s.sleeves_moved(s.applied_extras(rec, want, before), want)           # a paper venue has no such skips and keeps its rule


def test_applied_extras_counts_a_venue_minimum_skip_as_applied_only_on_the_testnet():
    rec = {"skipped": {"A": "below venue minimum 10", "B": VENUE_SKIP + " $10 (reduce-only $4.00, under the $10 minimum)",
                       "C": "no price", "D:clip": "order clipped", "E": "order gate: day count"}}
    want = {"A": 0.02, "B": 0.03, "C": 0.04, "D": 0.05, "E": 0.06}
    before = {"A": 0.0, "B": 0.01, "C": 0.01, "E": 0.01}
    paper = s.applied_extras(rec, want, before)
    assert paper == {"A": 0.0, "B": 0.01, "C": 0.01, "D": 0.05, "E": 0.01}  # as before the change
    assert s.applied_extras(rec, want, before, under_min=True) == {"A": 0.02, "B": 0.03, "C": 0.01, "D": 0.05, "E": 0.01}


def test_paper_passes_no_floor_and_the_testnet_copy_passes_its_minimum_over_equity(tmp_path, monkeypatch):
    seen = []
    real = s.sleeves_moved
    monkeypatch.setattr(s, "sleeves_moved", lambda a, w, drift=s.SLEEVE_DRIFT, floor=0.0: seen.append(floor) or real(a, w, drift, floor))
    (tmp_path / "paper").mkdir()
    u = Setup(tmp_path / "paper")
    u.go(pd.Timestamp("2026-11-08 09:00"), extras=lambda n: ({"BTC": 0.01}, []))
    assert seen == [0.0]
    assert not hasattr(s.FundedPaperVenue, "min_order_usd") and not hasattr(PaperVenue, "min_order_usd")
    seen.clear()
    tn_run(tmp_path / "tn", FakeEx())
    assert len(seen) == 1 and seen[0] == pytest.approx(tn.MIN_ORDER_USD / 10_000.0)


def test_the_copy_does_not_start_while_usdc_sits_in_the_spot_wallet(tmp_path):
    ex = FakeEx()
    ex.spot_wallet_usdc = 300.0
    r = tn_run(tmp_path / "a", ex)
    assert r["status"] == "fallback_paper" and "spot wallet" in r["reason"] and "Move it to the perp wallet" in r["reason"] and not ex.sent
    assert not (tmp_path / "a" / "stack_c" / "testnet" / tn.REFUSED).exists()        # not held: the next pass starts once it is moved
    ex.spot_wallet_usdc = 5.0                                                         # dust under the $10 minimum is left alone
    assert tn_run(tmp_path / "a", ex)["testnet"]["status"] == "ok"


def test_the_spot_wallet_is_not_checked_when_the_hedge_trades_there(tmp_path, monkeypatch):
    monkeypatch.setattr(tn, "PAPER_ON_TESTNET", frozenset())      # the real-HYPE path: the spot USDC is the hedge's cash
    ex = FakeEx()
    ex.spot_wallet_usdc = 5_000.0
    assert tn_run(tmp_path, ex)["testnet"]["status"] == "ok"


def test_each_testnet_cycle_journal_line_carries_testnet_and_mainnet_marks(tmp_path):
    ex = FakeEx()
    base = fake_info(ex)

    def post(url, json, timeout):                                 # the clearinghouse gives each position's value at the testnet's mark
        r = base(url, json, timeout)
        if json["type"] == "clearinghouseState":
            for a in r.j["assetPositions"]:
                p = a["position"]
                p["positionValue"] = str(abs(float(p["szi"])) * TN_MIDS[p["coin"]] * 1.01)
        return r
    state = tmp_path / "stack_c"
    targets = tmp_path / "targets.json"
    targets.write_text(json.dumps(BASE), encoding="utf-8")
    args = {"state": state, "targets_path": targets, "extras": lambda n: ({"xyz:AAA": 0.1}, [])}
    jpath = state / "testnet" / "journal.jsonl"
    jpath.parent.mkdir(parents=True)
    jpath.write_bytes(b'{"cycle": "older", "ran": "x"}\r\n')                     # the live journal's line endings are CRLF
    r = tn.run_testnet("stack_c", args, s.run, now=SAT, env=KEYS, post=post, exchange=ex, mids_fn=lambda: MIDS,
                       rates_fn=lambda: {c: 0.0 for c in MIDS})
    assert r["status"] == "traded" and r["testnet"]["marks"] == "journal"
    raw = jpath.read_bytes()
    assert raw.startswith(b'{"cycle": "older", "ran": "x"}\r\n') and raw.endswith(b"}" + os.linesep.encode()) and raw.count(b"\n") == 2
    last = json.loads(raw.splitlines()[-1])
    m = last["marks"]
    assert set(m["testnet"]) == {"BTC", "ETH"} and m["testnet"]["BTC"] == pytest.approx(120.0 * 1.01)      # real legs: the testnet mark
    assert m["mainnet"] == {c: MIDS[c] for c in ("BTC", "ETH", "HYPE", "xyz:AAA")}                        # every held coin: the mainnet mid
    assert last["cycle"] == r["cycle"] and last["equity"] == r["equity"]


def test_amend_journal_touches_only_this_cycles_last_line(tmp_path):
    p = tmp_path / "journal.jsonl"
    p.write_bytes(b'{"cycle": "a", "ran": "1"}\n{"cycle": "b", "ran": "2", "x": 1.5e-05}\n')
    before = p.read_bytes()
    assert not tn.amend_journal(p, {"cycle": "a", "ran": "1"}, "marks", {})        # not the last line
    assert not tn.amend_journal(p, {"cycle": "b", "ran": "3"}, "marks", {})        # another hour's cycle
    assert not tn.amend_journal(p, {"status": "watched"}, "marks", {})             # no cycle ran, no line was written
    assert p.read_bytes() == before
    assert tn.amend_journal(p, {"cycle": "b", "ran": "2"}, "marks", {"testnet": {"A": 1.0}, "mainnet": {}})
    assert p.read_bytes() == before[:-2] + b', "marks": {"testnet": {"A": 1.0}, "mainnet": {}}}\n'
    assert not tn.amend_journal(p, {"cycle": "b", "ran": "2"}, "marks", {})        # once only


def test_a_real_order_reads_the_book_and_pays_only_what_it_needs_inside_the_band(tmp_path):
    """Owner, 2026-11-17: orders should fill on thin testnet books. The nearest resting order was often past the usual 0.5 %, so the whole
    order was rejected and counted as a failure. The book is read first; nothing inside the limit means the order is not sent at all."""
    ex = FakeEx()
    v, _ = tn_open(tmp_path, ex)
    m = TN_MIDS["ETH"]
    o = Order("ETH", 1, 2.0, False, m, "0x" + "1" * 32)
    lv = lambda *rows: [{"px": str(p), "sz": str(q), "n": 1} for p, q in rows]
    ex.books = {"ETH": [lv((m * 0.99, 5)), lv((m * 1.0002, 5))]}
    assert v.book_slippage(o, 2.0) == (tn.MAX_SLIPPAGE, 2.0)                       # a normal book: the usual slippage
    ex.books = {"ETH": [lv((m * 0.99, 5)), lv((m * 1.007, 1.5), (m * 1.02, 50))]}   # 0.7 % away, and not enough of it
    slip, room = v.book_slippage(o, 2.0)
    assert slip == "0.0075" and room == pytest.approx(1.5)                         # what the book needs plus a little, and what it can take
    ex.books = {"ETH": [lv((m * 0.99, 5)), lv((m * 1.015, 50))]}                    # nothing inside 0.9 %
    assert v.book_slippage(o, 2.0) == (None, 0.0)
    f = v.submit(o)
    assert not f.ok and f.error.startswith(tn.BOOK_SKIP) and is_venue_skip(f) and ex.sent == [] and v.no_book() == {"ETH"}
    close = Order("ETH", 1, 2.0, True, m, "0x" + "2" * 32)
    ex.pos["ETH"] = -2.0                                                           # closing the whole position may pay up to 2 %
    assert v.book_slippage(close, 2.0)[0] == "0.0155"
    ex.pos["ETH"] = -10.0                                                          # a trim pays no more than an opening order: it waits
    assert v.book_slippage(close, 2.0) == (None, 0.0)
    ex.books = {"ETH": [lv((m * 0.99, 5)), lv((m * 1.007, 1.5), (m * 1.015, 50))]}
    assert v.book_slippage(close, 2.0) == ("0.0075", pytest.approx(1.5))            # takes what rests inside 0.9 %, the rest next cycle


def test_stack_max_carries_stack_combos_carry_lever(monkeypatch):
    """HL_EDGE 96 amendment (owner 2026-11-19): going back to stack_max must not drop the one part of stack_combo that earned, its carry lever."""
    from apex.live import stack_exec as se, dynamic
    a = se.runner_args("stack_max")
    assert a["carry_scale"] is se._max_carry
    seen = {}
    monkeypatch.setattr(dynamic, "combo_carry", lambda now, state=None, equity=None, book=None: (seen.update(state=state) or (1.5, "x")))
    assert se._max_carry(pd.Timestamp("2026-11-19 06:00"))[0] == 1.5 and seen["state"] == se.STATE_MAX
    kw = se._carry_kw(se._max_carry, lambda: 123.0, se.STATE_MAX)
    assert kw == {"equity": 123.0, "book": se.STATE_MAX}


def test_stack_core_is_the_carry_at_3x_the_hedge_the_fade_and_bayes_band_at_a_quarter():
    """HL_EDGE 109: hl_core's targets, the carry leg at CORE_CARRY_MULT throttled by the drawdown rule, bayes_band at 0.25, stack_max's caps."""
    from apex.live import hl_core_exec as hx
    kw = s.runner_args("stack_core")
    assert kw["state"] == s.STATE_CORE and kw["targets_path"] == hx.TARGETS and kw["extras"] is s._core_extras
    assert kw["carry_scale"] is s._core_carry and kw["limits"] == s.LIMITS_MAX and kw["cut_order"] == s.MAX_CUT_ORDER
    assert s.CORE_CARRY_MULT == 5.0 and s.CORE_BAND_WEIGHT == 0.25 and kw["hedge"] is False
    from apex.live import stack_testnet as tn
    assert "stack_core" in tn.RUNNERS


def test_stack_core_carry_is_cut_by_its_own_drawdown(tmp_path):
    (tmp_path / "risk.json").write_text('{"peak": 100.0}')
    k, note = s._core_carry(None, state=tmp_path, equity=100.0, book=tmp_path)
    assert k == 5.0
    k, note = s._core_carry(None, state=tmp_path, equity=95.0, book=tmp_path)    # 5 % down: x (1 - 0.05 / 0.25) = 0.8
    assert abs(k - 4.0) < 1e-9 and "throttled" in note
    assert s._core_carry(None, state=tmp_path, equity=100.0, book=tmp_path, mult=3.0)[0] == 3.0

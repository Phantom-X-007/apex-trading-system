"""W62 I-4 and A-15 (Lane B), apex/live/mainnet.py.

I-4  three-plane isolation: readiness fails (a hard item, so arming is refused) when the account or API wallet is on config
     forbidden_addresses (Intafaced's builder-fee address), or when that list is not a list of 0x addresses (fail closed); and a standard
     ("default" / "disabled") account mode fails unless the owner set allow_non_unified_mode to the JSON value true. Portfolio margin is
     never accepted. Neither key can be set through set_config (hand-set in config.json, as hedge_share).
     Review fix: on an ARMED loop these are policy failures (mainnet.policy_keys), not identity failures: the loop stays armed close-only,
     keeps its stops, and still runs a FLATTEN or a limit trip, instead of disarming (which dropped a pending FLATTEN and could cancel the
     stops of an open position).
A-15 the HYPE spot leg with no fresh HYPE price: valued at the last good mid kept on the exchange object while it is under
     HYPE_PX_MAX_AGE_S (15 min) old, at 0 after that (or with none kept); either way the pass is close-only. One valuation for the
     capped book and the account check. risk.json is not rebuilt from nothing while the leg would count 0 (unless a FLATTEN is pending).
Offline: fake answers only."""
import pandas as pd
import pytest

from apex.live import hl_core_exec as hx
from apex.live import mainnet as M
from apex.live import stack_exec as se
from tests.test_mainnet import ADDR, AGENT, NOW, FakeEx, fake_post, ready_cfg
from tests.test_mainnet_spot_leg import CID, Ex, arm as spot_arm, sleeve_from_zero, unified_post

INTA = "0x" + "c" * 40


@pytest.fixture(autouse=True)
def here(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APEX_HOST_ID", "sep-host")
    monkeypatch.delenv(M.REQUIRE_TESTNET_ENV, raising=False)
    M.drop_exchange()
    return tmp_path


def cfg(**kw):
    M.set_config({"address": ADDR, "agent_address": AGENT})
    M._save(M.CONFIG, {**M.config(), **kw})
    M.LAUNCHER.parent.mkdir(parents=True, exist_ok=True)
    M.LAUNCHER.write_text("owner's", encoding="utf-8")
    return M.config()


def items(post, **kw):
    cfg(**kw)
    return {i["key"]: i for i in M.readiness(NOW, post, save=False)["items"]}


# ------------------------------------------------------------------ I-4: forbidden addresses
def test_separation_passes_with_a_warning_on_an_empty_list_and_cleanly_on_a_non_matching_one():
    ok, why, warn = M.separation({"address": ADDR, "agent_address": AGENT})
    assert ok and warn and "forbidden_addresses" in why
    ok, why, warn = M.separation({"address": ADDR, "agent_address": AGENT, "forbidden_addresses": [INTA]})
    assert ok and not warn and "1 forbidden" in why


@pytest.mark.parametrize("which", ["address", "agent_address"])
def test_separation_fails_on_the_account_or_the_api_wallet_whatever_the_case(which):
    c = {"address": ADDR, "agent_address": AGENT, "forbidden_addresses": [INTA.upper().replace("0X", "0x")]}
    c[which] = INTA
    ok, why, _ = M.separation(c)
    assert not ok and which in why and INTA not in why and "0xcccc...cccc" in why          # masked, never the full address


@pytest.mark.parametrize("bad", ["0x" + "c" * 40, [INTA, "not an address"], [INTA, 12], [None], {"a": INTA}, [INTA[:-1]]])
def test_separation_fails_closed_on_a_list_that_is_not_a_list_of_addresses(bad):
    ok, why, _ = M.separation({"address": ADDR, "agent_address": AGENT, "forbidden_addresses": bad})
    assert not ok and "forbidden_addresses" in why


def test_readiness_fails_hard_on_a_forbidden_address_and_the_keys_are_not_settable_from_the_app():
    it = items(fake_post(mode="unifiedAccount"), forbidden_addresses=[ADDR])
    assert not it["separation"]["ok"] and not M.is_soft(it["separation"])                  # hard: blocks arming, disarms an armed loop
    assert it["separation"]["key"] in M.READY_WHO
    it = items(fake_post(mode="unifiedAccount"), forbidden_addresses=[INTA])
    assert it["separation"]["ok"] and "warn" not in it["separation"]
    for key, val in (("forbidden_addresses", []), ("allow_non_unified_mode", True)):
        with pytest.raises(ValueError, match="not settable"):
            M.set_config({key: val})


# ------------------------------------------------------------------ I-4: unified only, unless the owner overrides
def test_mode_ok_is_unified_or_an_owner_overridden_plain_mode_and_never_portfolio_margin():
    assert M.mode_ok("unifiedAccount", {}) and M.mode_ok("unifiedAccount", {"allow_non_unified_mode": False})
    for plain in M.PLAIN_MODES:
        assert not M.mode_ok(plain, {}) and not M.mode_ok(plain, {"allow_non_unified_mode": "true"})
        assert M.mode_ok(plain, {"allow_non_unified_mode": True})
    assert not M.mode_ok("portfolioMargin", {"allow_non_unified_mode": True})
    assert M.DEFAULTS["allow_non_unified_mode"] is False and M.DEFAULTS["forbidden_addresses"] == []


def test_readiness_fails_a_standard_account_unless_overridden():
    it = items(fake_post(mode="default"))
    assert not it["mode"]["ok"] and not M.is_soft(it["mode"]) and "unified account only" in it["mode"]["detail"]
    assert items(fake_post(mode="default"), allow_non_unified_mode=True)["mode"]["ok"]
    assert items(unified_post(usdc=1000.0), builder=False)["mode"]["ok"]
    pm = items(fake_post(mode="portfolioMargin"), allow_non_unified_mode=True)
    assert not pm.get("mode", pm["account"])["ok"]                                          # refused at the read or at the mode line


# ------------------------------------------------------------------ A-15: no HYPE price never switches the account's check off
def test_the_accounts_check_runs_with_the_leg_at_zero_and_trips_on_a_confirmed_drop():
    sleeve_from_zero()
    seen = unified_post(usdc=4000.0, hype=25.0)                                             # 25 HYPE at 40 = 1,000
    v = M.MainnetVenue(Ex(), ADDR, 5000.0, seen)
    M.MainnetSpot(v)
    st = {}
    day = str(NOW.date())
    assert hx._account_halt(v, st, day, lambda s: None, 0.10, 0.03, NOW) is None and st["real"]["peak"] == 5000.0
    blind = M.MainnetVenue(Ex(), ADDR, 5000.0, unified_post(usdc=4000.0, hype=25.0, mids={"BTC": "1"}))
    M.MainnetSpot(blind)
    assert blind.limit_equity() == 4000.0                                                   # was ValueError: the check was skipped
    why = hx._account_halt(blind, st, day, lambda s: None, 0.10, 0.03, NOW)
    assert why and why.startswith("real account") and st["tripped"] == why                 # 20 % below the peak, read twice: trips


def test_a_bad_hype_mid_values_the_leg_at_zero_never_negative_or_nan():
    sleeve_from_zero()
    for bad in ("nan", "-5", "inf"):
        v = M.MainnetVenue(Ex(), ADDR, 5000.0, unified_post(usdc=4000.0, hype=25.0, mids={"BTC": "1", "HYPE": bad}))
        M.MainnetSpot(v)
        assert v.limit_equity() == 4000.0, bad


# ------------------------------------------------------------------ review fix: a policy failure on an armed loop goes close-only
ENV_OK = {"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": "0x" + "1" * 64, "APEX_HOST_ID": "sep-host"}
GREEN = lambda now=None, post=None, cfg=None: {"items": [{"key": "armed", "ok": False, "label": "x"}]}


def armed_loop(monkeypatch, items, mode, positions, flatten=False, **cfg_kw):
    """An armed loop whose readiness answers `items` on an account in `mode` holding `positions`; flatten_keeps_stops OFF, so a disarm
    with nothing closing would cancel the stops (the reviewer's probe). Returns (calls, alerts, fake exchange)."""
    ready_cfg()
    M.set_config({"cap_usd": 5_000.0, "exch_stops": True})
    if cfg_kw:
        M._save(M.CONFIG, {**M.config(), **cfg_kw})
    M.arm("ARM MAINNET $5,000", now=NOW, check=GREEN)
    M.set_config({"flatten_keeps_stops": False})          # off after arming: arm() refuses while it is off (R-017)
    M.BOOK.mkdir(parents=True, exist_ok=True)
    if flatten:
        M.FLATTEN.write_text("owner flatten\n", encoding="utf-8")
    M._save(M.STATE / "exch_stops.json", {"ran": NOW.isoformat(), "resting": {c: {"cloid": "0x" + "a" * 32, "trigger": 1.0} for c in positions}})
    calls = {"run": [], "cancel_first": [], "stops_before_disarm": [], "sync": []}
    alerts = []
    monkeypatch.setattr(M, "_alert", alerts.append)
    its = items if callable(items) else (lambda: items)
    monkeypatch.setattr(M, "readiness", lambda now, post, cfg: {"items": its(), "account": {"equity": 5_000.0, "positions": dict(positions), "mode": mode}})
    monkeypatch.setattr(M, "key_refusal", lambda *a, **k: None)
    monkeypatch.setattr(M, "ccxt_refusal", lambda *a, **k: None)
    monkeypatch.setattr(M, "_foreign_fills_checked", lambda *a, **k: ([], True))
    monkeypatch.setattr(M, "_stops_before_disarm", lambda *a, **k: calls["stops_before_disarm"].append(1) or " stops cancelled.")
    monkeypatch.setattr(M, "_exch_stops", lambda v, cfg, now, flatten=False: (calls["cancel_first"] if flatten else calls["sync"]).append(1)
                        or {"on": True, "resting": dict(positions)})

    def run(**kw):
        venue = kw["built"][0]
        calls["run"].append({"limits_only": kw["limits_only"], "close_only": venue.close_only,
                             "ex_close_only": getattr(venue.ex, "_apex_close_only", None), "flatten": M.FLATTEN.exists()})
        return {"status": "flattened" if M.FLATTEN.exists() else "ok", "orders": [], "fills": []}
    monkeypatch.setattr(se, "run", run)
    return calls, alerts, fake_post(equity=5_000.0, positions=dict(positions), mode=mode)


MODE_RED = [{"key": "mode", "ok": False, "label": "Account mode supported", "detail": "mode 'default'"}]


def test_probe1_default_mode_account_with_flatten_pending_runs_the_flatten_and_stays_armed(monkeypatch):
    calls, alerts, post = armed_loop(monkeypatch, MODE_RED, "default", {"ETH": 1.0}, flatten=True)
    r = M.one_pass(env=ENV_OK, exchange=FakeEx(), post=post)
    assert r["status"] == "flattened" and M.armed() is not None                             # was: disarmed, "FLATTEN was pending and could not run"
    assert calls["run"] and calls["run"][0]["flatten"] and calls["run"][0]["close_only"] and calls["run"][0]["ex_close_only"] is True
    assert calls["run"][0]["limits_only"] is True                                           # strictly close-only: the FLATTEN runs through the limits
    assert not calls["stops_before_disarm"] and not calls["cancel_first"]                   # stops kept while the book is closed
    assert not any("could not run" in a or "DISARMED" in a for a in alerts)


def test_probe2_default_mode_account_with_an_open_position_and_no_flatten_keeps_its_stops_close_only(monkeypatch):
    calls, alerts, post = armed_loop(monkeypatch, MODE_RED, "default", {"ETH": 1.0})
    for _ in range(2):                                                                      # pass after pass: stays armed, never disarms
        r = M.one_pass(env=ENV_OK, exchange=FakeEx(), post=post)
        assert r["status"] == "ok" and r.get("close_only_policy") and M.armed() is not None
    assert len(calls["run"]) == 2 and all(c["close_only"] and c["limits_only"] and c["ex_close_only"] is True for c in calls["run"])
    assert not calls["stops_before_disarm"] and not calls["cancel_first"]                   # was: _stops_before_disarm cancelled the stop
    assert sum("CLOSE-ONLY" in a for a in alerts) == 1                                       # told once
    with pytest.raises(ValueError, match="not ready"):                                      # arming again stays refused while it is red
        M.arm("ARM MAINNET $5,000", now=NOW, check=lambda now=None, post=None, cfg=None: {"items": MODE_RED})


def test_probe3_malformed_forbidden_addresses_on_an_armed_loop_is_close_only_with_stops_kept(monkeypatch):
    def items():
        ok, why, _ = M.separation(M.config())                                               # the real check on the hand-edited config
        return [{"key": "separation", "ok": ok, "label": "Account kept apart from Intafaced's builder-fee address", "detail": why}]
    calls, alerts, post = armed_loop(monkeypatch, items, "unifiedAccount", {"BTC": 0.01}, forbidden_addresses=["0xtypo"],
                                     builder=False)                                         # no builder-market margin-mode read (offline)
    assert not items()[0]["ok"]
    r = M.one_pass(env=ENV_OK, exchange=FakeEx(), post=post)
    assert r["status"] == "ok" and r.get("close_only_policy") and M.armed() is not None
    assert calls["run"][0]["close_only"] and not calls["stops_before_disarm"] and not calls["cancel_first"]
    M._save(M.CONFIG, {**M.config(), "forbidden_addresses": ["0x" + "c" * 40]})            # the owner fixes the list: the item is green again
    assert items()[0]["ok"]


def test_a_policy_failure_with_an_identity_failure_still_disarms_but_keeps_the_stops_of_open_positions(monkeypatch):
    red = MODE_RED + [{"key": "agent_approved", "ok": False, "label": "API wallet approved"}]
    calls, _, post = armed_loop(monkeypatch, red, "default", {"ETH": 1.0})
    r = M.one_pass(env=ENV_OK, exchange=FakeEx(), post=post)
    assert r["status"] == "disarmed" and M.armed() is None and not calls["run"]
    assert not calls["stops_before_disarm"]                                                 # preserve_stops: the open position keeps its stop


def test_policy_keys_mode_is_policy_only_on_a_plain_account():
    assert M.policy_keys("default") == ("separation", "mode") and M.policy_keys("disabled") == ("separation", "mode")
    assert M.policy_keys("portfolioMargin") == ("separation",) and M.policy_keys(None) == ("separation",)


# ------------------------------------------------------------------ A-15 review: the last good HYPE mid, for 15 minutes
def venues(clock0=1_000.0):
    """One exchange object (as the armed loop's passes share it): a priced pass, then a builder for later passes' venues."""
    sleeve_from_zero()
    ex = Ex()
    first = M.MainnetVenue(ex, ADDR, 5000.0, unified_post(usdc=4000.0, hype=25.0))          # 4,000 USDC + 25 HYPE at 40
    first.clock = lambda: clock0
    M.MainnetSpot(first)

    def later(dt, usdc=4000.0, mids=None):
        v = M.MainnetVenue(ex, ADDR, 5000.0, unified_post(usdc=usdc, hype=25.0, mids={"BTC": "1"} if mids is None else mids))
        v.clock = lambda: clock0 + dt
        M.MainnetSpot(v)
        return v
    return first, later


def test_a_missing_hype_mid_under_15_minutes_values_the_leg_at_the_kept_mid_close_only_and_never_trips():
    first, later = venues()
    st, day = {}, str(NOW.date())
    assert hx._account_halt(first, st, day, lambda s: None, 0.10, 0.03, NOW) is None and st["real"]["peak"] == 5000.0
    assert not first.close_only and first.hype_unpriced == ""
    v = later(M.HYPE_PX_MAX_AGE_S - 1)
    assert v.limit_equity() == 5000.0 and v.account()[0] == 5000.0                          # one valuation, book and account alike
    assert v.close_only and "last good mid" in v.hype_unpriced and v.openable() == set()
    assert hx._account_halt(v, st, day, lambda s: None, 0.10, 0.03, NOW) is None and "tripped" not in st
    assert st["real"]["peak"] == 5000.0                                                     # no double penalty: peak and value measured alike
    assert hx.check_halt(v.account()[0], {"peak": 5000.0, "day": day, "day_start": 5000.0}, day, 0.10, 0.03) is None
    spot_arm()
    ok, why = M.MainnetSpot(v).trade(1, 5.0, 40.0, CID)
    assert not ok and "reductions only" in why                                              # the spot buy is refused


def test_a_missing_hype_mid_over_15_minutes_counts_the_leg_0_and_the_confirmed_drop_trips():
    first, later = venues()
    st, day = {}, str(NOW.date())
    hx._account_halt(first, st, day, lambda s: None, 0.10, 0.03, NOW)
    v = later(M.HYPE_PX_MAX_AGE_S + 1)
    assert v.limit_equity() == 4000.0 and v.close_only and "counts 0" in v.hype_unpriced
    why = hx._account_halt(v, st, day, lambda s: None, 0.10, 0.03, NOW)
    assert why and why.startswith("real account drawdown")                                 # the documented fail-toward-safety after the window


def test_a_true_breach_on_a_fresh_or_a_still_valid_kept_price_trips_as_before():
    first, later = venues()
    st, day = {}, str(NOW.date())
    hx._account_halt(first, st, day, lambda s: None, 0.10, 0.03, NOW)
    fresh = later(60, mids={"HYPE": "20"})                                                  # HYPE halves: 4,000 + 500 = 10 % down
    assert fresh.limit_equity() == 4500.0 and not fresh.close_only
    assert hx._account_halt(fresh, dict(st), day, lambda s: None, 0.10, 0.03, NOW)
    kept = later(120, usdc=3000.0)                                                          # the perps lose 1,000; no HYPE mid, kept mid 20
    assert kept.limit_equity() == 3500.0 and kept.close_only
    assert hx._account_halt(kept, st, day, lambda s: None, 0.10, 0.03, NOW).startswith("real account drawdown")


def test_a_kept_mid_is_never_fresh_and_a_bad_mid_never_replaces_it():
    first, later = venues()
    first.limit_equity()
    for bad in ("nan", "-5", "inf", "0"):
        v = later(10, mids={"HYPE": bad})
        assert v.limit_equity() == 5000.0 and v.close_only, bad                             # kept 40, not the bad print
    assert later(M.HYPE_PX_MAX_AGE_S + 5, mids={"HYPE": "nan"}).limit_equity() == 4000.0    # kept time unchanged by the bad prints


def damaged_risk(monkeypatch):
    alerts = []
    monkeypatch.setattr(M, "_alert", alerts.append)
    M.BOOK.mkdir(parents=True, exist_ok=True)
    M.RISK.write_bytes(b"\x00" * 16)
    M._save(M.RISK_CHECK, {"passes": 1})
    return alerts


def test_risk_json_is_not_rebuilt_from_nothing_while_the_held_leg_has_no_price(monkeypatch):
    alerts = damaged_risk(monkeypatch)
    v = M.MainnetVenue(Ex(), ADDR, 5000.0, unified_post(usdc=4000.0, hype=25.0, mids={"BTC": "1"}))
    sleeve_from_zero()
    M.MainnetSpot(v)
    r = M._risk_unreadable(v, M.config(), NOW, "unifiedAccount")
    assert r["status"] == "held" and "HYPE" in r["reason"] and M.HALT.exists()             # close-only under HALT; nothing rebuilt
    assert M.RISK.read_bytes() == b"\x00" * 16 and not list(M.BOOK.glob("risk.json.damaged-*"))
    assert any("not rebuilt" in a for a in alerts)
    priced = M.MainnetVenue(Ex(), ADDR, 5000.0, unified_post(usdc=4000.0, hype=25.0))
    M.MainnetSpot(priced)
    assert M._risk_unreadable(priced, M.config(), NOW, "unifiedAccount") is None            # a price: rebuilt, with the leg in the peak
    assert M._load(M.RISK)["real"]["peak"] == 5000.0 and M._load(M.RISK)["peak"] == 5000.0


def test_with_a_flatten_pending_risk_json_is_rebuilt_anyway_so_the_flatten_is_never_held(monkeypatch):
    damaged_risk(monkeypatch)
    M.STATE.mkdir(parents=True, exist_ok=True)
    M.FLATTEN.write_text("owner flatten\n", encoding="utf-8")
    v = M.MainnetVenue(Ex(), ADDR, 5000.0, unified_post(usdc=4000.0, hype=25.0, mids={"BTC": "1"}))
    sleeve_from_zero()
    M.MainnetSpot(v)
    assert M._risk_unreadable(v, M.config(), NOW, "unifiedAccount") is None and M._load(M.RISK)["real"]["peak"] == 4000.0


def test_the_rebuild_attaches_the_spot_leg_itself_when_the_switch_is_on(monkeypatch):
    from apex.live import oms_switches as sw
    monkeypatch.setattr(sw, "MAINNET_SPOT_HEDGE", True, raising=False)
    damaged_risk(monkeypatch)
    sleeve_from_zero()
    v = M.MainnetVenue(Ex(), ADDR, 5000.0, unified_post(usdc=4000.0, hype=25.0))
    assert v.hedge is None
    assert M._risk_unreadable(v, M.config(), NOW, "unifiedAccount") is None and M._load(M.RISK)["real"]["peak"] == 5000.0

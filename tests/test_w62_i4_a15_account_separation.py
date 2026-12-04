"""W62 I-4 and A-15 (Lane B), apex/live/mainnet.py.

I-4  three-plane isolation: readiness fails (a hard item, so an armed loop disarms) when the account or API wallet is on config
     forbidden_addresses (Intafaced's builder-fee address), or when that list is not a list of 0x addresses (fail closed); and a standard
     ("default" / "disabled") account mode fails unless the owner set allow_non_unified_mode to the JSON value true. Portfolio margin is
     never accepted. Neither key can be set through set_config (hand-set in config.json, as hedge_share).
A-15 the account's own limit check values the HYPE spot leg at 0 when there is no HYPE price, so the check runs (and can trip on a
     confirmed second read) instead of being skipped while the account is not valued.
Offline: fake answers only."""
import pandas as pd
import pytest

from apex.live import hl_core_exec as hx
from apex.live import mainnet as M
from tests.test_mainnet import ADDR, AGENT, NOW, fake_post
from tests.test_mainnet_spot_leg import Ex, sleeve_from_zero, unified_post

INTA = "0x" + "c" * 40


@pytest.fixture(autouse=True)
def here(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APEX_HOST_ID", "sep-host")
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

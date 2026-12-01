"""The independent review of lane E1 (2a52864..1168b8f), items 1-12: a trip is never erased by a damaged risk.json, the limits run again
after one with no backup, the dry run is green only on a real first pass, margin holds are not "done", leverage reads are cached and
capped, a moment's PermissionError is not damage, measures fold in alert kinds, the clock is read against the request's own time, the
test guard really blocks, an import error in the ccxt check refuses, the signer guards every path to the exchange, late notices are dated.
No test here reaches the network."""
from __future__ import annotations

import json
import socket
import sys
import types
from pathlib import Path

import pandas as pd
import pytest

from apex import fsutil, hl_status as H
from tests.test_mainnet_live_path import live  # noqa: F401  (the fixture: real ccxt on the fake exchange)


@pytest.fixture
def here(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return tmp_path


# ------------------------------------------------------------------------------------------------ 1 a trip survives damage
def test_1_a_torn_write_of_a_new_trip_falls_back_to_the_trip_not_to_the_state_before(here):
    from apex.live import hl_core_exec as hx
    p = here / "risk.json"
    hx._save(p, {"peak": 1000.0, "day_start": 1000.0})
    hx._save(p, {"peak": 1000.0, "day_start": 1000.0, "tripped": "max_dd 10%"})
    p.write_bytes(b"\x00" * 120)
    assert hx._load(p)["tripped"] == "max_dd 10%"


def test_1_any_risk_state_read_from_a_fallback_is_sticky_tripped_and_never_saved_over_the_damage(here):
    from apex.live import hl_core_exec as hx
    p = here / "risk.json"
    hx._save(p, {"peak": 1000.0})
    p.write_bytes(b"{half")
    st = hx._load(p)
    assert st["peak"] == 1000.0 and hx.RISK_UNREADABLE_TRIP in st["tripped"] and st["risk_unreadable"]
    (here / "risk.json.bak").unlink()
    st = hx._load(p)                                         # no backup either: still tripped, never "not tripped"
    assert "no readable backup" in st["tripped"]
    hx._save(p, st)                                          # a pass saves: the damaged file is kept aside, the trip carried
    saved = json.loads(p.read_text())
    assert saved["tripped"] == st["tripped"] and "risk_unreadable" not in saved
    assert [x.read_bytes() for x in here.glob("risk.json.damaged-*")] == [b"{half"]
    other = here / "last_run.json"
    other.write_bytes(b"\x00")
    with pytest.raises(ValueError):                          # other runner files: as before, neither readable stops the step
        hx._load(other)


def test_1_2_mainnet_holds_one_pass_then_halts_and_restores_the_limits_keeping_a_trip(live):
    w, M, env, said = live
    assert M.one_pass(env=env)["status"] == "traded"
    from apex.live import hl_core_exec as hx
    st = json.loads(M.RISK.read_text())
    hx._save(M.RISK, {**st, "tripped": "drawdown 10% (test)"})
    M.RISK.write_bytes(b"\x00" * 120)
    r = M.one_pass(env=env, limits_only=True)
    assert r["status"] == "held" and not M.HALT.exists() and said == []
    r = M.one_pass(env=env, limits_only=True)
    assert M.HALT.exists() and M.risk_tripped() == "drawdown 10% (test)" and r["status"] == "flattened"      # the real trip acts
    assert any("FLATTEN in the app" in x and "risk.json.bak" in x for x in said) and list(M.BOOK.glob("risk.json.damaged-*"))


def test_2_damaged_with_no_backup_the_limits_run_from_a_fresh_start_under_halt_and_nothing_is_closed(live):
    w, M, env, said = live
    M.one_pass(env=env)
    held = dict(w.nets["main"].acct("0x" + "a" * 40).pos)
    M.RISK.with_name("risk.json.bak").unlink()
    M.RISK.write_bytes(b"\x00" * 120)
    assert M.one_pass(env=env, limits_only=True)["status"] == "held"
    r = M.one_pass(env=env, limits_only=True)
    assert r["status"] == "watched" and M.HALT.exists() and M.ALIVE.exists()
    st = json.loads(M.RISK.read_text())
    assert st["peak"] == st["day_start"] > 0 and "restored" in st and not st.get("tripped")
    assert set(w.nets["main"].acct("0x" + "a" * 40).pos) == set(held)                                 # not flattened for the damage
    note = [x for x in said if "risk.json was damaged" in x][0]
    assert "fresh start" in note and "FLATTEN" in note and "lift HALT" in note
    M.one_pass(env=env, limits_only=True)
    assert len([x for x in said if "risk.json was damaged" in x]) == 1


# ------------------------------------------------------------------------------------------------ 3 the dry run
def test_3_the_dry_run_ignores_halt_and_says_so_and_is_red_with_openings_held_back_or_no_order(live, monkeypatch):
    w, M, env, said = live
    M.HALT.parent.mkdir(parents=True, exist_ok=True)
    M.HALT.write_text("x")
    d = M.dry_run()
    assert d["ok"] and d["orders"] == 12 and d["notes"][0].startswith("HALT is in place: the dry run ignores it")
    monkeypatch.setattr(M, "MARGIN_MAX", 0.05)               # most openings over the ceiling
    d = M.dry_run()
    assert not d["ok"] and d["held_back"] and "would hold back" in d["notes"][0]
    monkeypatch.setattr(M, "MARGIN_MAX", 0.80)
    from apex.live import stack_exec as se
    monkeypatch.setattr(se, "run", lambda **k: {"status": "traded", "orders": [], "failed": 0})
    assert not M.dry_run()["ok"]                             # nothing to send is not a green first pass


# ------------------------------------------------------------------------------------------------ 4 margin holds
def test_4_an_opening_held_at_the_margin_ceiling_is_not_done_and_is_told_once_per_episode(here, monkeypatch):
    from apex.desk.execution import MARGIN_SKIP
    from apex.live import hl_core_exec as hx, mainnet as M
    skip = {"coin": "BTC", "ok": False, "error": f"{MARGIN_SKIP}: real margin use 91% of equity, over the 80% ceiling; not sent, tried again at the next full pass"}
    assert not hx.did_its_job({"status": "traded", "failed": 0, "fills": [skip]})
    assert hx.did_its_job({"status": "traded", "failed": 0, "fills": [{"coin": "ETH", "ok": True}]})
    said = []
    monkeypatch.setattr(M, "_alert", lambda m: said.append(m) or True)
    M._tell_owner({"status": "traded", "full": True, "fills": [skip]})
    M._tell_owner({"status": "watched", "full": False})       # a limits pass opens nothing: the episode stands
    M._tell_owner({"status": "traded", "full": True, "fills": [skip]})
    assert len(said) == 1 and "held back" in said[0] and "80%" in said[0]
    M._tell_owner({"status": "traded", "full": True, "fills": []})
    M._tell_owner({"status": "traded", "full": True, "fills": [skip]})
    assert len(said) == 2


# ------------------------------------------------------------------------------------------------ 5 leverage reads
def test_5_leverage_is_cached_on_disk_for_12_hours_capped_per_pass_and_charged_to_the_rate_budget(here, monkeypatch):
    from tests.test_mainnet import FakeEx, fake_post
    from apex.live import mainnet as M
    reads, charged = [], []
    base = fake_post()

    def post(url, json=None, timeout=None):
        if json["type"] == "activeAssetData":
            reads.append(json["coin"])
            from tests.test_mainnet import Resp
            return Resp({"leverage": {"type": "cross", "value": 5}})
        return base(url, json=json, timeout=timeout)
    monkeypatch.setitem(sys.modules, "apex.ratelimit", types.SimpleNamespace(acquire=lambda w, p: charged.append((w, p)) or True))
    import apex
    monkeypatch.setattr(apex, "ratelimit", sys.modules["apex.ratelimit"], raising=False)
    v = M.MainnetVenue(FakeEx(), "0x" + "a" * 40, 5000.0, post)
    coins = [f"C{i}" for i in range(12)]
    got = [v.leverage(c) for c in coins]
    assert got == [5.0] * 10 + [1.0] * 2 and len(reads) == 10 and charged == [(20, "trade")] * 10
    v2 = M.MainnetVenue(FakeEx(), "0x" + "a" * 40, 5000.0, post)
    assert [v2.leverage(c) for c in coins[:10]] == [5.0] * 10 and len(reads) == 10          # from the disk cache
    cache = json.loads(M.LEV_CACHE.read_text())
    cache["C0"]["at"] = (pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=13)).isoformat()
    M._save(M.LEV_CACHE, cache)
    M.MainnetVenue(FakeEx(), "0x" + "a" * 40, 5000.0, post).leverage("C0")
    assert len(reads) == 11                                                                   # older than 12 h: read again


# ------------------------------------------------------------------------------------------------ 6 a moment's refusal is not damage
def test_6_is_corrupt_retries_a_refused_read(here, monkeypatch):
    p = here / "risk.json"
    p.write_text('{"peak": 1}')
    real, n = Path.read_bytes, [0]

    def flaky(self):
        if self == p and n[0] < 2:
            n[0] += 1
            raise PermissionError(13, "held by the scanner")
        return real(self)
    monkeypatch.setattr(Path, "read_bytes", flaky)
    monkeypatch.setattr(fsutil.time, "sleep", lambda s: None)
    assert fsutil.is_corrupt(p) is False and n[0] == 2
    n[0] = -10
    assert fsutil.is_corrupt(p, tries=3) is True


# ------------------------------------------------------------------------------------------------ 7 alert kinds
def test_7_every_number_outside_a_name_folds_and_names_keep_theirs():
    k = H._kind
    assert k("stack runner's latest cycle had 3 failed orders") == k("stack runner's latest cycle had 4 failed orders")
    assert k("ntfy answered HTTP 429") == k("ntfy answered HTTP 503")
    assert k("equity 4,993.50 against 5,000") == k("equity 4,100.00 against 5,000")
    assert k("multi_fade_25 has FAILED") != k("multi_fade_50 has FAILED") and k("XYZ100 x") != k("XYZ200 x") and k("stack_max_1k") != k("stack_max_2k")


# ------------------------------------------------------------------------------------------------ 8 the clock
def test_8_the_server_time_is_set_against_the_request_start_plus_its_elapsed_time(monkeypatch):
    from datetime import timedelta
    from apex import http_keepalive as hk

    class R:
        headers = {"Date": "Wed, 18 Nov 2026 10:00:00 GMT"}
        elapsed = timedelta(seconds=0.4)
    start = pd.Timestamp("2026-11-18 10:00:03", tz="UTC").timestamp()
    hk._note("https://api.hyperliquid.xyz/info", R(), start)
    assert hk._clock == (pd.Timestamp("2026-11-18 10:00", tz="UTC").timestamp(), start + 0.4)


# ------------------------------------------------------------------------------------------------ 9 the test guard
def test_9_a_connection_out_is_really_refused_and_paths_compare_normalised():
    from tests import conftest as C
    s = socket.socket()
    s.settimeout(0.5)
    try:
        with pytest.raises(OSError, match="network blocked in tests"):
            s.connect(("10.255.255.1", 9))
    finally:
        s.close()
    assert C._NET["hits"] == ["10.255.255.1"]
    C._NET["hits"].clear()                                   # this test's own probe is not a failure
    assert C._under_real_state(C.REAL_STATE + "/fund/health.json") and C._norm(C.REAL_STATE) == C.REAL_STATE


# ------------------------------------------------------------------------------------------------ 10 the ccxt check
def test_10_a_missing_or_broken_version_guard_refuses_and_only_a_passing_check_signs(here, monkeypatch):
    """PR #173 (2026-11-26) made this fail closed: the old rule (a missing apex.version_guard counted as absent, so mainnet signed
    unchecked, as before lane E2) is gone. Missing and broken both refuse; only a guard whose assert_ccxt_ok passes lets mainnet sign."""
    from apex.live import mainnet as M
    monkeypatch.setitem(sys.modules, "apex.version_guard", None)              # not there: refuse, never sign unchecked
    assert "could not be loaded" in M.ccxt_refusal()
    monkeypatch.setitem(sys.modules, "apex.version_guard", types.ModuleType("apex.version_guard"))   # there, but broken
    assert "could not be loaded" in M.ccxt_refusal()
    good = types.ModuleType("apex.version_guard")
    good.assert_ccxt_ok = lambda: None
    monkeypatch.setitem(sys.modules, "apex.version_guard", good)              # there and passing: the only way to None
    assert M.ccxt_refusal() is None
    bad = types.ModuleType("apex.version_guard")
    bad.assert_ccxt_ok = lambda: (_ for _ in ()).throw(RuntimeError("ccxt 9.9 is installed"))
    monkeypatch.setitem(sys.modules, "apex.version_guard", bad)
    assert "ccxt 9.9" in M.ccxt_refusal()


# ------------------------------------------------------------------------------------------------ 11 the signer guard
def test_11_every_path_to_the_exchange_endpoint_is_guarded(here):
    from tests.test_mainnet import FakeEx
    from apex.live import mainnet as M
    sent = []

    class Ex(FakeEx):
        def request(self, path, api="public", method="GET", params=None, headers=None, body=None, config=None):
            sent.append(("request", path))
            return {"status": "ok"}

        def fetch2(self, path, api="public", method="GET", params=None, headers=None, body=None, config=None):
            sent.append(("fetch2", path))
            return {"status": "ok"}

        def private_post_exchange(self, request, *a, **k):
            sent.append(("snake", request))
            return {"status": "ok"}
    ex = M.make_exchange("0x" + "a" * 40, "key", factory=lambda cfg: Ex())
    M._save(M.ARMED, {"at": "now"})
    for call in (lambda: ex.private_post_exchange({"action": {"type": "withdraw3"}}),
                 lambda: ex.request("exchange", "private", "POST", {"action": {"type": "usdSend"}}),
                 lambda: ex.fetch2("exchange", "private", "POST", {"action": {"type": "approveAgent"}})):
        with pytest.raises(RuntimeError, match="refusing"):
            call()
    assert sent == []
    ex.request("info", "public", "POST", {"type": "meta"})
    ex.request("exchange", "private", "POST", {"action": {"type": "cancelByCloid"}})
    assert sent == [("request", "info"), ("request", "exchange")]


# ------------------------------------------------------------------------------------------------ 12 late notices are dated
def test_12_a_notice_delivered_after_a_retry_says_when_it_was_written(here):
    from apex.live import mainnet as M
    got, down = [], [True]

    def send(text, screen):
        if down[0]:
            raise ConnectionError("x")
        got.append(text)
    t0 = pd.Timestamp("2026-11-18 09:41", tz="UTC")
    M.notice("APEX MAINNET: one", now=t0)
    M.notice("APEX MAINNET: two", now=t0)
    M.flush_outbox(t0, send)                                 # "one" fails and stops the flush; "two" was never tried
    down[0] = False
    M.flush_outbox(t0 + pd.Timedelta(minutes=5), send)
    assert got == ["(from 09:41 UTC) APEX MAINNET: one", "APEX MAINNET: two"]

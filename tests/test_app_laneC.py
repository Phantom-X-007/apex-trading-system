"""Lane C review of the Control Center (2026-11-18): every figure the owner reads on his phone is right or blank, never a made-up zero,
and a team link sees only what it should. One test (or a few) per audited defect; each failed on foundry/integration2 before the fix."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from apex.app import daily, data as D, remote as R, server as SV, trading as T
from tests.test_desk_reset import (ADDR, BASE, MARKS, STATE, STATIC, T0, TOTAL, desk_file, info_of)  # noqa: F401  (desk_file is a fixture)

FIXTURE = Path(__file__).parent / "data" / "desk_laneC.json"       # a desk answer built from test_desk_reset's account, full stack not exact


def _mins(px):
    return lambda c: [[T0 - 120_000 + i * 60_000, px[c]] for i in range(200)]


S_CARRIED = {"ok": True, "total": 100.0, "realized": 60.0, "open": 40.0, "rows": [], "held": 100.0, "not_held": 0.0, "unsplit": 0.0,
             "funding": 0.0, "other": 0.0, "readings": [], "gear": 1.0}


# ------------------------------------------------------------------------------------------------ H1 the trades at mainnet's prices
def test_trades_at_mainnet_works_nothing_out_when_the_positions_are_unknown(desk_file):
    marks0 = {"BTC": (2.0, 100.0)}
    held = [{"coin": "BTC", "side": "long", "qty": 2, "mark": 108}]
    ok = T.trades_at_mainnet([], marks0, held, T0, minutes_of=_mins({"BTC": 100.0}), mids={"BTC": 108.0})
    assert ok["ok"] and ok["testnet"] == pytest.approx(16.0)
    assert T.trades_at_mainnet([], marks0, [], T0, minutes_of=_mins({"BTC": 100.0}), mids={})["testnet"] == pytest.approx(-200.0)   # truly sold
    gone = T.trades_at_mainnet([], marks0, None, T0, minutes_of=_mins({"BTC": 100.0}), mids={})            # not read: no figure
    assert gone["ok"] is False and "could not be read" in gone["error"]
    desk_file()
    out = T.live_account(address=ADDR, info=info_of(fail=("clearinghouseState",)))
    assert out["trades_mainnet"]["ok"] is False                       # was "made -$200 before fees" on a $16 gain


def test_a_coin_held_at_the_reset_without_a_saved_price_is_named_not_priced_as_free(desk_file):
    held = [{"coin": "ETH", "side": "long", "qty": 10, "mark": 50}]
    r = T.trades_at_mainnet([], {}, held, T0, minutes_of=_mins({"ETH": 50.0}), mids={"ETH": 50.0}, unmarked=["ETH"])
    assert r["testnet"] == 0 and r["mainnet"] == 0 and r["missing"] == ["ETH"] and r["unmarked"] == ["ETH"]    # was +$500, the whole notional
    sold = [{"time": T0 + 60_000, "coin": "ETH", "side": "A", "sz": "10", "px": "50", "startPosition": "10"}]
    r2 = T.trades_at_mainnet(sold, {}, [], T0, minutes_of=_mins({"ETH": 50.0}), mids={}, unmarked=["ETH"])
    assert r2["testnet"] == 0 and r2["missing"] == ["ETH"]
    eth = next(x for x in r2["rows"] if x["coin"] == "ETH")
    assert eth["testnet"] is None and eth["mainnet"] is None
    # the desk passes them in: ETH was held at the reset, only BTC's price was saved
    desk_file(testnet_baseline_positions={"BTC": MARKS["BTC"]})
    tm = T.live_account(address=ADDR, info=info_of())["trades_mainnet"]
    assert tm["ok"] and tm["unmarked"] == ["ETH"] and "ETH" in tm["missing"]
    assert all(x["testnet"] is None for x in tm["rows"] if x["coin"] == "ETH")


def test_a_kept_minute_long_before_the_moment_it_prices_is_not_mainnets_price():
    mins = lambda c: [[T0 - 60_000, 100.0], [T0, 100.0]]                   # refresh stopped two hours before the fill
    fills = [{"time": T0 + 7_200_000, "coin": "BTC", "side": "B", "sz": "1", "px": "120", "startPosition": "0"}]
    r = T.trades_at_mainnet(fills, {}, [{"coin": "BTC", "side": "long", "qty": 1, "mark": 120}], T0, minutes_of=mins, mids={"BTC": 120.0})
    assert r["matched"] == 0 and r["missing"] == ["BTC"] and r["mainnet"] == pytest.approx(r["testnet"])
    fresh = lambda c: [[T0 + 7_200_000 - 120_000, 101.0], [T0 + 7_200_000 - 60_000, 100.0]]   # the last closed minute: priced
    r = T.trades_at_mainnet(fills, {}, [{"coin": "BTC", "side": "long", "qty": 1, "mark": 120}], T0, minutes_of=fresh, mids={"BTC": 120.0})
    assert r["matched"] == 1 and r["mainnet"] == pytest.approx(20.0)


def _kept(rows, checked):
    m = T._Minutes(rows)
    m.checked = checked
    return m


def test_a_fill_after_the_last_kept_minute_is_priced_while_the_refresh_covers_it():
    # review of 8fe0e6b: the minutes refresh at most every 240 s, so a 2-minute limit read every fresh fill as stale
    t = T0 + 7_200_000
    fills = [{"time": t, "coin": "BTC", "side": "B", "sz": "1", "px": "120", "startPosition": "0"}]
    pos = [{"coin": "BTC", "side": "long", "qty": 1, "mark": 120}]
    four_min = lambda c: [[t - 300_000, 100.0], [t - 240_000, 101.0]]            # no checked time: the last close 4 minutes before the fill
    assert T.trades_at_mainnet(fills, {}, pos, T0, minutes_of=four_min, mids={"BTC": 120.0})["matched"] == 1
    thin = lambda c: _kept([[t - 1_800_000, 100.0]], t + 30_000)               # a thin market: no trade for 30 minutes, the refresh reached t
    r = T.trades_at_mainnet(fills, {}, pos, T0, minutes_of=thin, mids={"BTC": 120.0})
    assert r["matched"] == 1 and r["mainnet"] == pytest.approx(20.0)
    behind = lambda c: _kept([[t - 300_000, 100.0], [t - 240_000, 101.0]], t - 180_000)   # the refresh stopped before the fill
    r = T.trades_at_mainnet(fills, {}, pos, T0, minutes_of=behind, mids={"BTC": 120.0})
    assert r["matched"] == 0 and r["missing"] == ["BTC"]


def test_a_minutes_refresh_that_fails_does_not_claim_to_cover_the_gap(tmp_path, monkeypatch):
    monkeypatch.setattr(T.D, "APP", tmp_path)
    p = T._m1_path("BTC")
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps({"coin": "BTC", "rows": [[T0, 100.0]], "checked": T0 + 60_000}))

    def down(body):
        raise OSError("mainnet down")
    T.refresh_mainnet_minutes(["BTC"], T0, info=down, now_ms=T0 + 3_600_000)
    m = T._m1_read("BTC")
    assert m == [[T0, 100.0]] and m.checked == T0 + 60_000                  # was stamped "checked" at the failed read's time
    T.refresh_mainnet_minutes(["BTC"], T0, info=lambda body: [{"t": T0 + 60_000, "c": "101"}], now_ms=T0 + 3_600_000)
    assert T._m1_read("BTC").checked == T0 + 3_600_000


# ------------------------------------------------------------------------------------------------ H2 positions that could not be read
def test_positions_that_could_not_be_read_are_unknown_everywhere_never_zero(desk_file):
    desk_file()
    A = T.live_account(address=ADDR, info=info_of(fail=("clearinghouseState",)))
    assert A["ok"] and A["equity"] is None and A["positions_known"] is False
    assert A["open"] is None and A["upnl"] is None and A["windows"]["track"]["open_pnl"] is None          # was [], $0.00
    assert A["by_coin"] and all(r["open"] is None and r["realized_only"] and r["total"] == r["realized"] for r in A["by_coin"])
    R0 = T.risk_view(A, None, "testnet")
    assert R0["positions"] is None and R0["liquidation"] is None and R0["gross"] is None and R0["leverage"] is None and R0["net"] is None
    F = T.full_stack(A, S_CARRIED)
    X = F["exposure"]
    assert F["upnl"] is None and F["windows"]["track"]["open"] is None
    assert X["account_positions"] is None and X["gross"] is None and X["positions"] is None and X["leverage"] is None
    assert T.attribution(A, S_CARRIED, F)["ok"] is False
    assert T.account_at_mainnet(A, mids_fn=lambda c: {})["ok"] is False
    text = daily.text({"active": "testnet", "live": A, "full": {**F, "legs": 3}, "risk": R0, "paper": {"books": []}})
    assert "Open: – positions (– on the account, 3 carried in simulation), P&L –" in text
    assert "Open: – positions, P&L –" in daily.text({"active": "testnet", "live": A, "risk": R0, "paper": {"books": []}})
    # read: the same desk with the positions in it
    B = T.live_account(address=ADDR, info=info_of())
    assert B["positions_known"] is True and len(B["open"]) == 2 and T.risk_view(B, None, "testnet")["positions"] == 2


# ------------------------------------------------------------------------------------------------ M2 a reset time that cannot be read
def test_an_unreadable_reset_time_uses_no_baseline(desk_file, monkeypatch):
    monkeypatch.setattr(T, "TESTNET_SINCE", "1970-01-12T00:00:00Z")           # the built-in date, before the deposit of T0-9000
    desk_file(testnet_since="18/11/2026 02:11")
    assert T.track_base(True) is None and T.track_marks(True) == {}
    out = T.live_account(address=ADDR, info=info_of())
    w = out["windows"]["track"]
    assert out["reset_warning"] and out["baseline_equity"] is None and out["rebased"] is False
    assert w["total_pnl"] != pytest.approx(TOTAL - 10_000)                      # the deposit already in the baseline, subtracted again
    assert w["exact"] is False
    desk_file()                                                                # the same file with a time that reads: the baseline is used
    assert T.track_base(True) == BASE and T.track_marks(True)


# ------------------------------------------------------------------------------------------------ M3 one build per key, and how old it is
def test_one_cold_build_for_many_requests_and_the_old_value_while_rebuilding(tmp_path):
    c, calls = D.Cache(), []

    def slow():
        calls.append(1)
        time.sleep(0.3)
        return len(calls)
    ts = [threading.Thread(target=c.get, args=("k", 20, slow)) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(calls) == 1                                                     # was 8
    f = tmp_path / "w.json"
    f.write_text("1")
    assert c.get("w", 20, lambda: "old", watch=[f]) == "old"
    os.utime(f, (time.time() + 5, time.time() + 5))                            # the watched file changed: one caller rebuilds
    got, started = [], threading.Event()

    def build():
        started.set()
        time.sleep(0.3)
        return "new"
    t = threading.Thread(target=lambda: got.append(c.get("w", 20, build, watch=[f])))
    t.start()
    started.wait(2)
    assert c.get("w", 20, lambda: pytest.fail("a second build"), watch=[f]) == "old"   # the value from before, at once
    t.join()
    assert got == ["new"] and c.get("w", 20, lambda: "x", watch=[f]) == "new"


def test_callers_waiting_on_a_build_that_fails_get_its_error_not_a_build_each(monkeypatch):
    monkeypatch.setattr(D, "note_error", lambda *a, **k: True)
    c, calls, took = D.Cache(), [], []

    def failing():
        calls.append(1)
        time.sleep(0.3)
        raise TimeoutError("exchange down")

    def one():
        t = time.time()
        with pytest.raises(TimeoutError):
            c.get("k", 20, failing)
        took.append(time.time() - t)
    ts = [threading.Thread(target=one) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(calls) == 1 and len(took) == 6 and max(took) < 0.55          # was six builds one after another (1.8 s for the last)
    assert c.get("k", 20, lambda: "ok") == "ok"                              # the next request builds again


def test_a_value_older_than_stale_max_is_not_served_while_building_and_a_nested_get_does_not_hang():
    c = D.Cache()
    c._d["k"] = (D.now_utc() - 2 * c.STALE_MAX, "ancient", None)
    started, got = threading.Event(), []

    def build():
        started.set()
        time.sleep(0.3)
        return "new"
    t = threading.Thread(target=lambda: got.append(c.get("k", 20, build)))
    t.start()
    started.wait(2)
    assert c.get("k", 20, lambda: pytest.fail("a second build")) == "new"   # waited for the build instead of the 20-minute-old value
    t.join()
    nested = threading.Thread(target=lambda: got.append(c.get("same", 20, lambda: c.get("same", 20, lambda: 1))), daemon=True)
    nested.start()
    nested.join(2)
    assert not nested.is_alive() and got[-1] == 1                           # a build that reads its own key: built twice, never a hang


def test_the_desk_says_when_the_account_was_read(monkeypatch, tmp_path):
    def runner_dir(name):
        return tmp_path / name
    monkeypatch.setattr(T.D, "runner_dir", runner_dir)
    monkeypatch.setattr(T.D, "TESTNET", tmp_path / "testnet")
    read = int(time.time() * 1000) - 300_000
    monkeypatch.setattr(T, "live_account", lambda *a, **k: {"ok": False, "error": "x", "read_ms": read})
    monkeypatch.setattr(T, "mainnet_address", lambda: None)
    for fn in ("benchmark", "testnet_slippage"):
        monkeypatch.setattr(T, fn, lambda *a, **k: {})
    monkeypatch.setattr(T, "strategy_days", lambda: [])
    monkeypatch.setattr(T, "engine", lambda: {})
    d = T.desk()
    assert d["account_read_age_s"] == pytest.approx(300, abs=5) and d["account_read_at"].endswith("Z")


# ------------------------------------------------------------------------------------------------ M4 mainnet's mids
def test_a_failed_mids_read_is_kept_and_concurrent_callers_share_one_read(monkeypatch):
    calls = []

    def down(body, timeout=4.0):
        calls.append(1)
        time.sleep(0.2)
        raise OSError("mainnet down")
    monkeypatch.setattr(T, "_mn_post", down)
    T._MIDS_CACHE.clear()
    errs = []

    def one():
        try:
            T.mainnet_mids(["BTC"])
        except OSError as e:
            errs.append(e)
    ts = [threading.Thread(target=one) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    one()                                                                      # within the TTL: the kept failure, no new request
    assert len(calls) == 1 and len(errs) == 7
    assert len({id(e) for e in errs}) == 7 and all("mainnet down" in str(e) for e in errs)    # each caller its own exception
    T._MIDS_CACHE.clear()


def test_the_mainnet_connection_lock_is_not_held_during_the_request(monkeypatch):
    seen = []

    class Conn:
        def __init__(self, *a, **k):
            pass

        def request(self, *a, **k):
            seen.append(T._MN_LOCK.locked())

        def getresponse(self):
            return type("R", (), {"status": 200, "read": lambda self: b'{"BTC": "1"}'})()

        def close(self):
            pass
    import http.client
    monkeypatch.setattr(http.client, "HTTPSConnection", Conn)
    T._MN_CONN.clear()
    assert T._mn_post({"type": "allMids"}) == {"BTC": "1"}
    assert seen == [False]
    T._MN_CONN.clear()


# ------------------------------------------------------------------------------------------------ M5 unified account sanity
def test_a_unified_read_with_fewer_spot_dollars_than_the_perp_side_is_not_equity(desk_file):
    tmp = desk_file()
    big = {**STATE, "marginSummary": {"accountValue": "999999"}}
    out = T.live_account(address=ADDR, info=info_of(state=big))
    assert out["equity"] is None and "below the perp value" in out["equity_error"]
    assert not (tmp / T.EQ_LOG).exists() or "999999" not in (tmp / T.EQ_LOG).read_text()
    assert all(k[-6:] != ADDR[-6:] or not v for k, v in T._EQ.items())          # nothing was logged as the account's equity
    T._EQ.clear()


# ------------------------------------------------------------------------------------------------ L1/L2 bounded logs
def test_the_equity_log_compaction_thins_what_is_older_than_two_weeks(tmp_path, monkeypatch):
    monkeypatch.setattr(T.D, "APP", tmp_path)
    now = 100 * 86_400_000
    monkeypatch.setattr(T.time, "time", lambda: now / 1000)
    (tmp_path / "desk.json").write_text(json.dumps({"testnet_since": T._iso(now - 60 * 86_400_000)}))
    p = tmp_path / T.EQ_LOG
    start, step = now - 61 * 86_400_000, 600_000                               # a reading every ten minutes since before the reset
    with open(p, "w") as f:
        for t in range(start, now, step):
            f.write(json.dumps({"k": "tnX", "t": t, "eq": 1000.0}) + "\n")
    T._eq_compact(p)
    ts = [json.loads(x)["t"] for x in p.read_text().splitlines()]
    cut = now - T.EQ_LOG_KEEP_MS
    old, recent = [t for t in ts if t < cut], [t for t in ts if t >= cut]
    assert len(recent) == len(range(cut - (cut - start) % step + (step if (cut - start) % step else 0), now, step))   # every reading of 14 days
    assert min(ts) >= now - 60 * 86_400_000                                    # nothing from before the reset
    assert len(old) <= 46 * 24 + 1 and len({t // 3_600_000 for t in old}) == len(old)   # one an hour before then (was every one)
    T._EQ.clear()
    T._SINCE.clear()


def test_the_log_reader_keeps_only_the_fields_asked_for(tmp_path):
    p = tmp_path / "journal.jsonl"
    p.write_text("".join(json.dumps({"ran": T._iso(T0 + i * 60_000), "slippage_bp": {"BTC": 1.0}, "big": "x" * 1000}) + "\n" for i in range(5)))
    rows = T._read_since(p, T0, lambda j: T.parse_ms(j.get("ran")), fields=("ran", "slippage_bp"))
    assert len(rows) == 5 and all(set(r) == {"ran", "slippage_bp"} for r in rows)
    kept = [v for k, v in T._SINCE.items() if k[0] == str(p)]
    assert kept and all("big" not in r for r in kept[0]["rows"])
    T._SINCE.clear()


# ------------------------------------------------------------------------------------------------ L6 dollar balances are not positions
def test_stablecoin_balances_are_not_positions_so_the_open_counts_add_up(desk_file):
    desk_file()
    base = info_of()

    def info(body):
        if body["type"] == "spotClearinghouseState":
            return {"balances": [{"coin": "USDC", "total": str(BASE + 500 + TOTAL - 250), "hold": "100"}, {"coin": "USDT", "total": "150"},
                                 {"coin": "USDH", "total": "100"}]}
        return base(body)
    A = T.live_account(address=ADDR, info=info)
    assert [p["coin"] for p in A["open"]] == ["BTC", "XRP"]                    # was also "USDT spot" and "USDH spot"
    F = T.full_stack(A, {**S_CARRIED, "rows": [{"coin": "HYPE", "realized": 0.0, "upnl": 1.0, "volume": 0.0, "total": 1.0, "pilot": False,
                                                "pilot_why": "hedge", "qty": -10.0, "side": "short", "entry": 40.0, "mark": 39.9, "value": 399.0}]})
    t = daily.text({"active": "testnet", "live": A, "full": {**F, "legs": 1}, "risk": T.risk_view(A, None, "testnet"), "paper": {"books": []}})
    assert "Open: 3 positions (2 on the account, 1 carried in simulation)" in t


# ------------------------------------------------------------------------------------------------ L7 temporary files
def test_temporary_files_are_named_per_thread_and_replaced_with_retries(tmp_path, monkeypatch):
    seen = []
    real = T.replace_retry
    monkeypatch.setattr(T, "replace_retry", lambda a, b: (seen.append(Path(a).name), real(a, b)))
    T._write_atomic(tmp_path / "x.json", "{}")
    T._write_atomic(tmp_path / "x.json", "{}")
    assert len(seen) == 2 and seen[0] != seen[1]
    assert all(n.startswith(f"x.json.{os.getpid()}.{threading.get_ident()}.") and n.endswith(".tmp") for n in seen)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["x.json"]           # nothing left behind


# ------------------------------------------------------------------------------------------------ M1/L3 team links
OWNER, VIEW = "o" * 40, "v" * 40
FULL_ADDR, AGENT = "0x" + "ab" * 20, "0x" + "cd" * 20


@pytest.fixture()
def srv(tmp_path, monkeypatch):
    vf = tmp_path / "viewers.json"
    vf.write_text(json.dumps({"viewers": [{"id": "x1", "name": "team", "token": VIEW}]}))
    monkeypatch.setattr(R, "VIEWERS", vf)
    live = {"ok": True, "address": "0xa1a1…a1a1", "raw": {"withdrawable": "123.45"}, "transfers": [{"usd": 5000}], "closed_all": [{"pnl": 1}],
            "history": {"perpAllTime": {"value": [[1, 2]]}}, "flows": {"net": 500.0, "events": [[1, 500.0]], "known": True}, "equity": 10.0}
    monkeypatch.setattr(T, "live_account", lambda *a, **k: live)
    monkeypatch.setattr(T, "desk", lambda: {"live": live, "mainnet": {"ok": False}, "at": "x"})
    monkeypatch.setattr(D, "mainnet", lambda: {"config": {"address": FULL_ADDR, "agent_address": AGENT}, "arm_phrase": f"ARM {FULL_ADDR}",
                                               "book": {"journal": [{"hash": "0x" + "ef" * 32}]}})
    monkeypatch.setattr(D, "testnet", lambda: {"address": FULL_ADDR, "runner": "stack_x"})
    monkeypatch.setattr(D, "services", lambda: {"machine": {"root": "C:\\Users\\owner\\apex", "platform": "win32"}, "loops": []})
    monkeypatch.setattr(D, "CACHE", D.Cache())
    probes = []
    monkeypatch.setattr(T, "latency_probe", lambda n=8: probes.append(1) or {"ok": True, "ms": 120})
    s = SV.App(("127.0.0.1", 0), OWNER)
    s.port = s.server_address[1]
    s.probes = probes
    th = threading.Thread(target=s.serve_forever, daemon=True)
    th.start()
    yield s
    s.shutdown()
    s.server_close()


def get(s, path, tok):
    req = urllib.request.Request(f"http://127.0.0.1:{s.port}{path}", headers={"Host": f"127.0.0.1:{s.port}", "X-APEX-Token": tok})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, None


def test_a_team_link_gets_the_desk_without_the_owners_records(srv):
    code, body = get(srv, "/api/desk", VIEW)
    L = body["live"]
    assert code == 200 and L["equity"] == 10.0 and L["flows"]["net"] == 500.0
    for k in ("raw", "closed_all", "transfers", "history"):
        assert k not in L, k
    assert "events" not in L["flows"]
    code, own = get(srv, "/api/desk", OWNER)                                  # the owner's answer is unchanged
    assert own["live"]["raw"]["withdrawable"] == "123.45" and own["live"]["transfers"] and own["live"]["closed_all"] and own["live"]["flows"]["events"]


def test_a_team_link_sees_addresses_masked_and_no_pc_path(srv):
    code, m = get(srv, "/api/mainnet", VIEW)
    assert code == 200 and m["config"]["address"] == "0xabab…abab" and m["config"]["agent_address"] == "0xcdcd…cdcd"
    assert FULL_ADDR not in json.dumps(m) and "arm_phrase" not in m
    assert "journal" not in m["book"]                                                                # Wave 57 B3: journal rows are owner-only
    assert get(srv, "/api/testnet", VIEW)[1]["address"] == "0xabab…abab"
    assert get(srv, "/api/services", VIEW)[0] == 403                                                 # H-02: raw logs/machine status are owner-only
    om = get(srv, "/api/mainnet", OWNER)[1]
    assert om["config"]["address"] == FULL_ADDR
    assert om["book"]["journal"][0]["hash"] == "0x" + "ef" * 32                                       # the owner keeps the journal; a hash is not an address
    assert get(srv, "/api/testnet", OWNER)[1]["address"] == FULL_ADDR
    assert get(srv, "/api/services", OWNER)[1]["machine"]["root"].endswith("apex")


def test_the_latency_probe_is_the_owners_and_runs_at_most_every_30_s(srv):
    assert get(srv, "/api/latency", VIEW)[0] == 403
    assert get(srv, "/api/latency", OWNER) == (200, {"ok": True, "ms": 120})
    assert get(srv, "/api/latency", OWNER)[0] == 200 and len(srv.probes) == 1


# ------------------------------------------------------------------------------------------------ L5 the phone's kept pages
node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def run_node(script: str, env: dict = None) -> dict:
    r = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=60,
                       env={"TZ": "Asia/Makassar", "PATH": os.environ["PATH"], **(env or {})})
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


@node
def test_the_phone_never_keeps_a_report_opens_the_home_screen_link_offline_and_forgets_a_refused_page():
    out = run_node("""
      const fs = require("fs"), vm = require("vm");
      const handlers = {}, store = new Map();
      const cache = { match: async (req) => store.get(req.url), put: async (req, res) => { store.set(req.url, res); }, delete: async (req) => store.delete(req.url) };
      let net = async () => page("new page");
      const ctx = { self: { addEventListener: (k, f) => (handlers[k] = f), skipWaiting() {}, clients: { claim: async () => {}, matchAll: async () => [] } },
        caches: { open: async () => cache, keys: async () => [], delete: async () => true }, location: { origin: "http://pc" }, URL,
        fetch: (req) => net(req), Response: class { constructor(b) { this.body = b; this.ok = true; this.status = 200; this.type = "basic"; } clone() { return this; } },
        setTimeout, Promise, console };
      vm.runInNewContext(fs.readFileSync(%s, "utf8"), ctx);
      function page(body, status = 200) { return { body, status, ok: status === 200, redirected: false, type: "basic", clone() { return this; } }; }
      const open = async (url) => { let got = null; const req = { method: "GET", mode: "navigate", url };
        handlers.fetch({ request: req, respondWith: (p) => (got = p), waitUntil() {} }); return got ? (await got) : "passed"; };
      const offlineNet = async () => { throw new Error("offline"); };
      (async () => {
        await open("http://pc/reports/dashboard.html"); await open("http://pc/?t=secret");
        const keptReport = store.has("http://pc/reports/dashboard.html"), keptHome = store.has("http://pc/?t=secret");
        net = offlineNet;
        const homeOffline = /can't reach the PC/.test((await open("http://pc/?t=secret")).body);  // M-02: never cache ?t= token URLs in SW
        const reportOffline = /can't reach the PC/.test((await open("http://pc/reports/dashboard.html")).body);
        net = async () => page("locked", 401); const refused = (await open("http://pc/?t=secret")).status; const afterRefusal = store.has("http://pc/?t=secret");
        console.log(JSON.stringify({ keptReport, keptHome, homeOffline, reportOffline, refused, afterRefusal }));
      })();
    """ % json.dumps(str(STATIC / "sw.js")))
    assert out == {"keptReport": False, "keptHome": False, "homeOffline": True, "reportOffline": True, "refused": 401, "afterRefusal": False}
    assert 'const SHELL = "apex-shell-v3"' not in (STATIC / "sw.js").read_text(encoding="utf-8")     # a new version: the old kept copies go


# ------------------------------------------------------------------------------------------------ H2/H3/M3 the page itself (jsdom)
def _jsdom() -> bool:
    if shutil.which("node") is None:
        return False
    r = subprocess.run(["node", "-e", "require.resolve('jsdom')"], capture_output=True, env={"PATH": os.environ["PATH"], "NODE_PATH": os.environ.get("NODE_PATH", "")})
    return r.returncode == 0


jsdom = pytest.mark.skipif(not _jsdom(), reason="jsdom is not installed (set NODE_PATH to a node_modules that has it)")

RENDER = """
const fs = require("fs"); const { JSDOM, VirtualConsole } = require("jsdom");
process.on("unhandledRejection", () => {});                  // the page's other panels (the overview strip) read endpoints this stub leaves empty
const root = %(root)s, desk = %(desk)s;
let html = fs.readFileSync(root + "/index.html", "utf8").replace(/<script[^>]*src="[^"]*app\\.js[^"]*"[^>]*><\\/script>/, "");
const errors = [], vc = new VirtualConsole(); vc.on("jsdomError", (e) => errors.push(String(e.stack || e)));
const dom = new JSDOM(html, { url: "http://127.0.0.1:8765/#/desk", runScripts: "outside-only", pretendToBeVisual: true, virtualConsole: vc });
const w = dom.window;
w.fetch = async (path) => ({ ok: true, status: 200, json: async () => (String(path).startsWith("/api/desk") ? desk : String(path).startsWith("/api/overview") ? { health: { bad: [], lines: [] }, flags: [], runners: [], loops: [] } : {}), text: async () => "{}" });
w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
w.addEventListener("error", (e) => errors.push("window " + (e.error && e.error.stack || e.message)));
try { w.eval(fs.readFileSync(root + "/app.js", "utf8") + "\\n;window.__pages = pages; window.__UI = UI;"); } catch (e) { errors.push("eval " + e.stack); }
const txt = (s) => [...w.document.querySelectorAll(s)].map((x) => x.textContent.replace(/\\s+/g, " ").trim());
setTimeout(async () => {
  const out = {};
  for (const tab of ["live", "positions", "risk"]) {
    try { w.__UI.desk.tab = tab; await w.__pages.desk(undefined, tab !== "live"); } catch (e) { errors.push("desk " + e.stack); }
    await new Promise((r) => setTimeout(r, 200));
    out[tab] = { hero: txt(".dk-fig.pnl"), kpis: txt(".dk-kpis > div"), map: txt("#dk-map"), exp: txt(".dk-dl"), hint: txt("#dk-exp-hint"), panels: txt(".panel") };
  }
  out.errors = errors.slice(0, 5);
  out.page = w.document.body.textContent.replace(/\\s+/g, " ");
  console.log(JSON.stringify(out));
  process.exit(0);
}, 300);
"""


def render(desk: dict) -> dict:
    return run_node(RENDER % {"root": json.dumps(str(STATIC)), "desk": json.dumps(desk)}, {"NODE_PATH": os.environ.get("NODE_PATH", "")})


def render_text(desk: dict) -> str:
    """The whole page's text, as rendered with the desk's last tab open (the hero, dials and banners are on every tab)."""
    return render(desk)["page"]


@jsdom
def test_the_full_stack_headline_names_what_realized_and_open_do_not_explain():
    desk = json.loads(FIXTURE.read_text())
    FW = desk["full"]["windows"]["track"]
    assert desk["live"]["windows"]["track"]["exact"] is False and FW["total"] - FW["realized"] - FW["open"] == pytest.approx(7.5)
    out = render(desk)
    hero = " ".join(out["live"]["hero"])
    assert not out["errors"], out["errors"]
    assert "other +$7.50" in hero                                              # was hidden: the parts did not add to the headline
    exact = json.loads(FIXTURE.read_text())
    exact["full"]["windows"]["track"]["total"] -= 7.5
    exact["live"]["windows"]["track"]["exact"] = True
    assert "other" not in " ".join(render(exact)["live"]["hero"])


@jsdom
def test_the_page_shows_a_dash_for_positions_that_could_not_be_read_and_how_old_the_read_is():
    desk = json.loads(FIXTURE.read_text())
    L, F, Rk = desk["live"], desk["full"], desk["risk"]
    L.update(open=None, upnl=None, upnl_exchange=None, positions_known=False)      # as live_account answers when the clearinghouse read fails
    F.update(upnl=None, account_upnl=None, account_positions_known=False)
    F["open"] = [p for p in F["open"] if p.get("carried")]
    F["windows"]["track"]["open"] = None
    F["exposure"].update(longs=None, shorts=None, gross=None, net=None, positions=None, leverage=None, account_gross=None, account_positions=None)
    Rk.update(positions=None, liquidation=None, gross=None, net=None, longs=None, shorts=None, leverage=None, positions_known=False, top=[], margin_used=None)
    F["attribution"] = {"ok": False, "error": "the account's open positions could not be read"}
    desk.update(account_read_age_s=300, account_read_at="2026-11-18T02:00:00Z")
    out = render(desk)
    assert not out["errors"], out["errors"]
    live, pos, risk = out["live"], out["positions"], out["risk"]
    tile = next(k for k in live["kpis"] if k.startswith("Open P&L now"))
    assert tile.startswith("Open P&L now, full stack–– on the account – + 5 carried") and "$0.00" not in tile
    assert live["map"] == ["The open positions could not be read just now."]
    assert "– positions: – on the account" in live["hint"][0]
    assert any("Nearest liquidation–" in x for x in live["exp"]) and not any("none within 100%" in x for x in live["exp"])
    assert "read 5 min ago" in " ".join(live["hero"])
    assert any("could not be read just now" in x and "Open positions" in x for x in pos["panels"])
    assert any(x.startswith("Exposure– perp positions") and "Gross–Net–" in x for x in risk["panels"])
    assert any("Not known: the open positions could not be read" in x for x in risk["panels"])
    assert any("realized only on the account: its open positions could not be read" in x for x in live["panels"])
    alone = json.loads(json.dumps(desk))
    alone["full"] = {"ok": False, "error": "the carried legs could not be read"}                    # the account alone: its table is empty
    pos2 = render(alone)["positions"]["panels"]
    assert any("Not known: the open positions could not be read just now." in x for x in pos2) and not any("No open positions." in x for x in pos2)
    fresh = json.loads(FIXTURE.read_text())
    fresh.update(account_read_age_s=12)
    assert "read " not in " ".join(render(fresh)["live"]["hero"])


# ------------------------------------------------------------------------------------------------ lane H: the margin model is not mainnet's
def test_the_capital_a_standard_account_needs_pays_for_the_spot_hype_and_each_perps_margin():
    pos = [{"coin": "HYPE spot", "value": 1000.0}, {"coin": "HYPE", "side": "short", "value": 1000.0},          # the hedge: 10x
           {"coin": "BTC", "side": "long", "value": 500.0}, {"coin": "ETH", "side": "short", "value": 500.0},
           {"coin": "USDT spot", "value": 50.0}]                                                               # dollars: not a position
    C = T.standard_capital(1000.0, pos, total=100.0, max_lev={"BTC": 40})
    assert C["spot_hype"] == 1000.0 and C["perp_gross"] == 2000.0 and C["perp_margin"] == pytest.approx(100 + 12.5 + 100)
    # the paper spot buys its HYPE on negative cash, so the equity already holds those dollars: the larger of the two, never the sum
    assert C["needed"] == pytest.approx(1212.5) and C["capital"] == pytest.approx(1212.5) and C["return"] == pytest.approx(100 / 1212.5)
    assert C["assumed_lev"] == ["ETH"] and T.standard_capital(5000.0, pos, max_lev={"BTC": 40})["capital"] == 5000.0
    assert T.standard_capital(1000.0, None)["capital"] is None and T.standard_capital(None, pos)["capital"] is None
    lane_h = [{"coin": "HYPE spot", "value": 200_900.0}, {"coin": "HYPE", "value": 200_900.0},     # the lane H book of 09:20
              {"coin": "ACCT", "value": 196_000.0}, {"coin": "CARR", "value": 373_000.0 - 200_900.0}]
    assert T.standard_capital(200_687.0, lane_h)["capital"] == pytest.approx(294_610.0)


def test_the_full_stack_carries_its_model_margin_labelled_and_the_capital_it_really_needs(desk_file):
    desk_file()
    A = T.live_account(address=ADDR, info=info_of())
    rows = [{"coin": "HYPE", "realized": 0.0, "upnl": 0.0, "volume": 0.0, "total": 0.0, "pilot": False, "pilot_why": "hedge", "qty": -10.0,
             "side": "short", "entry": 40.0, "mark": 40.0, "value": 400.0},
            {"coin": "HYPE spot", "realized": 0.0, "upnl": 0.0, "volume": 0.0, "total": 0.0, "pilot": False, "pilot_why": "hedge", "qty": 10.0,
             "side": "long", "entry": 40.0, "mark": 40.0, "value": 400.0}]
    F = T.full_stack(A, {**S_CARRIED, "rows": rows, "margin_use": 0.73})
    assert F["margin_model"] == "model margin (portfolio-margin assumption)" and F["margin_target"] == 0.8 and F["margin_trigger"] == 0.9
    assert T.full_stack(A, {**S_CARRIED, "margin_trigger": 0.93})["margin_trigger"] == 0.93       # the engine's own, when last_run names it
    C = F["standard"]
    acct_gross = 216.0 + 90.0                                                   # BTC and XRP on the account, at 5x (maximum not known)
    assert C["spot_hype"] == 400.0 and C["perp_gross"] == pytest.approx(acct_gross + 400.0)
    assert C["needed"] == pytest.approx(400.0 + acct_gross / 5 + 400.0 / 10) and C["capital"] == pytest.approx(max(F["equity"], C["needed"]))
    assert C["return"] == pytest.approx(F["windows"]["track"]["total"] / C["capital"])
    gone = T.live_account(address=ADDR, info=info_of(fail=("clearinghouseState",)))
    assert T.full_stack(gone, S_CARRIED)["standard"]["capital"] is None                       # positions unknown: no figure


def test_the_paper_yardstick_and_the_runners_name_the_model_and_its_trigger(desk_file, monkeypatch):
    tmp = desk_file()
    d = tmp / "exec" / "stack_combo"
    d.mkdir(parents=True)
    monkeypatch.setattr(T.D, "runner_dir", lambda name: tmp / "exec" / name)
    (d / "journal.jsonl").write_text("".join(json.dumps({"ran": T._iso(T0 + dt), "equity": eq}) + "\n" for dt, eq in [(-60_000, 10_000.0), (600_000, 10_050.0)]))
    (d / "last_run.json").write_text(json.dumps({"ran": "x", "margin_use": 0.8}))
    P = T.paper_compare()
    assert P["margin_model"].startswith("model margin") and P["margin_target"] == 0.8 and P["margin_trigger"] == 0.9
    (d / "last_run.json").write_text(json.dumps({"ran": "x", "margin_use": 0.8, "margin_trigger": 0.95}))
    assert T.paper_compare()["margin_trigger"] == 0.95


def test_the_desk_says_which_dollars_each_equity_counts(desk_file):
    desk_file()
    tn = T.live_account(address=ADDR, info=info_of())
    mn = T.live_account(address=ADDR, testnet=False, info=info_of())
    assert "USDC + USDT + USDH" in tn["equity_counts"] and "testnet copy" in tn["equity_counts"]
    assert "pilot counts USDC only" in mn["equity_counts"]


def test_the_mainnet_pilots_80_percent_is_said_to_be_real_exchange_margin():
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "the ceiling is 80%" not in js and "Stack margin model" not in js and "≈${pc(CP.return * gearX)}" not in js
    assert js.count("real exchange margin, at most 80% used, 2x gross, no HYPE hedge") == 1                    # the armed banner
    assert "on real exchange margin (at most 80% used, 2x gross, no HYPE hedge)" in js                          # disarmed banner
    assert "The pilot runs on real exchange margin: at most 80% used, 2x gross, no HYPE hedge." in js           # readiness chip
    assert "This 80% is the real margin Hyperliquid holds on the account, with no HYPE hedge" in js             # Go live shut-offs


@jsdom
def test_the_desk_labels_the_model_margin_and_shows_the_return_on_the_capital_it_really_needs():
    desk = json.loads(FIXTURE.read_text())
    F = desk["full"]
    F.update(gear=3, margin_target=0.8, margin_trigger=0.9, margin_model="model margin (portfolio-margin assumption)",
             standard={"capital": 20_000.0, "needed": 20_000.0, "return": 46.116 / 20_000.0, "equity": 10_581.0, "spot_hype": 15_000.0,
                       "perp_gross": 25_000.0, "perp_margin": 5_000.0, "perp_lev": 5.0, "hedge_lev": 10.0, "assumed_lev": ["BTC"]})
    desk["live"]["equity_counts"] = "spot USDC + USDT + USDH, as the testnet copy counts it"
    out = render(desk)
    assert not out["errors"], out["errors"]
    hero, panels = " ".join(out["live"]["hero"]), " ".join(out["live"]["panels"])
    page = render_text(desk)
    assert "Model margin" in page and "portfolio-margin assumption" in page and ("cuts past 90%" in page or "cuts at 90%" in page)
    assert "of its model margin, a portfolio-margin assumption" in hero and "the ceiling is 80%" not in page
    assert "approximate, the return times the gear, on the same portfolio-margin model" in hero
    assert "+0.23% on the capital it really needs" in hero.replace("(", "").replace(")", "")
    assert "Return on the capital it really needs: +0.23%." in page
    assert "spot HYPE $15,000 + margin $5,000 on $25,000 of perps (at an assumed 5x, the HYPE hedge 10x) = $20,000 (equity $10,581)." in page
    assert "account equity counts spot USDC + USDT + USDH, as the testnet copy counts it" in page
    assert "what mainnet would post." not in page


# ------------------------------------------------------------------------------------------------ lane F: market data (F-4, F-5)
def test_one_address_keeps_a_separate_history_on_each_network(tmp_path, monkeypatch):
    monkeypatch.setattr(T.D, "APP", tmp_path)
    key = lambda f: (f.get("tid"), f.get("hash"), f.get("oid"), f.get("time"))
    tn_fills = [{"tid": i, "hash": f"t{i}", "oid": i, "time": T0 + i * 60_000} for i in range(30)]
    mn_fills = [{"tid": 1000 + i, "hash": f"m{i}", "oid": 1000 + i, "time": T0 - 86_400_000 + i * 60_000} for i in range(5)]
    venue = lambda rows: (lambda body: [r for r in rows if r["time"] >= int(body.get("startTime") or 0)][:2000])
    legacy = tmp_path / "cache" / f"userFillsByTime_{ADDR[-8:]}.json"          # written before the fix: maybe both networks mixed
    legacy.parent.mkdir(parents=True)
    legacy.write_text(json.dumps(tn_fills))
    T._KEPT.clear()
    mn = T._paged(venue(mn_fills), "userFillsByTime", ADDR, 2000, key, keep=True, testnet=False)
    assert sorted(f["hash"] for f in mn) == sorted(f["hash"] for f in mn_fills)       # was the testnet's 30 fills and none of its own
    assert not legacy.exists()                                                     # discarded, never read
    tn = T._paged(venue(tn_fills), "userFillsByTime", ADDR, 2000, key, keep=True, testnet=True)
    assert len(tn) == 30 and all(f["hash"].startswith("t") for f in tn)
    names = sorted(p.name for p in (tmp_path / "cache").glob("*.json"))
    assert names == [f"userFillsByTime_mn_{ADDR[-8:]}.json", f"userFillsByTime_tn_{ADDR[-8:]}.json"]
    T._KEPT.clear()                                                                # a restart: each network's own file answers
    assert all(f["hash"].startswith("m") for f in T._paged(venue(mn_fills), "userFillsByTime", ADDR, 2000, key, keep=True, testnet=False))
    with pytest.raises(ValueError):
        T._paged(venue(mn_fills), "userFillsByTime", ADDR, 2000, key, keep=True)  # a kept history must say its network
    T._KEPT.clear()


def _mf_seed(coins, last, tried=None):
    for c in coins:
        p = T._mf_path(c)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"coin": c, "rows": [[last, 1e-5]], "checked": last, "missing": False, **({"tried": tried} if tried else {})}))


def test_the_mainnet_funding_refresh_is_paced_capped_and_does_not_resend(tmp_path, monkeypatch):
    monkeypatch.setattr(T.D, "APP", tmp_path)
    H = 3_600_000
    now = T0 + 100 * H + 5 * 60_000 + 10_000                                        # HH:05:10, every coin one hour behind
    coins = [f"C{i}" for i in range(5)]
    _mf_seed(coins, now - 65 * 60_000 - 10_000)
    calls, at = [], []
    monkeypatch.setitem(T._MN_PACER, "next", 0.0)

    def info(body):
        calls.append(body["coin"])
        at.append(time.monotonic())
        return [{"coin": body["coin"], "time": body["startTime"] + 40, "fundingRate": "0.00001"}]
    out = T.refresh_mainnet_rates(coins, now - 30 * 24 * H, info=info, now_ms=now, pace_s=0.1, max_requests=3)
    assert len(calls) == 3 and min(y - x for x, y in zip(at, at[1:])) >= 0.09       # paced between requests, three a round
    assert sum(1 for c in coins if out[c] == "next round") == 2
    calls.clear()
    T.refresh_mainnet_rates(coins, now - 30 * 24 * H, info=info, now_ms=now + 15_000, pace_s=0, max_requests=3)
    assert sorted(calls) == ["C3", "C4"]                                             # the rest, not the three already read
    calls.clear()

    def down(body):
        calls.append(body["coin"])
        raise OSError("down")
    _mf_seed(["D1"], now - 65 * 60_000 - 10_000)
    T.refresh_mainnet_rates(["D1"], now - 30 * 24 * H, info=down, now_ms=now)
    T.refresh_mainnet_rates(["D1"], now - 30 * 24 * H, info=down, now_ms=now + 15_000)          # the next warm round
    assert calls == ["D1"]                                                           # was asked again every 15 s
    T.refresh_mainnet_rates(["D1"], now - 30 * 24 * H, info=down, now_ms=now + T.MF_RETRY_MS + 1)
    assert calls == ["D1", "D1"]


def test_a_429_stops_the_round_and_backs_off_with_a_wait_that_survives_a_restart(tmp_path, monkeypatch):
    import urllib.error
    monkeypatch.setattr(T.D, "APP", tmp_path)
    H = 3_600_000
    now = T0 + 100 * H + 5 * 60_000 + 10_000
    coins = [f"C{i}" for i in range(110)]
    _mf_seed(coins, now - 65 * 60_000 - 10_000)
    calls = []

    def limited(body):
        calls.append(body)
        raise urllib.error.HTTPError("https://api.hyperliquid.xyz/info", 429, "Too Many Requests", {}, None)
    for k in range(4):                                                               # a minute of warm rounds
        T.refresh_mainnet_rates(coins, now - 30 * 24 * H, info=limited, now_ms=now + k * 15_000)
    assert len(calls) == 1                                                           # was 440, every one refused
    back = json.loads(T._mf_backoff_path().read_text())
    assert back["until"] == now + 60_000 and back["delay"] == 60.0
    _mf_seed(coins, now - 65 * 60_000 - 10_000)                                      # (the refused coin's attempt cleared, to ask it again)
    T.refresh_mainnet_rates(coins, now - 30 * 24 * H, info=limited, now_ms=now + 61_000)
    assert len(calls) == 2 and json.loads(T._mf_backoff_path().read_text())["delay"] == 120.0     # doubles
    assert list(T.refresh_mainnet_minutes(["BTC"], now, info=limited, now_ms=now + 62_000)) == ["_backoff"]
    assert len(calls) == 2                                                           # the minutes refresh honours the same wait
    ok = lambda body: [{"coin": body["coin"], "time": body["startTime"] + 40, "fundingRate": "0.00001"}]
    T.refresh_mainnet_rates(coins[-1:], now - 30 * 24 * H, info=ok, now_ms=now + 62_000 + 120_000, max_requests=1)   # a coin not asked yet
    assert json.loads(T._mf_backoff_path().read_text()) == {}                        # a round that got through clears it


def test_a_capped_minutes_read_does_not_claim_to_cover_the_rest(tmp_path, monkeypatch):
    monkeypatch.setattr(T.D, "APP", tmp_path)
    page = lambda body: [{"t": body["req"]["startTime"] + i * 60_000, "c": "1"} for i in range(5000)]
    T.refresh_mainnet_minutes(["BTC"], T0, info=page, now_ms=T0 + 30 * 86_400_000, max_requests=1)
    assert T._m1_read("BTC").checked is None and len(T._m1_read("BTC")) == 5000      # read one page of many: not "checked"


def test_the_mainnet_desk_is_rebuilt_every_20_s_only_while_the_pilot_is_armed(desk_file, monkeypatch):
    desk_file()
    from apex.live import mainnet as mn
    monkeypatch.setattr(mn, "armed", lambda *a, **k: None)
    seen = []
    monkeypatch.setattr(T.D.CACHE, "get", lambda key, ttl, fn, watch=None: seen.append((key.split(":")[-1], ttl)) or {"ok": False})
    T.live_account(address=ADDR, testnet=False, info=info_of())
    T.live_account(address=ADDR, testnet=True, info=info_of())
    assert seen == [("False", T.MN_DESK_TTL_S), ("True", 20)]
    monkeypatch.setattr(mn, "armed", lambda *a, **k: {"at": "x"})                     # armed: the desk shows mainnet
    T.live_account(address=ADDR, testnet=False, info=info_of())
    assert seen[-1] == ("False", 20)


# ------------------------------------------------------------------------------------------------ review of d9d3e8d + c6cca81
def test_old_unlabelled_history_files_are_renamed_to_their_network_unless_both_addresses_share_them(tmp_path, monkeypatch):
    monkeypatch.setattr(T.D, "APP", tmp_path)
    key = lambda r: (r["hash"], r["time"])
    TN, MN = "0x" + "1" * 32 + "aaaaaaaa", "0x" + "2" * 32 + "bbbbbbbb"
    cache = tmp_path / "cache"
    cache.mkdir()
    old = lambda a: cache / f"userFunding_{a[-8:]}.json"
    rows = [{"hash": "h1", "time": 1_000}, {"hash": "h2", "time": 10_000_000}]
    monkeypatch.setattr(T.D, "testnet_address", lambda: TN)
    monkeypatch.setattr(T, "mainnet_address", lambda: MN)
    for a in (TN, MN):
        old(a).write_text(json.dumps(rows))
    asked = []
    info = lambda body: asked.append(body["startTime"]) or []
    T._KEPT.clear()
    assert len(T._paged(info, "userFunding", TN, 500, key, keep=True, testnet=True)) == 2       # was discarded and read again from 0
    assert asked == [10_000_000 - T._OVERLAP_MS] and (cache / f"userFunding_tn_{TN[-8:]}.json").exists() and not old(TN).exists()
    assert len(T._paged(info, "userFunding", MN, 500, key, keep=True, testnet=False)) == 2      # the mainnet address's file is mainnet's
    assert (cache / f"userFunding_mn_{MN[-8:]}.json").exists() and not old(MN).exists()
    T._KEPT.clear()
    monkeypatch.setattr(T, "mainnet_address", lambda: "0x" + "3" * 32 + TN[-8:])             # both networks on one address: mixed, deleted
    shared = cache / f"userFillsByTime_{TN[-8:]}.json"
    shared.write_text(json.dumps(rows))
    asked.clear()
    T._paged(info, "userFillsByTime", TN, 2000, key, keep=True, testnet=True)
    assert not shared.exists() and asked == [0]
    T._KEPT.clear()


def test_a_funding_read_that_fails_leaves_funding_and_realized_unknown(desk_file):
    desk_file()
    out = T.live_account(address=ADDR, info=info_of(fail=("userFunding",)))
    w = out["windows"]["track"]
    assert out["funding_error"] and w["funding"] is None and w["net_realized"] is None           # was funding $0.00, realized without it
    assert w["total_pnl"] == pytest.approx(TOTAL) and w["open_change"] is None
    assert "realized –" in daily.text({"active": "testnet", "live": out, "risk": {}, "paper": {"books": []}})
    assert T.live_account(address=ADDR, info=info_of())["funding_error"] is None


def test_the_two_refresh_threads_share_one_pace(tmp_path, monkeypatch):
    monkeypatch.setattr(T.D, "APP", tmp_path)
    monkeypatch.setitem(T._MN_PACER, "next", 0.0)
    H, now = 3_600_000, int(time.time() * 1000)
    coins = [f"C{i}" for i in range(8)]
    _mf_seed(coins, now - 66 * 60_000)
    stamps, lk = [], threading.Lock()

    def info(body):
        with lk:
            stamps.append(time.monotonic())
        if body["type"] == "fundingHistory":
            return [{"time": body["startTime"] + 40, "fundingRate": "0.00001"}]
        return [{"t": body["req"]["startTime"] + i * 60_000, "c": "1"} for i in range(5)]
    a = threading.Thread(target=T.refresh_mainnet_rates, args=(coins, now - 2 * H), kwargs=dict(info=info, now_ms=now, pace_s=0.05))
    b = threading.Thread(target=T.refresh_mainnet_minutes, args=(coins, now - 600_000), kwargs=dict(info=info, now_ms=now, pace_s=0.05))
    a.start(), b.start(), a.join(), b.join()
    gaps = [y - x for x, y in zip(sorted(stamps), sorted(stamps)[1:])]
    assert len(stamps) == 16 and min(gaps) >= 0.04                                 # one request per pace across both threads, not two
    assert T.MF_PACE_S >= 3.0


def test_the_shared_budget_is_asked_and_a_refusal_stops_the_round(tmp_path, monkeypatch):
    import sys
    import types
    monkeypatch.setattr(T.D, "APP", tmp_path)
    H = 3_600_000
    now = T0 + 100 * H + 5 * 60_000 + 10_000
    coins = ["C0", "C1"]
    _mf_seed(coins, now - 66 * 60_000)
    asks, sent = [], []
    rl = types.ModuleType("apex.ratelimit")
    rl.acquire = lambda weight, priority="research", bucket="mainnet", block=True, **k: asks.append((weight, priority, block)) or False
    monkeypatch.setitem(sys.modules, "apex.ratelimit", rl)
    import apex
    monkeypatch.setattr(apex, "ratelimit", rl, raising=False)              # once apex.ratelimit is imported, `from apex import` reads the attribute
    monkeypatch.setattr(T, "_info", lambda body, testnet=True, timeout=12: sent.append(body) or [])
    out = T.refresh_mainnet_rates(coins, now - 30 * 24 * H, now_ms=now, pace_s=0)
    assert asks == [(20, "research", False)] and sent == [] and out == {"C0": "budget", "C1": "budget"}
    assert "tried" not in json.loads(T._mf_path("C0").read_text())                  # not asked, so first in line next round
    rl.acquire = lambda *a, **k: True
    T.refresh_mainnet_rates(coins, now - 30 * 24 * H, now_ms=now, pace_s=0)
    assert [b["coin"] for b in sent] == ["C0", "C1"]


def test_only_a_runner_with_the_margin_watch_names_its_trigger(tmp_path, monkeypatch):
    monkeypatch.setattr(D, "runner_dir", lambda name: tmp_path / name)
    for name, last in (("paper", {"ran": "x"}), ("stack_combo", {"ran": "x", "margin_use": 0.7})):
        (tmp_path / name).mkdir()
        (tmp_path / name / "last_run.json").write_text(json.dumps(last))
    assert D.runner_summary("paper")["margin_trigger"] is None
    assert D.runner_summary("stack_combo")["margin_trigger"] == 0.9


def test_the_testnet_runner_counts_from_the_owners_reset_not_the_first_deposit(tmp_path, monkeypatch):
    """2026-11-19: Overview showed the testnet copy at +19,494 % since start (counted from $1,014 before the demo funds)."""
    import json
    from apex.app import data as D
    d = tmp_path / "state" / "hl_core_exec" / "stack_combo" / "testnet"
    d.mkdir(parents=True)
    (d / "gap.json").write_text(json.dumps({"from": "2026-11-16 09:22:40", "testnet_equity_from": 1014.4}))
    (d / "last_fast.json").write_text(json.dumps({"equity": 198445.0}))
    (tmp_path / "state" / "app").mkdir(parents=True)
    (tmp_path / "state" / "app" / "desk.json").write_text(json.dumps({"testnet_since": "2026-11-18T02:11:30Z", "testnet_baseline_equity": 200120.24}))
    monkeypatch.setattr(D, "STATE", tmp_path / "state")
    monkeypatch.setattr(D, "runner_dir", lambda name: d)
    (tmp_path / "testnet").mkdir()
    (tmp_path / "testnet" / "runner.txt").write_text("stack_combo")
    monkeypatch.setattr(D, "TESTNET", tmp_path / "testnet")
    assert D.runner_summary("stack/testnet")["start_equity"] == 1014.4          # an old copy keeps its own start
    r = D.runner_summary("stack_combo/testnet")
    assert r["start_equity"] == 200120.24 and abs(r["return"] - (198445.0 / 200120.24 - 1)) < 1e-12
    # owner, 2026-11-19: "the drawdown should calculate from the reset, not before". The runner's stop keeps its all-time peak, shown beside it.
    (d / "risk.json").write_text(json.dumps({"peak": 203531.33}))
    (d / "last_fast.json").write_text(json.dumps({"equity": 198445.0, "drawdown": 1 - 198445.0 / 203531.33}))
    r = D.runner_summary("stack_combo/testnet")
    assert r["peak"] == 200120.24 and abs(r["drawdown"] - (1 - 198445.0 / 200120.24)) < 1e-12
    assert r["stop_peak"] == 203531.33 and abs(r["stop_drawdown"] - (1 - 198445.0 / 203531.33)) < 1e-12
    assert D.runner_summary("stack/testnet")["peak"] == 198445.0                   # an old copy counts from its own start, like its return


def test_a_runner_switch_keeps_the_carried_legs_baseline(tmp_path, monkeypatch):
    """2026-11-19: the testnet copy switched stack_combo -> stack_max; the handover copied the shadow book, but the desk dropped the reset's
    shadow baseline (saved for stack_combo) and the carried figure jumped from -$614 to +$1,419."""
    import json
    from apex.app import data as D, trading as T
    monkeypatch.setattr(D, "EXEC", tmp_path)
    (tmp_path / "stack_max" / "testnet").mkdir(parents=True)
    (tmp_path / "stack_max" / "testnet" / "handover.json").write_text(json.dumps({"t": "2026-11-19T05:52:37", "from": "stack_combo", "to": "stack_max"}))
    since = T.parse_ms("2026-11-18T02:11:30Z")
    assert T._lineage("stack_max", since) == ["stack_max", "stack_combo"]
    assert T._lineage("stack_max", T.parse_ms("2026-11-20T00:00:00Z")) == ["stack_max"]      # a handover before the reset is not part of it
    desk = {"testnet_baseline_shadow": {"runner": "stack_combo", "equity": 5230.37}}
    assert T._shadow_baseline(desk, "stack_max", ["stack_max", "stack_combo"])[0]["equity"] == 5230.37
    assert T._shadow_baseline(desk, "stack_max")[0] is None

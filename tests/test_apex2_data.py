import json
from datetime import datetime, timezone

from apex.app import apex2_data as A


def test_the_apex2_page_reads_tables_and_files_only(tmp_path, monkeypatch):
    monkeypatch.setattr(A, "LIQ", tmp_path / "none.json")
    A._cache.clear()
    monkeypatch.setattr(A, "SHADOW", tmp_path)
    p = A.page()
    names = {v["name"] for v in p["venues"]}
    assert {"hyperliquid", "binance", "icmarkets"} <= names and p["liquidation"] is None and p["trials"] > 0
    assert "stack_core" in p["runners"]["stack"]
    ic = next(v for v in A.venues(datetime(2026, 11, 21, 12, tzinfo=timezone.utc)) if v["name"] == "icmarkets")
    assert ic["now"]["open"] is False and "verified" not in ic
    json.dumps(p, default=str)
    src = open(A.__file__, encoding="utf-8").read()
    assert "requests" not in src


# ------------------------------------------------------------------------------------------------ 2026-11-20: the panels connected
import pytest


@pytest.fixture()
def a2(tmp_path, monkeypatch):
    """apex2_data with every state path in tmp_path, and nothing cached."""
    for name in ("MAINNET", "TESTNET", "EXEC", "IDEAS", "SHOCKS", "TREASURY"):
        monkeypatch.setattr(A, name, tmp_path / name.lower())
    monkeypatch.setattr(A, "HEALTH", tmp_path / "health.json")
    monkeypatch.setattr(A, "LIQ", tmp_path / "none.json")
    monkeypatch.setattr(A, "SHADOW", tmp_path / "noshadow")
    A._cache.clear()
    return tmp_path


def _w(p, obj):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(obj if isinstance(obj, str) else json.dumps(obj), encoding="utf-8")


def test_stops_are_read_from_each_copys_own_record(a2):
    _w(a2 / "testnet" / "runner.txt", "stack_core\n")
    _w(a2 / "testnet" / "EXCH_STOPS", "")
    _w(a2 / "exec" / "stack_core" / "testnet" / "exch_stops.json", {"on": True, "ran": "2026-11-20T08:00:00", "pct": 0.2, "failed": {"SOL": "Rejected"},
        "resting": {"BTC": {"coin": "BTC", "cloid": "0xab", "side": -1, "qty": 0.01, "trigger": 72000.0},
                    "xyz:GOLD": {"coin": "xyz:GOLD", "side": 1, "qty": 2, "trigger": 4100.0}}})
    st = A.stops()
    t = st["testnet"]
    assert t["on"] is True and t["runner"] == "stack_core" and t["ran"] == "2026-11-20T08:00:00" and t["failed"] == {"SOL": "Rejected"}
    assert {r["coin"]: r["protects"] for r in t["resting"]} == {"BTC": "long", "xyz:GOLD": "short"}
    assert t["source"].endswith("stack_core/testnet/exch_stops.json") and "cloid" not in json.dumps(t["resting"])
    m = st["mainnet"]
    assert m["on"] is False and m["recorded"] is False and m["resting"] == []
    _w(a2 / "mainnet" / "config.json", {"exch_stops": "true", "address": "0x" + "1" * 40})          # a typed string is not the switch
    assert A.stops()["mainnet"]["on"] is False
    _w(a2 / "mainnet" / "config.json", {"exch_stops": True, "exch_stop_pct": 0.3})
    assert A.stops()["mainnet"]["on"] is True and A.stops()["mainnet"]["pct"] == 0.3


def test_a_testnet_runner_name_that_is_not_a_folder_name_is_ignored(a2):
    _w(a2 / "testnet" / "runner.txt", "../../etc")
    t = A.stops()["testnet"]
    assert t["runner"] is None and t["error"] and t["resting"] == []


def test_the_clock_uses_hl_status_verdict(a2):
    assert A.clock() == {"source": (a2 / "health.json").as_posix(), "measured": False}
    now = datetime(2026, 11, 20, 9, tzinfo=timezone.utc)
    _w(a2 / "health.json", {"clock": {"skew_s": 12.5, "prev_skew_s": 1.0, "at": "2026-11-20T08:30:00"}})
    c = A.clock(now)
    assert c["measured"] and c["skew_s"] == 12.5 and "+12.5 s" in c["line"] and c["bad"] and c["hard_s"] == 10.0
    _w(a2 / "health.json", {"clock": {"skew_s": -0.4, "at": "2026-11-20T08:30:00"}})
    assert A.clock(now)["bad"] == []


def test_the_checklist_says_set_or_not_and_never_the_address(a2):
    addr, agent = "0x" + "a" * 40, "0x" + "b" * 40
    ac = A.accounts()
    by = {i["key"]: i for i in ac["items"]}
    assert set(by) == {"hl_main", "hl_agent", "binance", "okx", "bybit", "icmarkets", "deribit", "tokyo", "cold"}
    assert by["hl_main"]["status"] == "not set up" and by["binance"]["status"] == "not set up" and by["cold"]["status"] == "not set up"
    _w(a2 / "mainnet" / "config.json", {"address": addr, "agent_address": agent})
    ac = A.accounts()
    by = {i["key"]: i for i in ac["items"]}
    assert by["hl_main"]["status"] == "connected" and by["hl_agent"]["status"] == "connected" and ac["counts"]["connected"] == 2
    text = json.dumps(ac).lower()
    assert "a" * 40 not in text and "b" * 40 not in text and "0xaaaa" not in text


def test_the_checklist_follows_the_venue_profiles_order_path(a2, monkeypatch):
    from dataclasses import replace
    from apex import venue_profiles as vp
    monkeypatch.setitem(vp.PROFILES, "okx", replace(vp.PROFILES["okx"], order_path="testnet"))
    monkeypatch.setitem(vp.PROFILES, "icmarkets", replace(vp.PROFILES["icmarkets"], order_path="read-only"))
    by = {i["key"]: i["status"] for i in A.accounts()["items"]}
    assert by["okx"] == "demo" and by["icmarkets"] == "connected" and by["bybit"] == "not set up"


def test_the_treasury_ledger_is_read_newest_first_with_addresses_shortened(a2):
    assert A.ledger() == {"source": (a2 / "treasury").as_posix(), "files": [], "rows": [], "unreadable": 0}
    _w(a2 / "treasury" / "sweeps.jsonl", "\n".join([json.dumps({"t": "2026-11-01T00:00:00", "kind": "sweep", "usd": 100, "to": "0x" + "c" * 40}),
                                                     json.dumps({"t": "2026-11-05T00:00:00", "kind": "transfer", "usd": 50}), "{half"]))
    lg = A.ledger()
    assert [r["kind"] for r in lg["rows"]] == ["transfer", "sweep"] and lg["unreadable"] == 1
    assert lg["rows"][1]["to"] == "0xcccc…cccc"


def test_candles_go_through_the_injected_post_and_are_cached_a_minute(a2):
    calls = []

    def post(body):
        calls.append(body)
        return [{"t": 2000, "o": "2", "h": "3", "l": "1", "c": "2.5", "v": "9"}, {"t": 1000, "o": "1", "h": "2", "l": "0.5", "c": "2", "v": "1"}, {"t": "bad"}]

    r = A.candles("ETH", "1h", post=post, now_ms=10_000_000)
    assert r["ok"] and r["candles"] == [[1000, 1.0, 2.0, 0.5, 2.0, 1.0], [2000, 2.0, 3.0, 1.0, 2.5, 9.0]]
    b = calls[0]
    assert b["type"] == "candleSnapshot" and b["req"]["coin"] == "ETH" and b["req"]["interval"] == "1h" and b["req"]["endTime"] == 10_000_000
    assert A.candles("ETH", "1h", post=post)["candles"] == r["candles"] and len(calls) == 1          # cached
    assert A.candles("HYPE spot", "1h", post=post)["coin"] == "HYPE" and len(calls) == 2
    assert A.candles("xyz:GOLD", "4h", post=post)["ok"]


def test_a_failed_or_empty_candle_read_says_why_and_draws_nothing(a2):
    def boom(body):
        raise OSError("connection refused")
    r = A.candles("BTC", "1h", post=boom)
    assert r["ok"] is False and "OSError" in r["error"] and "candles" not in r
    r = A.candles("NOPE", "1h", post=lambda b: [])
    assert r["ok"] is False and "no 1h candles" in r["error"]
    r = A.candles("SOL", "1h", post=lambda b: {"error": "x"})
    assert r["ok"] is False and "candles" not in r


def test_a_bad_coin_or_interval_sends_nothing(a2):
    sent = []
    for coin, iv in (("../etc", "1h"), ("BTC&x=1", "1h"), ("", "1h"), ("BTC", "7m")):
        assert A.candles(coin, iv, post=lambda b: sent.append(b) or [])["ok"] is False
    assert sent == []


def test_candle_reads_are_limited_a_minute(a2, monkeypatch):
    monkeypatch.setattr(A, "CANDLE_READS_MIN", 3)
    post = lambda b: [{"t": 1, "o": 1, "h": 1, "l": 1, "c": 1}]
    assert all(A.candles(c, "1h", post=post)["ok"] for c in ("A", "B", "C"))
    r = A.candles("D", "1h", post=post)
    assert r["ok"] is False and "try again" in r["error"]
    assert A.candles("A", "1h", post=post)["ok"]                         # a cached answer is no new read


def test_ideas_are_read_newest_run_first_each_name_once(a2):
    assert A.ideas()["missing"] is True and A.ideas()["ideas"] == []
    _w(a2 / "ideas" / "20261120T064239Z.json", {"created": "2026-11-20T06:42:39+00:00", "status": "unregistered, not trials", "errors": {"volatility": "x"},
        "queue": [{"name": "wallet_exit", "lens": "propagation", "mechanism": "skilled wallets leave first", "signal": "s"},
                  {"name": "old_only", "lens": "behaviour", "mechanism": "m"}], "rejected": [{"name": "bad", "why": ["missing signal"]}]})
    _w(a2 / "ideas" / "20261120T064239Z_tandem.json", {"created": "2026-11-20T07:00:00+00:00",
        "queue": [{"name": "wallet_exit", "lens": "propagation", "mechanism": "skilled wallets leave first", "review": {"survival": 7, "fatal_flaw": "few events", "restates": "none"}},
                  {"name": "triaged_one", "lens": "breed", "mechanism": "m2", "triage": {"status": "next to register", "why": "clean"}}], "rejected": []})
    _w(a2 / "ideas" / "notes_20261120.md", "# desk notes\nlook at exits")
    _w(a2 / "ideas" / "broken.json", "{")
    I = A.ideas()
    by = {i["name"]: i for i in I["ideas"]}
    assert set(by) == {"wallet_exit", "old_only", "triaged_one"} and I["total"] == 3
    assert by["wallet_exit"]["file"].endswith("_tandem.json") and by["wallet_exit"]["triage"]["status"] == "reviewed 7/10"
    assert by["wallet_exit"]["premise"] == "skilled wallets leave first" and by["wallet_exit"]["lens"] == "propagation"
    assert by["triaged_one"]["triage"] == {"status": "next to register", "why": "clean"} and by["old_only"]["triage"]["status"] == "not triaged"
    runs = {r["file"]: r for r in I["runs"]}
    assert runs["broken.json"]["error"] and runs["20261120T064239Z.json"]["rejected"] == 1 and runs["20261120T064239Z.json"]["errors"] == ["volatility"]
    assert I["notes"][0]["file"] == "notes_20261120.md" and "look at exits" in I["notes"][0]["text"]


def test_shocks_are_the_last_48_hours_newest_first(a2):
    now = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)
    assert A.shocks(now=now) == [] and A.shock_recorder()["files"] == 0
    ev = lambda t, coin: json.dumps({"type": "wallet_exit", "coin": coin, "size": 1.5, "source": "wallet book", "detected_at": t, "links": ["ETH"]})
    _w(a2 / "shocks" / "2026-11-15.jsonl", ev("2026-11-15T10:00:00+00:00", "OLD"))
    _w(a2 / "shocks" / "2026-11-18.jsonl", ev("2026-11-18T11:00:00+00:00", "TOO_OLD") + "\n" + ev("2026-11-18T13:00:00+00:00", "SOL"))
    _w(a2 / "shocks" / "2026-11-20.jsonl", "\n".join([ev("2026-11-20T11:00:00Z", "BTC"), ev("2026-11-20T09:00:00", "HYPE"), "{half",
                                                       json.dumps({"type": "x", "coin": "NOTIME"})]))
    got = A.shocks(now=now)
    assert [e["coin"] for e in got] == ["BTC", "HYPE", "SOL"]
    assert set(got[0]) == {"type", "coin", "size", "source", "detected_at", "links", "file"} and got[0]["links"] == ["ETH"]
    assert A.shock_recorder() == {"source": (a2 / "shocks").as_posix(), "files": 3, "newest": "2026-11-20.jsonl"}


def test_the_page_carries_the_new_parts_and_one_failing_part_costs_only_itself(a2, monkeypatch):
    p = A.page()
    assert {"stops", "clock", "accounts", "ledger", "shock_recorder"} <= set(p)
    json.dumps(p, default=str)
    monkeypatch.setattr(A, "clock", lambda: 1 / 0)
    p = A.page()
    assert "ZeroDivisionError" in p["clock"]["error"] and p["accounts"]["total"] == 9


def test_stops_carry_the_per_leg_sizing_as_the_config_holds_it_read_only(a2):
    _w(a2 / "mainnet" / "config.json", {"exch_stops": True})
    m = A.stops()["mainnet"]
    assert m["by_weight"] is False and m["leg_loss"] == 0.005                      # default: off, half a percent of the account
    _w(a2 / "mainnet" / "config.json", {"exch_stops": True, "exch_stop_by_weight": "true", "exch_stop_leg_loss": 0.004})
    assert A.stops()["mainnet"]["by_weight"] is False                              # a typed string is not the switch
    _w(a2 / "mainnet" / "config.json", {"exch_stops": True, "exch_stop_by_weight": True, "exch_stop_leg_loss": 0.004})
    m = A.stops()["mainnet"]
    assert m["by_weight"] is True and m["leg_loss"] == 0.004
    _w(a2 / "mainnet" / "config.json", {"exch_stop_by_weight": True, "exch_stop_leg_loss": 0.5})
    assert A.stops()["mainnet"]["leg_loss"] is None                                # outside 0.1 to 1 %: not readable, never invented

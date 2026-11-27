"""Track 2 Go-Live P1 (Lane B Strike L6, 2026-11-27), apex/live/mainnet.py:
  1. The leverage warm-up: every planned opening's market is read before the pass's first opening order, past the old 10-a-pass cap, paced
     through apex.ratelimit, kept 12 hours, and anything not read counts at 1x (the high side). A reduction never waits on it.
  2. testnet_health fails closed: green only for an active testnet copy with a recent trade; red under FLATTEN/HALT, after a handover,
     with no trade in 24 h, and on telemetry that is missing, damaged or wrongly dated. The "approved" line names the runner's real terms.
No network, no key, no order leaves the process: every read is a fake post and every exchange a FakeEx."""
from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest
import requests

from apex import ratelimit
from apex.desk.execution import Fill, Order
from apex.live import mainnet as M
from tests.test_mainnet import ADDR, NOW, FakeEx, Resp, fake_post, ready_cfg

COINS = [f"C{i:02d}" for i in range(41)] + ["BTC"]          # a 42-order first pass: four times the old cap of 10 reads


@pytest.fixture(autouse=True)
def here(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)                              # every state path is relative: each test gets its own state/
    return tmp_path


class Refused(Resp):
    def raise_for_status(self):
        raise requests.HTTPError("429 Too Many Requests")


def lev_post(reads: list, answers=None, default=5, on_read=None):
    """fake_post, with activeAssetData answered per coin: a leverage dict, a whole response, or an exception to raise."""
    base = fake_post()

    def post(url, json=None, timeout=None):
        if json["type"] != "activeAssetData":
            return base(url, json=json, timeout=timeout)
        reads.append((json["coin"], timeout))
        if on_read is not None:
            on_read()
        a = (answers or {}).get(json["coin"], {"type": "cross", "value": default})
        if isinstance(a, BaseException):
            raise a
        return a if isinstance(a, Resp) else Resp({"leverage": a})
    return post


@pytest.fixture
def paced(monkeypatch):
    """apex.ratelimit.acquire as the warm-up calls it: recorded, and always granted (no test waits on the bucket)."""
    calls = []
    monkeypatch.setattr(ratelimit, "acquire", lambda w, p="research", max_wait=None, sleep=None: calls.append((w, p, max_wait)) or True)
    return calls


# ------------------------------------------------------------------------------------------------ 1 the leverage warm-up
def test_the_warm_up_reads_every_planned_coin_past_the_old_cap_paced_and_kept_for_12_hours(paced):
    reads = []
    w = M.warm_leverage(ADDR, COINS, lev_post(reads))
    assert len(COINS) == 42 > M.LEV_READS_PER_PASS
    assert w["read"] == 42 and w["failed"] == w["skipped"] == w["cached"] == 0 and set(w["lev"]) == set(COINS) and set(w["lev"].values()) == {5.0}
    assert [p[:2] for p in paced] == [(20, "research")] * 42 and all(0 < p[2] <= M.LEV_WARM_S for p in paced)    # yields to orders, bounded
    assert all(t == M.LEV_READ_TIMEOUT_S for _, t in reads)
    assert set(json.loads(M.LEV_CACHE.read_text())) == set(COINS)
    again = M.warm_leverage(ADDR, COINS, lev_post(reads))                     # the next pass: all from the 12-hour cache, no read
    assert len(reads) == 42 and again["cached"] == 42 and again["read"] == 0 and again["lev"] == w["lev"]
    cache = json.loads(M.LEV_CACHE.read_text())
    cache["C00"]["at"] = (pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=13)).isoformat()
    cache["C01"]["at"] = (pd.Timestamp.now(tz="UTC") + pd.Timedelta(hours=1)).isoformat()      # dated ahead: not trusted either
    M._save(M.LEV_CACHE, cache)
    third = M.warm_leverage(ADDR, COINS, lev_post(reads))
    assert third["read"] == 2 and sorted(c for c, _ in reads[42:]) == ["C00", "C01"]


@pytest.mark.parametrize("answer", [{"type": "cross", "value": "NaN"}, {"type": "cross", "value": "inf"}, {"type": "cross", "value": 0},
                                    {"type": "cross", "value": -3}, {"type": "cross", "value": 0.5}, {"type": "cross"}, {"type": "isolated", "value": 20},
                                    None, Refused({}), Resp(["not", "an", "object"]), requests.Timeout("slow"), requests.ConnectionError("down")],
                         ids=["nan", "inf", "zero", "negative", "under_1", "no_value", "isolated", "none", "http_429", "list", "timeout", "offline"])
def test_any_leverage_that_does_not_read_fails_high_to_1x_and_is_never_kept(paced, answer):
    reads = []
    w = M.warm_leverage(ADDR, ["ETH"], lev_post(reads, answers={"ETH": answer}))
    assert w["lev"] == {"ETH": 1.0} and w["failed"] == 1 and len(reads) == 1 and not M.LEV_CACHE.exists()


def test_failed_reads_in_a_row_end_the_warm_up_and_every_other_coin_counts_at_1x(paced):
    reads = []
    w = M.warm_leverage(ADDR, COINS, lev_post(reads, answers={c: requests.Timeout("no answer") for c in COINS}))
    assert len(reads) == w["failed"] == M.LEV_WARM_FAILS and w["skipped"] == 42 - M.LEV_WARM_FAILS and set(w["lev"].values()) == {1.0}
    one_good = {c: requests.Timeout("no answer") for c in COINS[:2]}           # a failure, then an answer: the count starts again
    w = M.warm_leverage(ADDR, COINS[:6], lev_post(reads, answers={**one_good, COINS[3]: requests.Timeout("x")}))
    assert w["failed"] == 3 and w["read"] == 3 and w["skipped"] == 0


def test_the_warm_up_stops_at_its_read_cap_its_time_budget_a_short_rate_budget_or_no_address(monkeypatch, paced):
    reads = []
    monkeypatch.setattr(M, "LEV_WARM_MAX", 5)
    w = M.warm_leverage(ADDR, COINS, lev_post(reads))
    assert w["read"] == 5 and w["skipped"] == 37 and sorted(w["lev"].values()) == [1.0] * 37 + [5.0] * 5
    monkeypatch.setattr(M, "LEV_WARM_MAX", 45)
    M.LEV_CACHE.unlink()
    clock = [0.0]
    w = M.warm_leverage(ADDR, COINS, lev_post(reads, on_read=lambda: clock.__setitem__(0, clock[0] + 12.0)), clock=lambda: clock[0])
    assert w["read"] == 3 and w["skipped"] == 39                                # 30 s budget, 12 s a read: three reads, the rest at 1x
    M.LEV_CACHE.unlink()
    monkeypatch.setattr(ratelimit, "acquire", lambda w, p="research", max_wait=None, sleep=None: False)    # the shared budget stayed short
    n = len(reads)
    w = M.warm_leverage(ADDR, COINS[3:7], lev_post(reads))
    assert w["skipped"] == 4 and len(reads) == n and set(w["lev"].values()) == {1.0}
    assert M.warm_leverage("", COINS[3:7], lev_post(reads))["skipped"] == 4 and len(reads) == n     # no address: nothing to read


def _armed_venue(monkeypatch, post):
    M._save(M.ARMED, {"at": "now"})
    monkeypatch.setattr(M, "sent_price", lambda ex, sym, mid, side, slippage=None: mid)
    v = M.MainnetVenue(FakeEx(), ADDR, 5000.0, post)
    monkeypatch.setattr(v, "real_account", lambda: (100000.0, {}, 0.0))
    return v


def test_the_venue_warms_every_planned_opening_once_at_its_first_opening_and_never_for_a_reduction(monkeypatch, paced):
    reads = []
    v = _armed_venue(monkeypatch, lev_post(reads))
    close = Order("BTC", -1, 0.001, True, 100000.0, "0x" + "c" * 32)
    plan = [close] + [Order(c, 1, 0.001, False, 100000.0, "0x%032x" % i) for i, c in enumerate(COINS)]
    for o in plan:
        assert v.venue_order(o, {}) == (o, "")                                 # before the gate: nothing read, nothing changed
    assert v._planned == set(COINS) and reads == []
    assert v.submit(close).ok and reads == []                                  # the reduction goes first and never waits on a read
    f = v.submit(plan[-1])                                                     # the first opening (BTC): all 42 read at once
    assert f.ok and len(reads) == 42 and v.lev_warm == {"cached": 0, "read": 42, "failed": 0, "skipped": 0}
    assert [v.leverage(c) for c in COINS] == [5.0] * 42 and len(reads) == 42   # leverage() has every one: no read of its own
    assert v.submit(Order("BTC", 1, 0.001, False, 100000.0, "0x" + "d" * 32)).ok and len(reads) == 42
    nxt = _armed_venue(monkeypatch, lev_post(reads))                           # the next pass: the 12-hour cache, 0 reads
    for o in plan:
        nxt.venue_order(o, {})
    assert nxt.submit(Order("BTC", 1, 0.001, False, 100000.0, "0x" + "e" * 32)).ok
    assert len(reads) == 42 and nxt.lev_warm == {"cached": 42, "read": 0, "failed": 0, "skipped": 0}


def test_a_close_under_halt_or_flatten_never_waits_on_or_fails_for_a_leverage_read(monkeypatch, paced):
    reads = []
    v = _armed_venue(monkeypatch, lev_post(reads, answers={"BTC": requests.Timeout("down")}))
    v.venue_order(Order("BTC", 1, 0.001, False, 100000.0, "0x" + "a" * 32), {})
    M.HALT.write_text("x")
    assert v.submit(Order("BTC", -1, 0.001, True, 100000.0, "0x" + "b" * 32)).ok and reads == []     # a HALT's, a FLATTEN's close
    f = v.submit(Order("BTC", 1, 0.001, False, 100000.0, "0x" + "c" * 32))
    assert not f.ok and "halted" in f.error and reads == []                    # HALT refuses the opening before any read
    M.HALT.unlink()
    monkeypatch.setattr(v, "warm", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    f = v.submit(Order("BTC", 1, 0.001, False, 100000.0, "0x" + "d" * 32))     # a fault in the warm-up: leverage() as before, 1x
    assert isinstance(f, Fill) and v.leverage("BTC") == 1.0
    assert v.submit(Order("BTC", -1, 0.001, True, 100000.0, "0x" + "e" * 32)).ok


def test_readiness_warms_the_dry_runs_legs_only_while_disarmed(paced):
    ready_cfg()
    M._save(M.DRY, {"ran": NOW.isoformat(), "legs": [{"coin": c, "side": 1, "usd": 100.0} for c in COINS[:12]]})
    reads = []
    r = M.readiness(NOW, lev_post(reads))
    assert r["leverage_reads"] == {"cached": 0, "read": 12, "failed": 0, "skipped": 0} and len(reads) == 12
    assert M.readiness(NOW, lev_post(reads))["leverage_reads"]["cached"] == 12 and len(reads) == 12
    M.LEV_CACHE.unlink()
    assert "leverage_reads" not in M.readiness(NOW, lev_post(reads), save=False) and len(reads) == 12
    M._save(M.ARMED, {"at": NOW.isoformat()})
    assert "leverage_reads" not in M.readiness(NOW, lev_post(reads)) and len(reads) == 12    # armed: the loop's passes never wait on it


# ------------------------------------------------------------------------------------------------ 2 testnet_health fails closed
RAN = "2026-11-16T08:20:00"                                    # 40 minutes before NOW
TRADE = {"ran": RAN, "status": "traded", "flatten": False, "failed": 0, "fills": [{"coin": "BTC", "ok": True}]}


def _copy(runner: str = "stack_combo", status: dict = None, journal=(TRADE,)) -> Path:
    t = Path("state/hl_core_exec") / runner / "testnet"
    t.mkdir(parents=True, exist_ok=True)
    M._save(t / "testnet_status.json", status or {"ran": RAN, "status": "ok", "cycle": "traded"})
    (t / "journal.jsonl").write_text("".join(json.dumps(j) + "\n" for j in journal), encoding="utf-8")
    return t


def test_testnet_health_is_green_for_an_active_copy_with_a_recent_trade():
    _copy()
    ok, why = M.testnet_health(NOW, "stack_combo")
    assert ok and "1 trade(s) in 26 h, no failed orders in 24 h" in why, why


def _stamp(h: float) -> str:
    return (NOW + pd.Timedelta(hours=h)).isoformat()


CASES = {
    "flatten_flag": (lambda t: (t / "FLATTEN").write_text("x"), "under FLATTEN"),
    "halt_flag": (lambda t: (t / "HALT").write_text("x"), "under HALT"),
    "status_flattened": (lambda t: M._save(t / "testnet_status.json", {"ran": RAN, "status": "ok", "cycle": "flattened"}), "last pass flattened"),
    "journal_flatten": (lambda t: _copy(journal=(TRADE, {**TRADE, "status": "flattened", "flatten": True})), "last cycle was a flatten"),
    "journal_flatten_incomplete": (lambda t: _copy(journal=(TRADE, {**TRADE, "status": "flatten_incomplete", "flatten": True})), "flatten_incomplete"),
    "handed_over_status": (lambda t: M._save(t / "testnet_status.json", {"ran": RAN, "status": "handed_over", "to": "stack_omni"}), "handed over to stack_omni"),
    "handed_over_file": (lambda t: (t / "owned.handed_over.json").write_text("{}"), "handed over"),
    "no_trade": (lambda t: _copy(journal=({**TRADE, "fills": []},)), "no testnet trade in the last 26 h"),
    "status_cycle_error": (lambda t: M._save(t / "testnet_status.json", {"ran": RAN, "status": "ok", "cycle": "error"}), "last pass error"),
    "error_pass_trades_only": (lambda t: _copy(journal=({**TRADE, "status": "error"},)), "no testnet trade"),
    "paper_shadow_trades_only": (lambda t: _copy(journal=({**TRADE, "venue": "paper shadow only"},)), "no testnet trade"),
    "thin_book_only": (lambda t: _copy(journal=({**TRADE, "failed": 1, "fills": [{"ok": False, "error": "could not immediately match"}]},)), "no testnet trade"),
    "only_flatten_trades": (lambda t: _copy(journal=({**TRADE, "flatten": True, "status": "flattened"}, {**TRADE, "fills": [], "status": "held"})), "no testnet trade"),
    "trade_too_old": (lambda t: _copy(journal=({**TRADE, "ran": _stamp(-30)},)), "no testnet trade"),
    "trade_dated_ahead": (lambda t: _copy(journal=({**TRADE, "ran": _stamp(3)},)), "no testnet trade"),
    "journal_empty": (lambda t: (t / "journal.jsonl").write_text(""), "no testnet trade"),
    "journal_missing": (lambda t: (t / "journal.jsonl").unlink(), "journal unreadable"),
    "journal_corrupt": (lambda t: (t / "journal.jsonl").write_text("not json\n{broken"), "journal unreadable"),
    "status_missing": (lambda t: (t / "testnet_status.json").unlink(), "no testnet copy yet"),
    "status_corrupt": (lambda t: (t / "testnet_status.json").write_bytes(b"\x00\x00{half"), "testnet_status.json unreadable"),
    "last_run_corrupt": (lambda t: (t / "last_run.json").write_text('{"status": "trad'), "last_run.json unreadable"),
    "status_stale": (lambda t: M._save(t / "testnet_status.json", {"ran": _stamp(-3), "status": "ok"}), "3.0 h ago"),
    "status_dated_ahead": (lambda t: M._save(t / "testnet_status.json", {"ran": _stamp(1), "status": "ok"}), "not a time in the past"),
    "status_bad_time": (lambda t: M._save(t / "testnet_status.json", {"ran": "yesterday-ish", "status": "ok"}), "not a time in the past"),
    "status_nat": (lambda t: M._save(t / "testnet_status.json", {"ran": "NaT", "status": "ok"}), "not a time in the past"),
    "refused": (lambda t: (t / "REFUSED").write_text("x"), "refused"),
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_testnet_health_fails_closed(case):
    t = _copy()
    M._save(t / "testnet_status.json", {"ran": RAN, "status": "ok", "cycle": "traded"})     # a good .bak: a damaged file never falls back to it
    hurt, words = CASES[case]
    hurt(t)
    ok, why = M.testnet_health(NOW, "stack_combo")
    assert not ok and words in why, (case, why)


def test_the_readiness_testnet_item_goes_red_under_a_testnet_flatten_and_the_loop_holds_rather_than_disarms():
    ready_cfg()
    t = _copy()
    assert {i["key"]: i for i in M.readiness(NOW, fake_post(), save=False)["items"]}["testnet"]["ok"]
    (t / "FLATTEN").write_text("x")
    item = {i["key"]: i for i in M.readiness(NOW, fake_post(), save=False)["items"]}["testnet"]
    assert not item["ok"] and "FLATTEN" in item["detail"] and M.is_soft(item) and "FLATTEN" in item["todo"]


# ------------------------------------------------------------------------------------------------ 3 the review of 915c270e (six fixes)
def test_testnet_health_reads_a_timezone_aware_now_and_timezone_stamps_as_utc():
    _copy()
    for now in (NOW.tz_localize("UTC"), NOW.tz_localize("UTC").tz_convert("Asia/Jakarta")):
        ok, why = M.testnet_health(now, "stack_combo")
        assert ok, why                                                          # was TypeError: "is not a time in the past"
    _copy(status={"ran": RAN + "+00:00", "status": "ok", "cycle": "traded"}, journal=({**TRADE, "ran": RAN + "Z"},))
    assert M.testnet_health(NOW.tz_localize("UTC"), "stack_combo")[0] and M.testnet_health(NOW, "stack_combo")[0]


@pytest.mark.parametrize("ran", ["NaT", "", "nat"])
def test_an_undated_or_future_journal_line_never_hides_a_flatten_and_is_no_trade(ran):
    flat = {**TRADE, "status": "flattened", "flatten": True}
    _copy(journal=(TRADE, flat, {**TRADE, "ran": ran, "failed": 5}))
    ok, why = M.testnet_health(NOW, "stack_combo")
    assert not ok and "last cycle was a flatten" in why and "1 torn line(s) skipped" in why, why
    _copy(journal=(TRADE, flat, {**TRADE, "ran": _stamp(3)}))                 # dated ahead: never the latest cycle either
    ok, why = M.testnet_health(NOW, "stack_combo")
    assert not ok and "last cycle was a flatten" in why, why
    _copy(journal=({**TRADE, "ran": ran},))                                     # an undated trade alone: nothing readable
    ok, why = M.testnet_health(NOW, "stack_combo")
    assert not ok and "journal unreadable" in why, why


def test_paper_shadow_fills_and_error_passes_are_no_testnet_trade_but_the_testnets_own_fills_are():
    _copy(journal=({**TRADE, "venue": "paper shadow only"}, {**TRADE, "status": "error"}))
    ok, why = M.testnet_health(NOW, "stack_combo")
    assert not ok and "no testnet trade" in why, why
    _copy(journal=({**TRADE, "venue": "paper shadow only"}, {**TRADE, "venue": "hyperliquid-testnet"}))      # as the real journal names it
    assert M.testnet_health(NOW, "stack_combo")[0]
    _copy(status={"ran": RAN, "status": "ok", "cycle": "error"})
    ok, why = M.testnet_health(NOW, "stack_combo")
    assert not ok and "last pass error" in why, why


@pytest.mark.parametrize("gap_h, green", [(24 + 5 / 60, True), (25.9, True), (26.5, False), (30.0, False)])
def test_a_daily_runners_24h05m_trade_gap_stays_green_and_past_26h_goes_red(gap_h, green):
    _copy(journal=({**TRADE, "ran": _stamp(-gap_h)},))                         # 00:20 one day, 00:25 the next: 24 h 05 min
    ok, why = M.testnet_health(NOW, "stack_combo")
    assert ok is green, (gap_h, why)
    _copy(journal=({**TRADE, "ran": _stamp(-gap_h)}, {**TRADE, "ran": _stamp(-23.9), "failed": 1, "fills": []}))
    assert not M.testnet_health(NOW, "stack_combo")[0]                          # a failed order in 24 h still blocks


def test_isolated_answers_never_end_the_warm_up_for_the_cross_markets_after_them(paced):
    reads = []
    iso = {c: {"type": "isolated", "value": 20} for c in ("A1", "A2", "A3")}
    w = M.warm_leverage(ADDR, ["SOL", "A1", "ETH", "A2", "A3", "BTC"], lev_post(reads, answers=iso))
    assert [c for c, _ in reads] == ["A1", "A2", "A3", "BTC", "ETH", "SOL"] and w["skipped"] == 0
    assert w["lev"] == {"A1": 1.0, "A2": 1.0, "A3": 1.0, "BTC": 5.0, "ETH": 5.0, "SOL": 5.0} and w["read"] == 3 and w["failed"] == 3
    assert set(json.loads(M.LEV_CACHE.read_text())) == {"BTC", "ETH", "SOL"}     # 1x is never cached


def test_bools_and_huge_numbers_never_read_as_a_leverage_and_no_address_ignores_the_cache(paced):
    at = pd.Timestamp.now(tz="UTC").isoformat()
    M._save(M.LEV_CACHE, {"T": {"lev": True, "at": at}, "H": {"lev": 10 ** 400, "at": at}, "OK": {"lev": 7, "at": at}})
    reads = []
    w = M.warm_leverage(ADDR, ["T", "H", "OK"], lev_post(reads, answers={"T": {"type": "cross", "value": True}, "H": {"type": "cross", "value": 10 ** 400}}))
    assert sorted(c for c, _ in reads) == ["H", "T"] and w["lev"] == {"H": 1.0, "OK": 7.0, "T": 1.0} and w["cached"] == 1
    assert M.warm_leverage("", ["OK", "T"], lev_post(reads)) == {"lev": {"OK": 1.0, "T": 1.0}, "cached": 0, "read": 0, "failed": 0, "skipped": 2}
    assert len(reads) == 2


@pytest.mark.parametrize("legs", [123, "BTC", {"coin": "BTC"}, None, [1, "x", {"coin": None}, {"side": 1}]])
def test_readiness_and_arm_never_crash_on_malformed_dry_run_legs(paced, legs):
    ready_cfg()
    M._save(M.DRY, {"ran": NOW.isoformat(), "legs": legs})
    reads = []
    r = M.readiness(NOW, lev_post(reads))
    assert r["items"] and "leverage_reads" not in r and reads == []


def test_a_cold_warm_up_from_a_full_shared_budget_never_waits_and_leaves_the_trade_reserve():
    """apex.ratelimit unmocked, on this test's own bucket (conftest): LEV_WARM_MAX reads take CAPACITY less RESERVE and stop there."""
    slept, reads = [], []
    w = M.warm_leverage(ADDR, [f"W{i:02d}" for i in range(50)], lev_post(reads), sleep=slept.append)
    assert M.LEV_WARM_MAX * 20 == ratelimit.CAPACITY - ratelimit.RESERVE == 900
    assert w["read"] == len(reads) == M.LEV_WARM_MAX and w["skipped"] == 5 and slept == []
    assert ratelimit.RESERVE <= ratelimit.level() < ratelimit.RESERVE + 60      # the reserve is untouched; refill is ~17 a second


# ------------------------------------------------------------------------------------------------ 2b the approved line
MS = {"sleeves": {"trend": 0.2, "ml": 0.0, "macro": 0.1}, "carry": 1.5, "proposals": [{"sleeve": "ml"}], "approved_at": None}


def test_the_approved_line_shows_what_the_configured_runner_really_trades(monkeypatch):
    from apex.live import dynamic, stack_exec as se
    monkeypatch.setattr(dynamic, "throttle", lambda state=None, equity=None: 1.0)
    combo = M.approved_detail({"runner": "stack_combo"}, MS)
    assert combo == "stack_combo: carry at 1.50x (owner-approved), 2 sleeve(s) approved (macro, trend); 1 waiting", combo
    stack = M.approved_detail({"runner": "stack"}, MS)
    assert stack == "stack: carry at 1.50x (owner-approved); the runner adds no sleeve, so 2 approved are not traded; 1 waiting", stack
    core = M.approved_detail({"runner": "stack_core"}, MS)
    assert core.startswith(f"stack_core: carry at {M.MAINNET_CORE_CARRY_MULT:.2f}x and bayes_band at {se.CORE_BAND_WEIGHT:.2f}, the runner's own")
    assert "approved: carry 1.50x, 2 sleeve(s)" in core
    monkeypatch.setattr(dynamic, "throttle", lambda state=None, equity=None: 0.5)
    assert "carry at 1.50x, throttled to 0.75x by the drawdown" in M.approved_detail({"runner": "stack_combo"}, MS)
    assert f"throttled to {M.MAINNET_CORE_CARRY_MULT * 0.5:.2f}x" in M.approved_detail({"runner": "stack_core"}, MS)
    monkeypatch.setattr(dynamic, "throttle", lambda state=None, equity=None: (_ for _ in ()).throw(ValueError("x")))
    assert "throttled" not in M.approved_detail({"runner": "stack"}, MS)       # an unread throttle is not shown, never a crash


@pytest.mark.parametrize("runner, head", [("stack_combo", "stack_combo: carry at 1.50x"), ("stack", "stack: carry at 1.50x"),
                                          ("stack_core", "stack_core: carry at")])
def test_the_readiness_approved_item_names_the_configured_runner_and_keeps_its_green_rule(monkeypatch, runner, head):
    from apex.live import dynamic
    ready_cfg()
    monkeypatch.setattr(dynamic, "mainnet_shares", lambda *a, **k: MS)
    monkeypatch.setattr(dynamic, "throttle", lambda state=None, equity=None: 1.0)
    item = {i["key"]: i for i in M.readiness(NOW, fake_post(), cfg={**M.config(), "runner": runner}, save=False)["items"]}["approved"]
    assert item["ok"] and item["detail"].startswith(head) and item["label"] == "Owner-approved shares"
    none = {"sleeves": {"trend": 0.0}, "carry": 0.0, "proposals": [], "approved_at": None}
    monkeypatch.setattr(dynamic, "mainnet_shares", lambda *a, **k: none)
    item = {i["key"]: i for i in M.readiness(NOW, fake_post(), cfg={**M.config(), "runner": runner}, save=False)["items"]}["approved"]
    assert not item["ok"] and not M.is_soft(item)                               # nothing approved: red, exactly as before

"""Lane F, market-data plumbing (review of 2026-11-18): transient read failures, one shared request budget, the estate bars' hour,
paper funding from settled rates, and a missing funding rate read as unknown rather than 0."""
import io
import json
import subprocess
import sys
import time
import urllib.error
from pathlib import Path

import pandas as pd
import pytest
import requests

from apex import ratelimit as rl
from apex.data import funding as fu
from apex.live import stack_exec as se
from tests.test_stack_exec import _no_venue_meta  # noqa: F401  (margin modes, USDC rates and the lock kept off the network and the PC)

ROOT = Path(__file__).resolve().parents[1]


class _Resp:
    def __init__(self, raw: bytes):
        self.raw = raw

    def read(self):
        return self.raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _http(code):
    return urllib.error.HTTPError("https://api.hyperliquid.xyz/info", code, "x", {}, io.BytesIO(b""))


# ------------------------------------------------------------------------------------------------ F-2: transient failures
@pytest.fixture
def no_sleep(monkeypatch):
    waits = []
    monkeypatch.setattr(fu.time, "sleep", lambda s: waits.append(s))
    return waits


@pytest.mark.parametrize("fault", [_http(502), _http(503), urllib.error.URLError("reset"), ConnectionResetError("reset"), TimeoutError("slow")])
def test_a_5xx_or_a_dropped_connection_is_read_again(monkeypatch, no_sleep, fault, tmp_path):
    calls = []

    def urlopen(req, timeout=None):
        calls.append(req.full_url)
        if len(calls) == 1:
            raise fault
        return _Resp(b'{"BTC": "100"}')
    monkeypatch.setattr(fu.urllib.request, "urlopen", urlopen)
    from apex.live import crypto_book as cb
    assert cb.HyperliquidFeed(coins=["BTC"], cache_dir=str(tmp_path)).mids() == {"BTC": 100.0}
    assert len(calls) == 2 and no_sleep == [fu.TRANSIENT_WAITS_S[0]]


def test_a_502_that_lasts_gives_up_after_about_a_minute_and_a_client_error_at_once(monkeypatch, no_sleep):
    calls = []
    monkeypatch.setattr(fu.urllib.request, "urlopen", lambda req, timeout=None: calls.append(1) or (_ for _ in ()).throw(_http(502)))
    with pytest.raises(urllib.error.HTTPError):
        fu._get("https://api.hyperliquid.xyz/info", b'{"type": "allMids"}')
    assert len(calls) == len(fu.TRANSIENT_WAITS_S) + 1 and no_sleep == list(fu.TRANSIENT_WAITS_S)
    calls.clear(), no_sleep.clear()
    monkeypatch.setattr(fu.urllib.request, "urlopen", lambda req, timeout=None: calls.append(1) or (_ for _ in ()).throw(_http(404)))
    with pytest.raises(urllib.error.HTTPError):
        fu._get("https://api.hyperliquid.xyz/info", b'{"type": "allMids"}')
    assert len(calls) == 1 and no_sleep == []


def test_a_429_still_backs_off_as_before(monkeypatch, no_sleep):
    calls = []
    monkeypatch.setattr(fu.urllib.request, "urlopen", lambda req, timeout=None: calls.append(1) or (_ for _ in ()).throw(_http(429)))
    with pytest.raises(urllib.error.HTTPError):
        fu._get("https://api.hyperliquid.xyz/info", b'{"type": "allMids"}')
    assert len(calls) == 6 and no_sleep == [5, 10, 20, 40, 80]


def test_the_older_fund_cycle_is_one_isolated_step_and_the_memo_survives_its_failure():
    src = (ROOT / "scripts" / "fund_tick.py").read_text(encoding="utf-8")
    lines = src.splitlines()
    i = next(k for k, l in enumerate(lines) if "build_fund().cycle()" in l)
    head = next(lines[k] for k in range(i, 0, -1) if lines[k].strip().startswith("def "))
    assert head.strip() == "def fund():" and 'isolated("fund", fund)' in src
    assert src.index('isolated("fund", fund)') < src.index('isolated("hl_books", hl_books)') < src.index('isolated("stack", stack)')
    assert 'fund_rec.get("rec")' in src and "write_health(False" in src[src.index("def fund():"):src.index('isolated("fund", fund)')]


def _bars(start, n, freq):
    t = pd.date_range(start, periods=n, freq=freq)
    return [{"t": int(x.timestamp() * 1000), "o": 100.0, "h": 100.1, "l": 99.9, "c": 100.0, "v": 1.0} for x in t]


def test_a_failed_paxg_read_does_not_stop_the_estate_run(tmp_path):
    from apex.fund import estate_shadow as es
    now = pd.Timestamp("2026-11-20")
    p = tmp_path / "b.parquet"
    es.refresh(now - pd.Timedelta(hours=2), p, lambda body: _bars(now - pd.Timedelta(days=3), 3 * 288, "5min"))
    hourly = _bars("2026-10-01", 50 * 24, "1h")
    asked = []

    def post(body):
        asked.append(body)
        req = body.get("req") or {}
        if req.get("coin") == es.COIN and req.get("interval") == "5m":
            raise urllib.error.HTTPError("https://api.hyperliquid.xyz/info", 502, "Bad Gateway", {}, None)
        if req.get("interval") == "1h":
            return [r for r in hourly if r["t"] >= req["startTime"]]
        return []
    out = es.run(tmp_path / "s", now, post=post, bars_path=p, hours_root=tmp_path / "h")
    assert out["paxg_refresh_error"].startswith("HTTPError") and out["bars"] > 0          # the stored bars stand in
    assert any((b.get("req") or {}).get("interval") == "1h" for b in asked)               # and the lab coins were still read
    assert "superatr_breadth" in out["rules"]


# ------------------------------------------------------------------------------------------------ F-6: the shared budget
def test_the_published_weights():
    assert rl.info_weight({"type": "allMids"}) == 2 and rl.info_weight({"type": "l2Book"}) == 2 and rl.info_weight({"type": "clearinghouseState"}) == 2
    assert rl.info_weight({"type": "orderStatus"}) == 2 and rl.info_weight({"type": "userRole"}) == 60
    assert rl.info_weight({"type": "metaAndAssetCtxs"}) == 20 and rl.info_weight({"type": "fundingHistory"}) == 20 and rl.info_weight({}) == 20
    assert rl.items_weight({"type": "fundingHistory"}, 500) == 25 and rl.items_weight({"type": "candleSnapshot"}, 5000) == 84
    assert rl.items_weight({"type": "allMids"}, 500) == 0 and rl.exchange_weight(1) == 1 and rl.exchange_weight(80) == 3


def test_research_keeps_the_reserve_and_waits_while_trade_never_does():
    waits = []
    assert rl.acquire(rl.CAPACITY - rl.RESERVE - 10, "research", sleep=waits.append)          # leaves RESERVE + 10
    t0 = time.monotonic()
    assert rl.acquire(rl.RESERVE + 200, "trade", sleep=waits.append)                          # takes it into debt, at once
    assert waits == [] and time.monotonic() - t0 < 1.0 and rl.level() < 0
    assert rl.acquire(20, "research", block=False) is False                                   # yields: the caller tries later
    assert rl.acquire(20, "research", sleep=waits.append, max_wait=0.5) is False and waits      # waited, then goes ahead
    assert all(w <= rl.SLEEP_CAP_S for w in waits)


def test_the_budget_refills_at_its_minute_rate(monkeypatch):
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(rl.time, "time", lambda: clock["t"])
    rl.acquire(rl.CAPACITY, "trade")
    assert rl.level() == pytest.approx(0.0)
    clock["t"] += 30
    assert rl.level() == pytest.approx(rl.PER_MIN / 2)
    clock["t"] += 3600
    assert rl.level() == pytest.approx(rl.CAPACITY)


def test_processes_share_one_budget():
    code = (f"import sys; sys.path.insert(0, {str(ROOT)!r}); from apex import ratelimit as rl; rl.DIR = __import__('pathlib').Path({str(rl.DIR)!r}); "
            "rl.acquire(500, 'trade')")
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60)
    assert json.loads(rl._paths("mainnet")[0].read_text(encoding="utf-8"))["tokens"] == pytest.approx(rl.CAPACITY - 500)
    assert rl.CAPACITY - 500 <= rl.level() < rl.CAPACITY


def test_trade_fails_open_and_research_fails_slow_on_a_broken_budget_file(monkeypatch, tmp_path):
    bad = tmp_path / "not_a_dir"
    bad.write_text("x")
    monkeypatch.setattr(rl, "DIR", bad / "sub")                                             # mkdir fails: the file cannot be kept
    waits = []
    assert rl.acquire(20, "trade", sleep=waits.append) and waits == []
    assert rl.acquire(20, "research", sleep=waits.append) and waits == [pytest.approx(20 * 60 / rl.PER_MIN)]
    assert rl.level() is None


def test_a_lock_held_elsewhere_never_blocks_a_trade_read(monkeypatch, tmp_path):
    ready = tmp_path / "ready"
    lock = rl._paths("mainnet")[1]
    lock.parent.mkdir(parents=True, exist_ok=True)
    holder = subprocess.Popen([sys.executable, "-c",
                               "import fcntl, sys, time, pathlib; f = open(sys.argv[1], 'a+b'); fcntl.flock(f.fileno(), fcntl.LOCK_EX); "
                               "pathlib.Path(sys.argv[2]).write_text('1'); time.sleep(20)", str(lock), str(ready)]) if sys.platform != "win32" else None
    if holder is None:
        pytest.skip("POSIX lock holder")
    try:
        for _ in range(200):
            if ready.exists():
                break
            time.sleep(0.05)
        monkeypatch.setitem(rl.LOCK_WAIT_S, "research", 0.2)
        t0 = time.monotonic()
        assert rl.acquire(2, "trade")
        assert time.monotonic() - t0 < rl.LOCK_WAIT_S["trade"] + 0.5
        waits = []
        assert rl.acquire(20, "research", sleep=waits.append) and waits == [pytest.approx(20 * 60 / rl.PER_MIN)]
    finally:
        holder.kill()
        holder.wait()


def test_the_budget_switch_turns_it_off(monkeypatch):
    monkeypatch.setenv("APEX_RATELIMIT", "off")
    rl.acquire(5000, "trade")
    monkeypatch.delenv("APEX_RATELIMIT")
    assert rl.level() == pytest.approx(rl.CAPACITY)


def test_funding_get_takes_its_weight_before_each_read_and_the_rows_after(monkeypatch, no_sleep):
    seen = []
    monkeypatch.setattr(rl, "acquire", lambda w, p="research", b="mainnet", **k: seen.append(("acquire", w, p, b)) or True)
    monkeypatch.setattr(rl, "charge", lambda w, p="research", b="mainnet": seen.append(("charge", w, p, b)))
    n = {"k": 0}

    def urlopen(req, timeout=None):
        n["k"] += 1
        if n["k"] == 1:
            raise _http(502)
        return _Resp(json.dumps([{"time": i, "fundingRate": "0"} for i in range(45)]).encode())
    monkeypatch.setattr(fu.urllib.request, "urlopen", urlopen)
    fu._get("https://api.hyperliquid.xyz/info", json.dumps({"type": "fundingHistory", "coin": "BTC", "startTime": 0}).encode())
    assert seen == [("acquire", 20, "research", "mainnet"), ("acquire", 20, "research", "mainnet"), ("charge", 3, "research", "mainnet")]
    seen.clear()
    monkeypatch.setattr(fu.urllib.request, "urlopen", lambda req, timeout=None: _Resp(b"x"))
    fu._get("https://data.binance.vision/x.zip")                                              # not Hyperliquid: not metered
    fu._get("https://api.hyperliquid-testnet.xyz/info", b'{"type": "allMids"}', priority="trade")
    assert seen == [("acquire", 2, "trade", "testnet")]


def test_the_ledger_hl_shadow_and_xyz_refresh_read_through_the_metered_post(monkeypatch):
    from apex import hl_data, hl_xyz
    from apex.fund import hl_shadow, ledger, xyz_shadow
    assert hl_shadow.post is hl_data.post and xyz_shadow.post is hl_data.post and hl_xyz.post is hl_data.post
    seen = []
    monkeypatch.setattr(rl, "acquire", lambda w, p="research", *a, **k: seen.append(("acquire", w, p)) or True)
    monkeypatch.setattr(rl, "charge", lambda w, *a, **k: seen.append(("charge", w)))
    monkeypatch.setattr(hl_data.time, "sleep", lambda s: None)

    class R:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return [{"t": i} for i in range(120)]
    monkeypatch.setattr(hl_data.keepalive, "post", lambda url, **k: R())
    ledger.post({"type": "candleSnapshot", "req": {}})
    assert seen == [("acquire", 20, "research"), ("charge", 2)]


def test_the_wallet_snapshot_reads_are_metered(monkeypatch):
    from apex import wallet_book as wb
    seen = []
    monkeypatch.setattr(rl, "acquire", lambda w, p="research", *a, **k: seen.append((w, p)) or True)
    monkeypatch.setattr(wb.time, "sleep", lambda s: None)

    class R:
        status_code, ok = 200, True

        def json(self):
            return {}
    monkeypatch.setattr(wb.keepalive, "post", lambda url, **k: R())
    wb._state("0xabc")
    assert seen == [(2, "research")]


# ------------------------------------------------------------------------------------------------ F-9: the estate bars' hour
def test_the_estate_bars_are_refreshed_before_the_stack_passes_read_them():
    src = (ROOT / "scripts" / "fund_tick.py").read_text(encoding="utf-8")
    assert src.count('isolated("estate", estate)') == 1
    assert src.index('isolated("unlocks", unlocks)') < src.index('isolated("estate", estate)') < src.index('isolated("stack", stack)')
    assert src.index('isolated("estate", estate)') < src.index('isolated("stack_lab", stack_lab)')


# ------------------------------------------------------------------------------------------------ F-10: paper funding
NOW0 = pd.Timestamp("2026-11-16 00:06")
MIDS = {"INIT": 1.0, "xyz:GOLD": 4000.0}
H = 3_600_000


def _history(rates, missing=()):
    calls = []

    def hist(coin, start_ms, end_ms):
        calls.append((coin, start_ms, end_ms))
        if coin in missing:
            return None if missing[coin] is None else (_ for _ in ()).throw(missing[coin])
        first = (start_ms // H + 1) * H
        return [(t + 41, rates[coin](t)) for t in range(first, end_ms + 1, H) if start_ms < t + 41 <= end_ms]
    hist.calls = calls
    return hist


def _venue(path, now, history, rates=None):
    return se.FundedPaperVenue(path, lambda: dict(MIDS), (lambda: dict(rates or {})), now, equity=10_000.0, history_fn=history)


def _settle(path, now, history, qty=None, px=None):
    """One scheduled pass: the look before the limit check (no read), then the charge after the cycle."""
    v = _venue(path, now, history)
    if qty is not None:
        v.s["qty"], v.s["px"] = dict(qty), dict(px or MIDS)
    v.account()
    eq0 = v.s["equity"]
    note = v.charge_settled(now)
    return v, eq0 - v.s["equity"], note


def test_a_48_hour_gap_is_charged_at_the_rates_settled_in_it(tmp_path):
    rates = {"INIT": lambda t: -0.002, "xyz:GOLD": lambda t: 0.0000125}
    _settle(tmp_path, NOW0, _history(rates), {"INIT": -10_000.0, "xyz:GOLD": 1.0})            # starts the clock
    v, paid, note = _settle(tmp_path, NOW0 + pd.Timedelta(hours=48), _history(rates))
    assert paid == pytest.approx(10_000 * 0.002 * 48 + 4000 * 0.0000125 * 48)                 # $962.40, not the $24 of rate-now x 24 h
    assert v.s["funding_owed"] == {} and note is None
    v, paid, _ = _settle(tmp_path, NOW0 + pd.Timedelta(hours=49), _history(rates))
    assert paid == pytest.approx(10_000 * 0.002 + 4000 * 0.0000125)                          # the next hour once, no hour twice


def test_the_look_before_the_limit_check_reads_no_funding(tmp_path):
    def hangs(coin, s, e):
        raise AssertionError("a funding read inside account()")
    v = _venue(tmp_path, NOW0, hangs)
    v.s["qty"], v.s["px"] = {"INIT": -10_000.0}, dict(MIDS)
    v.account()
    v = _venue(tmp_path, NOW0 + pd.Timedelta(hours=30), hangs)
    eq0 = v.s["equity"]
    v.account()
    assert v.s["equity"] == eq0 and v.s["funding_book"]["INIT"]


def test_a_limit_pass_never_settles_and_a_scheduled_one_does_after_its_cycle(tmp_path, monkeypatch):
    from tests.test_stack_exec import BASE, MIDS as SMIDS, world
    order = []
    real_watch = se.hx.watch
    monkeypatch.setattr(se.hx, "watch", lambda *a, **k: order.append("watch") or real_watch(*a, **k))
    real_cycle = se.hx.cycle
    monkeypatch.setattr(se.hx, "cycle", lambda *a, **k: order.append("cycle") or real_cycle(*a, **k))
    targets = tmp_path / "targets.json"
    targets.write_text(json.dumps(BASE), encoding="utf-8")

    def hist(coin, s, e):
        order.append("read")
        return []

    def go(now, **k):
        v = se.FundedPaperVenue(tmp_path, lambda: dict(SMIDS), lambda: {}, now, history_fn=hist)
        return se.run(tmp_path, now, built=(v, se.hx.PaperSpot(tmp_path)), targets_path=targets, loader=lambda n: world(), **k)
    go(pd.Timestamp("2026-11-08 09:00"))
    order.clear()
    go(pd.Timestamp("2026-11-08 10:06"), limits_only=True)
    assert "read" not in order and order[0] == "watch"
    order.clear()
    assert go(pd.Timestamp("2026-11-08 11:06"))["status"] == "watched"                        # nothing to trade: still charged, after the watch
    assert order[0] == "watch" and "read" in order and "cycle" not in order
    order.clear()
    go(pd.Timestamp("2026-11-08 12:06"), force=True)                                          # a pass that trades: charged after its cycle
    assert order[0] == "watch" and "read" in order and order.index("cycle") < order.index("read")


def test_reads_stop_at_the_first_failure_or_past_the_pass_budget_and_the_rest_stay_owed(tmp_path):
    coins = {f"C{i}": 1.0 for i in range(6)}
    px = {c: 10.0 for c in coins}
    calls = []

    def fails(coin, s, e):
        calls.append(coin)
        raise requests.Timeout("simulated hang")
    _settle(tmp_path, NOW0, fails, coins, px)
    v, paid, note = _settle(tmp_path, NOW0 + pd.Timedelta(hours=2), fails)
    assert calls == ["C0"] and paid == 0 and set(v.s["funding_owed"]) == set(coins) and "Timeout" in note
    t = {"now": 0.0}

    def slow(coin, s, e):
        calls.append(coin)
        t["now"] += 8.0
        return [(e - 1, 0.001)]
    calls.clear()
    v = _venue(tmp_path, NOW0 + pd.Timedelta(hours=3), slow)
    v.account()
    note = v.charge_settled(NOW0 + pd.Timedelta(hours=3), budget_s=20.0, clock=lambda: t["now"])
    assert calls == ["C0", "C1", "C2"] and set(v.s["funding_owed"]) == {"C3", "C4", "C5"} and "time budget" in note


def test_a_failed_read_is_remembered_for_the_hour_by_every_book(monkeypatch):
    monkeypatch.setattr(se, "_SETTLED", {})
    sent = []

    def down(url, json=None, timeout=None):
        sent.append((json["coin"], timeout))
        raise requests.Timeout("hang")
    t0 = int(NOW0.timestamp() * 1000)
    with pytest.raises(requests.Timeout):
        se.settled_funding("BTC", t0, t0 + 2 * H, down)
    with pytest.raises(se.SettledUnavailable):
        se.settled_funding("ETH", t0, t0 + 2 * H, down)                                       # the venue: no read for any coin this hour
    assert sent == [("BTC", se.SETTLE_TIMEOUT_S)] and se.SETTLE_TIMEOUT_S <= 5.0
    monkeypatch.setattr(se, "_SETTLED", {})

    def bad(url, json=None, timeout=None):
        sent.append((json["coin"], timeout))
        r = requests.Response()
        r.status_code = 422
        raise requests.HTTPError("unknown coin", response=r)
    sent.clear()
    with pytest.raises(requests.HTTPError):
        se.settled_funding("OLD", t0, t0 + 2 * H, bad)
    with pytest.raises(se.SettledUnavailable):
        se.settled_funding("OLD", t0, t0 + 2 * H, bad)
    assert [c for c, _ in sent] == ["OLD"] and (se._SETTLED.get(se._DOWN) is None)            # one coin's fault, not the venue's


def test_a_coin_closed_while_owed_is_still_charged_at_the_size_held_at_each_settlement(tmp_path):
    rates = {"INIT": lambda t: -0.002, "xyz:GOLD": lambda t: 0.001}
    _settle(tmp_path, NOW0, _history(rates), {"INIT": -10_000.0, "xyz:GOLD": 1.0})
    v, paid, _ = _settle(tmp_path, NOW0 + pd.Timedelta(hours=2), _history(rates, {"xyz:GOLD": None}))        # GOLD owed for 2 h
    assert paid == pytest.approx(10_000 * 0.002 * 2) and set(v.s["funding_owed"]) == {"xyz:GOLD"}
    v = _venue(tmp_path, NOW0 + pd.Timedelta(hours=3), _history(rates, {"xyz:GOLD": None}))
    v.account()
    v.s["qty"]["xyz:GOLD"] = 3.0                                                              # tripled in this pass's cycle
    v.charge_settled(NOW0 + pd.Timedelta(hours=3))
    v = _venue(tmp_path, NOW0 + pd.Timedelta(hours=4), _history(rates, {"xyz:GOLD": None}))
    v.account()
    v.s["qty"].pop("xyz:GOLD")                                                                # and closed in the next, still owed
    v.charge_settled(NOW0 + pd.Timedelta(hours=4))
    v, paid, note = _settle(tmp_path, NOW0 + pd.Timedelta(hours=6), _history(rates))
    gold = 4000 * 0.001 * (1.0 * 3 + 3.0 * 1)                                                 # 1 held at 01-03:00, 3 at 04:00, none after
    assert paid == pytest.approx(10_000 * 0.002 * 2 + gold) and v.s["funding_owed"] == {} and note is None
    assert "xyz:GOLD" not in v.s["funding_book"] and "xyz:GOLD" not in v.s["funded_through"]


def test_a_coin_with_no_mark_stays_owed_without_a_read(tmp_path):
    calls = []
    hist = _history({"NEW": lambda t: 0.001})
    spy = lambda c, s, e: calls.append(c) or hist(c, s, e)
    v = se.FundedPaperVenue(tmp_path, lambda: {}, lambda: {}, NOW0, history_fn=spy)
    v.s["qty"], v.s["px"] = {"NEW": 1.0}, {}
    v.account()
    v = se.FundedPaperVenue(tmp_path, lambda: {}, lambda: {}, NOW0 + pd.Timedelta(hours=2), history_fn=spy)
    v.account()
    assert v.charge_settled() and calls == [] and set(v.s["funding_owed"]) == {"NEW"}


def test_a_book_from_before_the_size_record_is_charged_from_its_last_charge(tmp_path):
    (tmp_path / "paper_venue.json").write_text(json.dumps({"equity": 10_000.0, "qty": {"INIT": -10_000.0}, "px": {"INIT": 1.0},
                                                           "funded_at": NOW0.isoformat()}), encoding="utf-8")
    v, paid, _ = _settle(tmp_path, NOW0 + pd.Timedelta(hours=5), _history({"INIT": lambda t: -0.002}))
    assert paid == pytest.approx(10_000 * 0.002 * 5) and v.s["funding_approx"] == ["INIT"]    # sizes before the record: as held now, noted


def test_a_given_rate_function_still_charges_rate_by_hours_but_leaves_a_missing_coin_owed(tmp_path):
    v = se.FundedPaperVenue(tmp_path, lambda: dict(MIDS), lambda: {}, NOW0, equity=10_000.0)
    assert v.history_fn is None
    v.s["qty"], v.s["px"] = {"INIT": -10_000.0, "xyz:GOLD": 1.0}, dict(MIDS)
    v.account()
    v = se.FundedPaperVenue(tmp_path, lambda: dict(MIDS), lambda: {"INIT": -0.001}, NOW0 + pd.Timedelta(hours=2), equity=10_000.0)
    eq0 = v.s["equity"]
    v.account()
    assert eq0 - v.s["equity"] == pytest.approx(10_000 * 0.001 * 2) and v.s["funding_owed"] == {"xyz:GOLD": NOW0.isoformat()}
    v = se.FundedPaperVenue(tmp_path, lambda: dict(MIDS), lambda: {"INIT": -0.001, "xyz:GOLD": 0.001}, NOW0 + pd.Timedelta(hours=3), equity=10_000.0)
    eq0 = v.s["equity"]
    v.account()
    assert eq0 - v.s["equity"] == pytest.approx(10_000 * 0.001 + 4000 * 0.001 * 3)            # GOLD's three hours, from where it was owed


def test_the_live_rates_read_means_settled_funding(tmp_path):
    assert se.FundedPaperVenue(tmp_path, lambda: {}, se.hourly_rates, NOW0).history_fn is se.settled_funding
    assert se.build(tmp_path, NOW0)[0].history_fn is se.settled_funding


class _Post:
    def __init__(self, rows):
        self.rows, self.bodies = rows, []

    def __call__(self, url, json=None, timeout=None):
        self.bodies.append(json)
        rows = [r for r in self.rows if json["startTime"] <= r["time"] <= json["endTime"]][:se.FUNDING_PAGE]
        return type("R", (), {"raise_for_status": lambda s: None, "json": lambda s: rows})()


def test_settled_funding_pages_reads_each_coin_once_an_hour_and_yields_when_the_budget_is_short(monkeypatch):
    monkeypatch.setattr(se, "_SETTLED", {})
    t0 = int(NOW0.timestamp() * 1000)
    rows = [{"coin": "BTC", "time": t0 + k * H + 41, "fundingRate": "0.0001"} for k in range(700)]
    post = _Post(rows)
    end = t0 + 700 * H
    got = se.settled_funding("BTC", t0, end, post)
    assert len(got) == 700 and len(post.bodies) == 2                                          # 500 a page
    assert len(se.settled_funding("BTC", t0 + 10 * H, end, post)) == 690 and len(post.bodies) == 2     # the same hour: no new read
    monkeypatch.setattr(se, "_SETTLED", {})
    monkeypatch.setattr(rl, "acquire", lambda *a, **k: False)
    assert se.settled_funding("BTC", t0, end, post) is None and len(post.bodies) == 2


# ------------------------------------------------------------------------------------------------ low: a missing rate is unknown, not 0
def _ctx_post(main, xyz):
    def post(url, json=None, timeout=None):
        u, c = xyz if json.get("dex") == "xyz" else main
        return type("R", (), {"raise_for_status": lambda s: None, "json": lambda s: [{"universe": [{"name": n} for n in u]}, c]})()
    return post


def test_a_market_with_no_funding_value_is_left_out_not_read_as_zero():
    from apex.live import fast_watch as fw
    post = _ctx_post((["BTC", "ETH", "OLD"], [{"funding": "0.0001"}, {"funding": None}, {}]),
                     (["xyz:GOLD", "xyz:NEW"], [{"funding": "0"}, {"funding": ""}]))
    assert se.hourly_rates(post) == {"BTC": 0.0001, "xyz:GOLD": 0.0}
    assert fw.builder_rates(post) == {"xyz:GOLD": 0.0}


def test_an_unknown_rate_holds_a_leg_and_records_no_print(tmp_path):
    fade = {"xyz:AAA": -0.5, "xyz:BBB": 0.5}
    (tmp_path / "fade_legs.json").write_text(json.dumps({"sunday": "2026-11-08", "targets": fade}), encoding="utf-8")
    kept, out = se.emergency_exits(tmp_path, fade, {"xyz:AAA": -0.02})                       # BBB unknown: kept, neither closed nor opened
    assert out == ["xyz:AAA"] and kept == {"xyz:BBB": 0.5}
    stopped, new = se.funding_stop_update(tmp_path, NOW0, {"BTC": 1.0, "ETH": -1.0}, {"BTC": 0.0001})
    prints = json.loads((tmp_path / se.FUNDING_STOP).read_text(encoding="utf-8"))["prints"]
    assert "ETH" not in prints and "BTC" in prints and new == []


# ------------------------------------------------------------------------------------------------ review of ab68cd2
def test_a_single_read_mode_fails_at_once_and_waits_little_for_the_budget(monkeypatch, no_sleep):
    calls, waits = [], []
    monkeypatch.setattr(rl, "acquire", lambda w, p="research", b="mainnet", **k: waits.append(k.get("max_wait")) or True)
    for fault in (_http(502), _http(429), urllib.error.URLError("refused")):
        calls.clear()
        monkeypatch.setattr(fu.urllib.request, "urlopen", lambda req, timeout=None, f=fault: calls.append(1) or (_ for _ in ()).throw(f))
        with pytest.raises(urllib.error.URLError):
            fu._get("https://api.hyperliquid.xyz/info", b'{"type": "candleSnapshot"}', retry=False)
        assert len(calls) == 1
    assert no_sleep == [] and set(waits) == {fu.SHORT_WAIT_S}


def test_an_estate_run_with_no_answer_reads_once_and_keeps_the_stored_bars(tmp_path, monkeypatch, no_sleep):
    from apex.fund import estate_shadow as es
    now = pd.Timestamp("2026-11-20")
    p = tmp_path / "b.parquet"
    es.refresh(now - pd.Timedelta(hours=2), p, lambda body: _bars(now - pd.Timedelta(days=3), 3 * 288, "5min"))
    calls = []
    monkeypatch.setattr(fu.urllib.request, "urlopen", lambda req, timeout=None: calls.append(timeout) or (_ for _ in ()).throw(urllib.error.URLError("refused")))
    out = es.run(tmp_path / "s", now, bars_path=p, hours_root=tmp_path / "h")                 # the real post: funding._get, one read
    assert calls == [es.POST_TIMEOUT_S] and no_sleep == [] and out["bars"] > 0
    assert out["reads_stopped"].startswith("no answer") and all("not read" in m for m in out["rules"]["superatr_breadth"]["missing"])


def test_an_estate_run_stops_reading_at_its_time_budget(tmp_path):
    from apex.fund import estate_shadow as es
    now = pd.Timestamp("2026-11-20")
    t = {"s": 0.0}
    hourly = _bars("2026-10-01", 50 * 24, "1h")

    def post(body):
        t["s"] += 30.0
        req = body.get("req") or {}
        if req.get("interval") == "1h":
            return [r for r in hourly if r["t"] >= req["startTime"]]
        return _bars(now - pd.Timedelta(days=3), 3 * 288, "5min") if req else []
    out = es.run(tmp_path / "s", now, post=post, bars_path=tmp_path / "b.parquet", hours_root=tmp_path / "h", budget_s=120, clock=lambda: t["s"])
    assert out["reads_stopped"] == "time budget" and t["s"] == pytest.approx(150.0)          # PAXG and four coins, then no more reads
    src = (ROOT / "scripts" / "fund_tick.py").read_text(encoding="utf-8")
    assert "estate_shadow.run(budget_s=ESTATE_BUDGET_S)" in src and "ESTATE_BUDGET_S = 120" in src


def test_a_torn_paxg_file_is_set_aside_and_its_rules_skip_the_run(tmp_path):
    from apex.fund import estate_shadow as es
    now = pd.Timestamp("2026-11-20")
    p = tmp_path / "b.parquet"
    p.write_bytes(b"PAR1 torn")

    def post(body):
        raise urllib.error.HTTPError("https://api.hyperliquid.xyz/info", 502, "Bad Gateway", {}, None)
    out = es.run(tmp_path / "s", now, post=post, bars_path=p, hours_root=tmp_path / "h")
    assert not p.exists() and (list(tmp_path.glob("b.parquet.torn-*")) or list(tmp_path.glob("b.parquet.bad-*"))) and "PAXG rules skipped" in out["paxg_skipped"]
    assert all("skipped" in out["rules"][n] for n in es.RULES)


def test_only_lock_contention_is_waited_out_and_a_broken_lock_is_remembered(monkeypatch):
    import errno
    fcntl = pytest.importorskip("fcntl")                      # the POSIX lock path; Windows (msvcrt) is covered by the same rule in ratelimit
    tries = []
    real = fcntl.flock

    def nolock(fd, op):
        if op & fcntl.LOCK_EX:
            tries.append(op)
            raise OSError(errno.ENOLCK, "No locks available")
        return real(fd, op)
    monkeypatch.setattr(fcntl, "flock", nolock)
    monkeypatch.setitem(rl.LOCK_WAIT_S, "research", 30.0)
    waits = []
    t0 = time.monotonic()
    assert rl.acquire(20, "research", sleep=waits.append) and time.monotonic() - t0 < 1.0 and len(tries) == 1     # no 30 s of retries
    assert rl.acquire(20, "trade") and rl.level() is None and len(tries) == 1                 # remembered: the file is not tried again
    monkeypatch.setattr(rl.time, "monotonic", lambda: t0 + rl.BROKEN_HOLD_S + 1)
    monkeypatch.setattr(fcntl, "flock", real)
    assert rl.level() == pytest.approx(rl.CAPACITY)                                           # tried again after BROKEN_HOLD_S


def test_a_hand_edited_or_skewed_budget_file_stays_in_range():
    data = rl._paths("mainnet")[0]
    data.parent.mkdir(parents=True, exist_ok=True)
    data.write_text(json.dumps({"tokens": -1e9, "at": time.time()}))
    assert rl.DEBT_FLOOR <= rl.level() < rl.DEBT_FLOOR + 50
    data.write_text(json.dumps({"tokens": 1e9, "at": time.time() + 86_400}))
    assert rl.level() == rl.CAPACITY
    data.write_text(json.dumps({"tokens": 100.0, "at": time.time() + 86_400}))
    assert rl.level() == pytest.approx(100.0, abs=1.0)
    assert json.loads(data.read_text())["at"] <= time.time()

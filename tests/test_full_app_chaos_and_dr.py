"""Offline fault drills across the execution, control, and recovery boundaries."""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from decimal import Decimal
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError

import pandas as pd
import pytest
import requests

from apex import dr_drill_verifier as dr
from apex import ratelimit, risk_guardrails, singleton
from apex.app import controls, data, remote, server
from apex.carry_exec import engine, executor, sim, ws_book_cache
from apex.desk import ccxt_universe
from apex.desk.execution import Order
from apex.desk.risk import RiskDecision
from apex.fund import hl_sameday_writer, ledger, ledger_verify
from apex.live import inflight, mainnet, oms_switches, reconcile, restart_on_boot
from apex.live.order_gate import OrderGate

ROOT = Path(__file__).resolve().parents[1]
NOW = pd.Timestamp("2026-12-01T12:00:00Z")
NOW_MS = NOW.value // 1_000_000
HOST = "chaos-fixture"
ADDRESS = "0x" + "ab12" * 10
OWNER_TOKEN = "offline-chaos-owner-token-" * 2
HALT = {"value": True}
FLATTEN = {"value": True, "confirm": "FLATTEN MAINNET"}


class VenueTransport:
    """In-memory exchange boundary. The production venue still owns every gate and journal write."""

    urls = {"api": {"public": mainnet.MAINNET_API, "private": mainnet.MAINNET_API}}
    options = {}
    markets = {"BTC/USDC:USDC": {"base": "BTC", "quote": "USDC", "swap": True}}

    def __init__(self):
        self.equity, self.mid, self.position = 1000.0, 100.0, 0.0
        self.rate_limited = self.lose_reply = False
        self.calls, self.fills, self.lookups, self.throttled = [], [], [], []

    def load_markets(self):
        return self.markets

    def amount_to_precision(self, symbol, amount):
        return amount

    def price_to_precision(self, symbol, price):
        return price

    def create_order(self, symbol, kind, side, qty, price, params):
        cid = params["clientOrderId"].lower()
        assert cid in {row["c"] for row in inflight.pending(mainnet.SENT)}
        assert symbol in self.markets and kind == "market"
        self.calls.append((cid, side, qty, params["reduceOnly"]))
        filled = qty * 0.4 if self.lose_reply else qty
        if params["reduceOnly"]:
            assert side == "sell" and 0 < filled <= self.position
        self.position += filled if side == "buy" else -filled
        oid = len(self.calls)
        self.fills.append({"coin": "BTC", "oid": oid, "tid": oid, "time": NOW_MS + 1,
                           "side": "B" if side == "buy" else "A", "sz": str(filled), "cloid": cid})
        if self.lose_reply:
            raise requests.Timeout("reply lost after partial fill")
        return {"filled": filled, "average": price}

    def post(self, url, json, timeout):
        assert url == mainnet.MAINNET_API + "/info"
        kind = json["type"]
        status = 200
        if kind == "clearinghouseState" and not json.get("dex"):
            if self.rate_limited:
                self.throttled.append(kind)
                status, body = 429, {"error": "too many requests"}
            else:
                positions = [{"position": {"coin": "BTC", "szi": str(self.position)}}] if self.position else []
                body = {"marginSummary": {"accountValue": str(self.equity), "totalMarginUsed": "0"},
                        "assetPositions": positions}
        elif kind == "userFillsByTime":
            body = [f for f in self.fills if f["time"] >= json["startTime"]]
        elif kind == "orderStatus":
            self.lookups.append(json["oid"])
            assert json["oid"] == self.fills[0]["cloid"]
            body = {"status": "order", "order": {"status": "canceled",
                    "order": {"oid": 1, "origSz": "1", "sz": "0.6"}}}
        else:
            body = {
                # The builder-dex account: empty, but a whole answer. R-247 (#660) raises on a partial one (no marginSummary or
                # assetPositions) instead of reading it as flat, so `{}` here would hold every pass before the drill under test.
                "clearinghouseState": {"marginSummary": {"accountValue": "0", "totalMarginUsed": "0"}, "assetPositions": []},
                "userAbstraction": "default",
                "spotClearinghouseState": {"balances": []},
                "extraAgents": [],
                "activeAssetData": {"leverage": {"type": "cross", "value": 1}},
                "allMids": {"BTC": str(self.mid)},
                "frontendOpenOrders": [],
                "meta": {"universe": [{"name": "BTC", "szDecimals": 3}]},
            }[kind]
        return _response(url, status, body)


def _response(url, status, payload):
    response = requests.Response()
    response.url = url
    response.status_code = status
    response._content = json.dumps(payload).encode("utf-8")
    return response


@pytest.fixture(autouse=True)
def loopback_only(monkeypatch):
    """Keep the Python drills offline, including when a request unexpectedly escapes a fixture."""
    resolve = socket.getaddrinfo
    connect = socket.socket.connect

    def local_resolve(host, *args, **kwargs):
        assert host in ("127.0.0.1", "::1"), f"unexpected DNS lookup for {host!r}"
        return resolve(host, *args, **kwargs)

    def local_connect(sock, address):
        assert address[0] in ("127.0.0.1", "::1"), f"unexpected TCP connection to {address!r}"
        return connect(sock, address)

    monkeypatch.setattr(socket, "getaddrinfo", local_resolve)
    monkeypatch.setattr(socket.socket, "connect", local_connect)


@pytest.fixture
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APEX_HOST_ID", HOST)
    monkeypatch.delenv("APEX_RATELIMIT", raising=False)
    monkeypatch.delenv("APEX_MANIPULATION_ALERT_PATH", raising=False)
    monkeypatch.setattr(singleton, "ROOT", tmp_path)
    monkeypatch.setattr(ratelimit, "DIR", tmp_path / "budget")
    monkeypatch.setattr(mainnet, "_SENT_INDEX", {})
    for name, path in {"ROOT": tmp_path, "STATE": tmp_path / "state", "APP": tmp_path / "state/app"}.items():
        monkeypatch.setattr(data, name, path)
    monkeypatch.setattr(controls, "AUDIT", data.APP / "audit.jsonl")
    monkeypatch.setattr(remote, "VIEWERS", data.APP / "viewers.json")
    monkeypatch.setattr(remote, "REMOTE", data.APP / "remote.json")
    monkeypatch.setattr(remote, "_cache", {})
    return tmp_path


def _simulated_arm(**config):
    """Write a boot record inside the isolated test directory."""
    mainnet._save(mainnet.CONFIG, config)
    mainnet._save(mainnet.ARMED, {"at": NOW.isoformat(), "host": HOST, "cap_usd": 1000})


def _venue(transport):
    return mainnet.MainnetVenue(transport, ADDRESS, 1000, transport.post, modes={})


def _gate(folder, **kwargs):
    return OrderGate(folder, NOW, max_coin=0.2, day_start=1000, max_day=0.03, **kwargs)


def _assert_exit_controls():
    assert controls.execute("mainnet.halt", HALT)["ok"]
    assert controls.execute("mainnet.flatten", FLATTEN)["ok"]
    assert mainnet.HALT.is_file() and mainnet.FLATTEN.is_file()


def test_429_storm_spends_budget_and_holds_openings_without_blocking_reductions(isolated_state, monkeypatch):
    _simulated_arm(info_retry=True)
    pauses = []
    clock = SimpleNamespace(time=NOW.timestamp, monotonic=time.monotonic, sleep=pauses.append)
    monkeypatch.setattr(mainnet, "time", clock)
    monkeypatch.setattr(ratelimit, "time", clock)
    transport = VenueTransport()
    transport.rate_limited, transport.position = True, 1.0
    venue = _venue(transport)
    decision = RiskDecision(True, {"BTC": 0.2}, cycle_id="429-storm")

    def gate():
        return _gate(isolated_state / "gate", max_orders_minute=3)

    for attempt in range(3):
        entry = Order("BTC", 1, 0.25, False, 100, f"entry-{attempt}")
        passed, blocked, _ = gate().check([entry], decision, 1000, {"BTC": 1.0})
        assert passed == [entry] and not blocked
        fill = venue.submit(entry)
        assert not fill.ok and "429" in fill.error
    assert len(transport.throttled) == 3 * (1 + len(mainnet.INFO_RETRY_S))
    assert pauses == list(mainnet.INFO_RETRY_S) * 3
    assert transport.calls == [] and inflight.pending(mainnet.SENT) == []

    query = {"type": "l2Book", "coin": "BTC"}
    weight = ratelimit.info_weight(query)
    research_retries = 3
    assert ratelimit.acquire(ratelimit.CAPACITY - ratelimit.RESERVE - research_retries * weight, block=False)
    requests_seen = []

    def reject_research(url, body):
        requests_seen.append(body)
        raise HTTPError(url, 429, "too many requests", None, None)

    monkeypatch.setattr(ledger_verify, "_http", reject_research)
    research_waits = []
    with pytest.raises(HTTPError, match="429"):
        ledger_verify.info(query, pause=0, tries=research_retries, sleep=research_waits.append)
    assert requests_seen == [query] * research_retries
    assert research_waits == [0, 30, 0, 60, 0]
    assert ratelimit.level() == ratelimit.RESERVE
    assert not ratelimit.acquire(weight, block=False)
    assert ratelimit.acquire(ratelimit.exchange_weight(), priority="trade", block=False)
    assert ratelimit.level() < ratelimit.RESERVE

    entry = Order("BTC", 1, 0.25, False, 100, "entry-over-budget")
    reduce = Order("BTC", -1, 1.0, True, 100, "429-flatten")
    passed, blocked, summary = gate().check([reduce, entry], decision, 1000, {"BTC": 1.0})
    assert passed == [reduce] and "minute count" in blocked["BTC"]
    assert summary["sent_minute_before"] == 3 and summary["submissions_reserved"] == 1
    _assert_exit_controls()
    assert "halted" in venue.submit(entry).error
    assert venue.submit(reduce).ok and transport.position == 0
    assert [call[1:] for call in transport.calls] == [("sell", 1.0, True)]


@pytest.mark.parametrize("fault", ["before_entry", "after_leg_one", "pre_fill_book"])
def test_frozen_carry_feed_uses_only_fresh_books_and_unwinds_on_the_healthy_venue(tmp_path, monkeypatch, fault):
    clock = sim.SimClock()
    market = sim.SimMarket({"ZRO": sim.CoinSim(mid=Decimal("4"))}, seed=0)
    bn = sim.SimBinance(market, clock, seed=1)
    hl = sim.SimHyperliquid(market, clock, seed=2)
    cache = ws_book_cache.BookCache()
    cfg = engine.Config(first_leg=engine.BN)
    rc = executor.RunConfig(coins=("ZRO",), parallel_refresh=False)

    def fail_rest(*args):
        raise sim.H.TransportError("feed and REST snapshot unavailable")

    def after_send(intent, result):
        if fault == "after_leg_one" and intent.role == engine.LEAD and result.filled > 0:
            clock.advance(cfg.max_book_age_ms + 1)
            monkeypatch.setattr(hl, "book", fail_rest)

    pair = executor.PairExecutor(tmp_path, cfg, rc, bn, hl, executor.fixed_targets({"ZRO": Decimal("400")}),
                                 clock.wall_ms, clock.mono_ms, clock.sleep, books=cache, hooks={"after_send": after_send})
    pair.start()
    for venue, symbol, book in [(engine.BN, "ZROUSDT", bn.book("ZRO", "ZROUSDT")), (engine.HL, "ZRO", hl.book("ZRO"))]:
        cache.set_up(venue, True)
        cache.put(venue, symbol, ws_book_cache.DEPTH, book, seq=1, exch_ms=clock.wall_ms())
    if fault == "before_entry":
        clock.advance(cfg.max_book_age_ms + 1)
        monkeypatch.setattr(hl, "book", fail_rest)

    report = pair.run_pass()
    assert report["invariants"] == [] and cache.stats()["miss_stale"] > 0
    if fault == "before_entry":
        assert report["orders"] == [] and not bn.sends and not hl.sends
    elif fault == "after_leg_one":
        assert report["refresh"][0][engine.HL] == "error" and report["refresh"][0][engine.BN] == "rest"
        assert [(o["venue"], o["side"]) for o in report["orders"]] == [(engine.BN, engine.BUY), (engine.BN, engine.SELL)]
        assert report["decisions"][1]["reason"].startswith("reduce imbalance")
        assert not hl.sends
        assert pair.pairs["ZRO"].perp == 0
        assert pair.pairs["ZRO"].spot * market.coins["ZRO"].mid < Decimal("1")
    else:
        assert report["orders"][0]["venue"] == engine.BN
        assert report["refresh"][0][engine.BN] == "rest"  # Pre-fill WS quote is still young but falls below min_ts_ms.
        assert report["refresh"][0][engine.HL] == "ws"
        assert engine.is_hedged(pair.pairs["ZRO"], pair.mk.coins["ZRO"], pair.mk.fx, pair.cfg)
    assert bn.duplicates() == {} and hl.duplicates() == {}


def test_partial_fill_timeout_reconciles_on_restart_without_resend(isolated_state, monkeypatch):
    _simulated_arm()
    monkeypatch.setattr(mainnet, "time", SimpleNamespace(time=NOW.timestamp, monotonic=time.monotonic))
    transport = VenueTransport()
    transport.lose_reply = True
    entry = Order("BTC", 1, 1, False, 100, "partial-entry")
    cid = mainnet.order_cloid(entry.cloid, host=HOST)
    assert not _venue(transport).submit(entry).ok
    assert [row["c"] for row in inflight.pending(mainnet.SENT)] == [cid]

    restarted = _venue(transport)
    assert restarted.submit(entry).error == mainnet.DUPLICATE_SKIP
    next_entry = Order("BTC", 1, 0.6, False, 100, "next-entry")
    assert "reconcile before retry" in restarted.submit(next_entry).error
    assert [call[0] for call in transport.calls] == [cid]

    resolved_at = NOW_MS + (int(reconcile.GRACE_S) + 1) * 1000
    report = reconcile.mainnet_readiness(ADDRESS, transport.post, {"BTC": 0.4}, now_ms=resolved_at)
    assert transport.lookups == [cid], report
    assert report["resolved"][cid]["outcome"] == inflight.FILL
    assert report["ledger"]["pos"] == report["inputs"]["expected"] == {"BTC": 0.4}
    replay = reconcile.mainnet_readiness(ADDRESS, transport.post, {"BTC": 0.4}, now_ms=resolved_at + 1)
    assert replay["ledger"]["pos"] == {"BTC": 0.4} and transport.lookups == [cid]
    assert mainnet.lookup_first("BTC", mainnet.order_cloid(next_entry.cloid), False) == ""
    assert restarted.submit(entry).error == mainnet.DUPLICATE_SKIP
    assert [call[0] for call in transport.calls] == [cid]


@pytest.mark.parametrize("kind,value", [
    ("equity", float("nan")), ("equity", float("inf")), ("equity", float("-inf")), ("equity", -1.0),
    ("price", float("nan")), ("price", float("inf")), ("price", float("-inf")), ("price", 0.0),
], ids=["nan-equity", "positive-inf-equity", "negative-inf-equity", "negative-equity",
        "nan-price", "positive-inf-price", "negative-inf-price", "zero-price"])
def test_corrupt_telemetry_refuses_new_risk_but_accepts_exit_controls(isolated_state, monkeypatch, kind, value):
    _simulated_arm()
    transport = VenueTransport()
    transport.position = 1.0
    venue = _venue(transport)
    if kind == "equity":
        transport.equity = value
    else:
        monkeypatch.setattr(oms_switches, "FRESH_MID", True)
        venue.clock = lambda: 1.0
        transport.mid = value
        venue.mids()

    risk = {"peak": 1000.0, "day_start": 1000.0}
    corrupt_deposit = {"time": NOW_MS, "delta": {"type": "deposit", "usdc": "NaN"}}
    adjusted, delta, watermark = risk_guardrails.adjust_risk_for_transfers(
        risk, [corrupt_deposit], last_transfer_ms=NOW_MS - 1, day_start_ms=NOW_MS - 1,
    )
    assert adjusted["day_start"] == risk["day_start"] and (delta, watermark) == (0, NOW_MS - 1)

    entry = Order("BTC", 1, 0.25, False, transport.mid, "corrupt-entry")
    exit_order = Order("BTC", -1, 1.0, True, 100, "corrupt-flatten")
    decision = RiskDecision(True, {"BTC": 0.2}, cycle_id="corrupt-input")
    passed, blocked, _ = _gate(isolated_state / "gate").check(
        [exit_order, entry], decision, transport.equity, {"BTC": transport.position},
    )
    assert passed == [exit_order]
    assert ("equity:" if kind == "equity" else "format:") in blocked["BTC"]
    rejected = venue.submit(entry)
    assert not rejected.ok
    if kind == "equity":
        assert "accountValue" in rejected.error or "equity" in rejected.error
    else:
        assert rejected.error.startswith(mainnet.STALE_SKIP)
    assert transport.calls == []
    _assert_exit_controls()
    assert venue.submit(exit_order).ok and transport.position == 0
    assert [call[1:] for call in transport.calls] == [("sell", 1.0, True)]


@pytest.mark.parametrize("offset", [-501, -500, 0, 500, 501])
def test_venue_preflight_refuses_market_clock_skew_over_500_ms(tmp_path, offset):
    exchange = ccxt_universe.FakeCcxtExchange(
        "hyperliquid", clock_fn=lambda: NOW_MS,
        api_key_permissions={"withdraw": False, "api_wallet": True, "full_custody": False},
    )
    exchange.set_book_age_offset_ms(offset)
    adapter = ccxt_universe.UniversalCcxtAdapter(exchange, ccxt_universe.UniversalSentJournal(tmp_path / "sent.jsonl"))
    result = ccxt_universe.evaluate_live_readiness(adapter, max_clock_skew_ms=500)
    assert result.checks["l2_freshness_and_clock"]["abs_skew_ms"] == abs(offset)
    assert result.ready_for_live is (abs(offset) <= 500)
    if not result.ready_for_live:
        assert len(result.blockers) == 1 and f"abs_skew_ms={abs(offset)} limit_ms=500" in result.blockers[0]


@pytest.mark.parametrize(("skew_s", "age_hours", "expected_ok", "detail"), [
    (0, 0, True, "PC clock:"),
    (11, 0, False, "ahead of"),
    (-11, 0, False, "behind"),
    (0, 48, False, "clock measurement is stale"),
])
def test_mainnet_readiness_checks_host_clock_measurement(isolated_state, skew_s, age_hours, expected_ok, detail):
    now = NOW.tz_localize(None)
    mainnet._save(mainnet.CLOCK_HEALTH, {
        "clock": {"at": (now - pd.Timedelta(hours=age_hours)).isoformat(), "skew_s": skew_s},
    })
    transport = VenueTransport()
    report = mainnet.readiness(now=now, post=transport.post, cfg={**mainnet.DEFAULTS, "address": ""}, save=False)
    item = next(i for i in report["items"] if i["key"] == "clock")
    assert item["ok"] is expected_ok and detail in item["detail"]


def test_same_day_writer_excludes_an_unclosed_bar_with_501_ms_of_future_skew():
    midnight = NOW.normalize()
    prices = pd.DataFrame({"BTC": [99, 100]}, index=[midnight - pd.Timedelta(days=2), midnight - pd.Timedelta(days=1)])
    skewed = hl_sameday_writer.filter_causal_daily(prices, midnight - pd.Timedelta(milliseconds=501))
    boundary = hl_sameday_writer.filter_causal_daily(prices, midnight)
    assert skewed["BTC"].tolist() == [99]
    assert boundary["BTC"].tolist() == [99, 100]


def test_v3_preflight_refuses_fresh_v25_armed_status(tmp_path):
    node = shutil.which("node")
    if node is None or not (ROOT / "mev_bot/node_modules/ethers").is_dir():
        pytest.skip("Node and the locked mev_bot npm dependencies are required")

    status = tmp_path / "keeper_status.json"
    status.write_text(json.dumps({"mode": "LIVE_ARMED_ATOMIC", "asOfUtc": NOW.isoformat()}), encoding="utf-8")
    # Pass the module as a file URL so this also works on Windows.
    script = """
const { v25ArmedConflict, v3ArmPreflight } = await import(process.argv[1]);
const statusFile = process.argv[2];
const now = () => Number(process.argv[3]);
const options = {
    env: process.env,
    urls: ["https://rpc.invalid"],
    wsUrl: "wss://rpc.invalid",
    v25StatusFile: statusFile,
    now,
};
console.log(JSON.stringify({
    conflict: v25ArmedConflict({statusFile, now}),
    verdict: v3ArmPreflight(options),
    inactive: v3ArmPreflight({...options, now: () => now() + 10 * 60_000}),
}));
"""
    env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR") if key in os.environ}
    env.update(APEX_MEV_V3_LIVE_ARMED="1", APEX_MEV_LIVE_ARMED="1",
               APEX_EXECUTOR_ADDRESS=ADDRESS, APEX_TREASURY_ADDRESS="0x" + "ab34" * 10)
    module_url = (ROOT / "mev_bot/v3/v3_fast_keeper.mjs").as_uri()
    result = subprocess.run(
        [node, "--input-type=module", "-e", script, module_url, str(status), str(NOW_MS)],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=15, check=True,
    )
    checks = json.loads(result.stdout)
    assert "v2.5 armed keeper appears active" in checks["conflict"]
    assert checks["verdict"]["armed"] and not checks["verdict"]["ok"]
    assert checks["verdict"]["problems"] == [checks["conflict"]]
    assert checks["inactive"]["armed"] and checks["inactive"]["ok"]


def test_one_ledger_byte_flip_breaks_genesis_pin_and_successor_link(tmp_path, capsys):
    def fetch(body):
        assert body["type"] == "spotMetaAndAssetCtxs"
        return [
            {"tokens": [{"index": 0, "name": "USDC"}, {"index": 150, "name": "HYPE"}],
             "universe": [{"name": "@107", "tokens": [150, 0]}]},
            [{"coin": "@107", "dayNtlVlm": "5"}],
        ]

    def unavailable(*args):
        raise OSError("timestamp authorities unavailable in offline drill")

    assert ledger.run(tmp_path, now=NOW, fetch=fetch, send=unavailable)["status"] == "registered"
    spec = ledger.REGISTRY["books"]["hl_core"]
    change = ledger.registry_change(
        tmp_path, {"chaos_fixture_book": spec}, "offline drill", now=NOW + pd.Timedelta(seconds=1), send=unavailable,
    )
    assert change["status"] == "registered", change
    good = ledger_verify.replay(tmp_path)
    assert len(good["hashes"]) == 2 and good["problems"] == []
    assert ledger_verify.main([str(tmp_path)]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "PASS"
    path = tmp_path / "ledger.jsonl"
    raw = path.read_bytes()
    amount = raw.index(b'"equity":') + len(b'"equity":')
    assert raw[amount:amount + 1].isdigit()
    replacement = b"8" if raw[amount:amount + 1] == b"9" else b"9"
    path.write_bytes(raw[:amount] + replacement + raw[amount + 1:])
    bad = ledger_verify.replay(tmp_path)
    assert "line 1: does not follow the line before it" in bad["problems"]
    assert any("genesis" in problem.lower() for problem in bad["problems"])
    assert bad["hashes"][0] != good["hashes"][0] and bad["hashes"][1] == good["hashes"][1]
    assert ledger_verify.main([str(tmp_path)]) == 1
    output = capsys.readouterr().out.splitlines()
    assert "PROBLEM line 1: does not follow the line before it" in output and output[-1] == "FAIL"


@contextmanager
def _app(**settings):
    app = server.App(("127.0.0.1", 0), OWNER_TOKEN, **settings)
    worker = threading.Thread(target=app.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    worker.start()
    try:
        yield app
    finally:
        app.shutdown()
        app.server_close()
        worker.join(timeout=5)
        assert not worker.is_alive()


def _request(app, path, token, *, body=None, timeout=5):
    conn = HTTPConnection("127.0.0.1", app.port, timeout=timeout)
    headers = {"X-APEX-Token": token}
    try:
        if body is None:
            conn.request("GET", path, headers=headers)
        else:
            headers["Content-Type"] = "application/json"
            conn.request("POST", path, body=json.dumps(body), headers=headers)
        response = conn.getresponse()
        return response.status, json.loads(response.read())
    finally:
        conn.close()


@pytest.mark.parametrize("edition", ["prime", "terminal"])
def test_read_only_seats_cannot_escalate_or_see_owner_payloads(isolated_state, monkeypatch, edition):
    seat = remote.add_viewer("Chaos fixture", edition=edition)
    token = next(v["token"] for v in remote.viewers() if v["id"] == seat["id"])
    assert server._link_role(token, OWNER_TOKEN) == ("viewer" if edition == "prime" else "licensed")
    private = {"executor_address": ADDRESS, "detail": "owner-only-chaos-fixture"}
    cockpit = {
        "notices": [f"public address example {ADDRESS}"],
        "live_launch_hub": private,
        "grand_main_stack": {"nested": {"live_launch_hub": private}},
    }
    monkeypatch.setattr(server.A2, "cockpit", lambda *args, **kwargs: cockpit)
    get_routes = (*server.OWNER_ONLY, "/api/phone")
    post_routes = {
        "/api/control": {"action": "mainnet.halt", "params": HALT},
        "/api/shutdown": {},
        "/api/viewer/add": {"name": "Unauthorized new seat", "edition": "terminal"},
        "/api/pods/control": {"stack_id": "fixture", "halted": True},
    }
    with _app() as app:
        app.routes["/api/overview"] = lambda query: cockpit
        assert _request(app, "/api/cockpit", OWNER_TOKEN) == (200, cockpit)
        for path in get_routes:
            assert _request(app, path, token)[0] == 403, path
        for path, body in post_routes.items():
            assert _request(app, path, token, body=body)[0] == 403, path

        if edition == "prime":
            status, payload = _request(app, "/api/cockpit", token)
            assert status == 200
            assert payload["notices"] == ["public address example 0xab12…ab12"]
        else:
            assert _request(app, "/api/cockpit", token)[0] == 403
            status, payload = _request(app, "/api/overview", token)
            assert status == 200 and payload["edition"] == "terminal"
        wire = json.dumps(payload)
        assert ADDRESS not in wire and "live_launch_hub" not in wire and private["detail"] not in wire
    assert [v["id"] for v in remote.viewers()] == [seat["id"]]
    assert not mainnet.HALT.exists() and not (data.APP / "APP_OFF").exists()


def test_owner_halt_and_flatten_finish_while_all_normal_http_slots_are_busy(isolated_state):
    release = threading.Event()
    entered = threading.Barrier(3, timeout=5)

    def slow_read(query):
        entered.wait()
        return {"released": release.wait(timeout=15)}

    with _app(max_concurrent=2, owner_reserved=1, kill_overflow=2) as app:
        app.routes["/api/overview"] = slow_read
        with ThreadPoolExecutor(max_workers=2) as clients:
            held = [clients.submit(_request, app, "/api/overview", OWNER_TOKEN, timeout=20) for _ in range(2)]
            try:
                entered.wait()
                for action, params, flag in (("halt", HALT, mainnet.HALT), ("flatten", FLATTEN, mainnet.FLATTEN)):
                    status, result = _request(app, "/api/control", OWNER_TOKEN, timeout=3,
                                              body={"action": f"mainnet.{action}", "params": params})
                    assert status == 200 and result["ok"] and flag.is_file()
                    assert not any(future.done() for future in held)
            finally:
                release.set()
            assert [future.result(timeout=5) for future in held] == [(200, {"released": True})] * 2


def test_hot_restart_preserves_state_under_halt_and_dr1_to_dr9_verify(isolated_state, monkeypatch):
    _simulated_arm(restart_on_boot=True)
    mainnet.LAUNCHER.touch()
    env = {"APEX_HOST_ID": HOST, restart_on_boot.RESTART_ENV: "keepalive"}
    risk = {"peak": 1000, "day_start": 1000, "day": str(NOW.date())}
    mainnet._save(mainnet.RISK, risk)
    notices = []
    monkeypatch.setattr(mainnet, "_alert", lambda notice: notices.append(notice) or True)

    assert restart_on_boot.restart_due(env, running=lambda: None)[0]
    lock = singleton.hold("mainnet", root=isolated_state)
    try:
        assert restart_on_boot.restart_due(env, running=lambda: restart_on_boot.loop_running(isolated_state)) == (
            False, "its loop holds state/locks/mainnet.lock",
        )
        assert restart_on_boot.on_restart(env, now=NOW) and mainnet.HALT.is_file()
        assert restart_on_boot.on_restart(env, now=NOW) and len(notices) == 1
        assert json.loads(mainnet.RISK.read_text(encoding="utf-8")) == risk
        venue = _venue(VenueTransport())
        assert "halted" in venue.submit(Order("BTC", 1, 1, False, 100, "restart-entry")).error
        assert not venue.ex.calls
    finally:
        lock.release()

    snapshot_path = isolated_state / "dr" / "snapshot.json"
    # R-043: the snapshot now runs the behaviour drills, which import the real mainnet loop and carry runner (pandas, eth_account,
    # cryptography): the child needs PATH (git, for the commit), the user profile (site-packages) and a temp folder; still no secrets.
    keep = ("SystemRoot", "WINDIR", "PATH", "APPDATA", "LOCALAPPDATA", "USERPROFILE", "HOME", "TEMP", "TMP", "TMPDIR")
    env = {key: os.environ[key] for key in keep if key in os.environ}
    result = subprocess.run(
        [sys.executable, "-m", "apex.dr_drill_verifier", "--offline-sample",
         "--now-ms", str(NOW_MS), "--out", str(snapshot_path)],
        cwd=isolated_state, env={**env, "PYTHONPATH": str(ROOT)},
        capture_output=True, text=True, timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    snapshot = json.loads(snapshot_path.read_bytes())
    assert dr.verify_dr_drill_snapshot(snapshot)
    assert snapshot["all_drills_passed"] and snapshot["passed_count"] == 9
    assert snapshot["failed_drills"] == []

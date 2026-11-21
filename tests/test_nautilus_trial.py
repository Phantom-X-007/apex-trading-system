"""The Nautilus trial with no network: Stage B on synthetic bars in both engines, Stage A's tap and comparison on made-up feeds and its node
built offline, Stage C's gate and config (it stays OFF here: no switch, no keys)."""
import asyncio
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("nautilus_trader")

from apex.nautilus_trial import TESTNET_WS, testnet, stage_a as sa, stage_b as sb, stage_c as sc

HOUR = pd.Timedelta(hours=1)


# ------------------------------------------------------------------------------------------------ Stage B
def world(seed=5):
    coins = ["xyz:AAA", "xyz:BBB", "xyz:CCC"]
    idx = pd.date_range("2026-01-01", "2026-03-31", freq="D")
    rng = np.random.default_rng(seed)
    h4 = pd.date_range(idx[0], idx[-1] + 20 * HOUR, freq="4h")
    C = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.01, (len(h4), 3)), axis=0)), index=h4, columns=coins).round(4)
    P = C.reindex(idx + 20 * HOUR)
    P.index = idx
    H = pd.DataFrame(0.0, index=pd.date_range(idx[0], idx[-1] + 23 * HOUR, freq="h"), columns=coins)
    H.iloc[::7] = 1e-5
    return {"P": P, "Q": pd.DataFrame(5e7, index=idx, columns=coins), "H4": C, "H": H,
            "growth": pd.Series({"xyz:AAA": True, "xyz:BBB": True, "xyz:CCC": False})}


def test_stage_b_both_engines_take_the_same_legs_at_the_same_prices():
    res = sb.compare(world(), "2026-02-15", "2026-03-25")
    assert res["weekends"] >= 4 and res["all_same_legs"] and res["apex_legs_add_up"]
    assert res["max_rel_diff"]["entry_px"] < 1e-6 and res["max_rel_diff"]["exit_px"] < 1e-6
    assert res["max_rel_diff"]["weight"] < 1e-6                                # quantity rounding at 6 decimals
    t = res["totals"]
    assert abs(t["unexplained"]) < 1e-6                                       # the gross results agree: the engines differ only in costs
    assert t["apex_slip"] > 0 and t["apex_funding"] != 0                      # what APEX charges and Nautilus's backtest does not
    assert t["nautilus_fee"] == pytest.approx(t["apex_fee"], rel=0.02)         # the same rate, on each fill's notional instead of the entry's
    assert t["apex_ret"] == pytest.approx(t["apex_gross"] - t["apex_fee"] - t["apex_slip"] - t["apex_funding"], abs=1e-12)
    assert t["nautilus_ret"] == pytest.approx(t["nautilus_gross"] - t["nautilus_fee"], abs=1e-12)
    assert res["open_at_end"] == []


def test_stage_b_trades_nothing_on_a_quiet_weekend_and_nothing_outside_the_period():
    d = world()
    d["Q"].loc[:] = 1e5                                                       # every market too thin
    res = sb.compare(d, "2026-02-15", "2026-03-25")
    assert res["weekends"] == 0 and res["totals"]["nautilus_ret"] == 0.0


# ------------------------------------------------------------------------------------------------ Stage A
def msgs(t0):
    return [{"channel": "subscriptionResponse", "data": {}},
            {"channel": "bbo", "data": {"coin": "BTC", "time": t0, "bbo": [{"px": "100", "sz": "1"}, {"px": "101", "sz": "2"}]}},
            {"channel": "trades", "data": [{"coin": "BTC", "side": "B", "px": "100.5", "sz": "0.1", "time": t0, "tid": 7, "users": ["a", "b"]},
                                           {"coin": "BTC", "side": "A", "px": "100.4", "sz": "0.2", "time": t0, "tid": 8, "users": ["c", "d"]}]},
            {"channel": "l2Book", "data": {"coin": "ETH", "time": t0, "levels": [[{"px": "1", "sz": "1", "n": 1}], [{"px": "2", "sz": "1", "n": 1}]]}}]


def test_the_tap_logs_each_message_before_the_recorder_thins_it(tmp_path):
    log = sa.EventLog(tmp_path / "x.csv.gz")
    assert [sa.tap(m, 1_000_050.0, log) for m in msgs(1_000_000)] == [0, 1, 2, 1]
    log.flush()
    df = sa.read_log(tmp_path / "x.csv.gz")
    assert list(df["kind"]) == ["quote", "trade", "trade", "book"] and list(df["trade_id"].iloc[1:3]) == ["7", "8"]
    assert ((df["ts_recv_ms"] - df["ts_event_ms"]) == 50).all()


class FakeWS:
    def __init__(self, feed, clock):
        self.feed, self.clock, self.sent = list(feed), clock, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def send(self, s):
        self.sent.append(json.loads(s))

    async def recv(self):
        self.clock[0] += 1.0
        if not self.feed:
            raise ConnectionError("feed ended")
        return json.dumps(self.feed.pop(0))


def test_the_apex_feed_uses_the_recorders_subscriptions_on_the_testnet_and_counts_reconnects(tmp_path):
    now = [1_700_000_000.0]
    seen = []

    def connect(url, **kw):
        seen.append(url)
        ws = FakeWS(msgs(int(now[0] * 1000)), now)
        seen.append(ws)
        return ws

    async def nosleep(_):
        now[0] += 1.0

    meta = asyncio.run(sa.apex_feed(["BTC", "ETH"], 0.25, tmp_path, connect=connect, clock=lambda: now[0], sleep=nosleep))
    assert seen[0] == TESTNET_WS and meta["reconnects"] >= 1
    assert {s["subscription"]["type"] for s in seen[1].sent} == {"trades", "bbo", "l2Book", "activeAssetCtx"}
    df = sa.read_log(tmp_path / "apex.csv.gz")
    assert set(df["kind"]) == {"quote", "trade", "book"}
    assert (tmp_path / "tape" / "trades").exists()                           # the recorder's own tape, in its own format


def feed(kind_rows, start, lag):
    rows = []
    for kind, coin, t, tid in kind_rows:
        rows.append({"kind": kind, "coin": coin, "ts_event_ms": t, "ts_recv_ms": t + lag, "trade_id": tid, "px": 1.0, "sz": 1.0})
    return pd.DataFrame(rows, columns=sa.FIELDS)


def test_compare_counts_coverage_gaps_and_latency():
    t0 = 1_700_000_000_000
    meta = {"start_ms": t0, "end_ms": t0 + 120_000, "reconnects": 0}
    base = [("quote", c, t0 + 31_000 + i * 1000, "") for c in ("BTC", "ETH", "SOL") for i in range(89)]
    base += [("book", c, t0 + 31_000 + i * 1000, "") for c in ("BTC", "ETH", "SOL") for i in range(89)]
    trades = [("trade", "BTC", t0 + 40_000 + i * 500, str(i)) for i in range(100)]
    a = feed(base + trades, t0, 20.0)
    gap = [r for r in base if not (r[0] == "book" and r[1] == "ETH" and t0 + 60_000 <= r[2] < t0 + 70_000)]   # a 10-second hole
    n = feed(gap + trades[:-1], t0, 25.0)
    res = sa.compare(a, n, meta, {**meta, "reconnects": 0})
    assert res["trades"]["only_apex"] == 1 and res["trades"]["only_nautilus"] == 0 and res["trades"]["matched_by"] == "id"
    assert res["gaps"]["book/ETH"]["nautilus"]["n"] == 1 and res["gaps"]["book/ETH"]["apex"]["n"] == 0
    assert res["latency"]["book"]["apex"]["p50_ms"] == 20.0 and res["latency"]["book"]["nautilus"]["p50_ms"] == 25.0
    assert not res["checks"]["no_extra_gaps"] and res["checks"]["latency"] and not res["checks"]["trade_coverage"] and not res["passes"]


def test_the_stage_a_node_builds_offline_on_the_testnet_with_no_exec_client(tmp_path):
    node, actor = sa.nautilus_node(["BTC"], tmp_path)
    try:
        assert [str(c) for c in node.kernel.data_engine.registered_clients] == ["HYPERLIQUID"]
        assert node.kernel.exec_engine.registered_clients == []
        client = list(node.kernel.data_engine._clients.values())[0]
        assert client._ws_client.url == TESTNET_WS
    finally:
        node.dispose()


# ------------------------------------------------------------------------------------------------ Stage C
def test_stage_c_is_off_without_the_switch_or_the_keys_and_never_reads_run_ps1(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "state" / "testnet").mkdir(parents=True)
    (tmp_path / "state" / "testnet" / "run.ps1").write_text('$env:HL_TESTNET_ADDRESS = "0xabc"\n$env:HL_TESTNET_KEY = "0xdef"\n')
    keys = {sc.ENV_ADDR: "0x" + "22" * 20, sc.ENV_KEY: "0x" + "11" * 32}
    assert "switch" in sc.gate(keys)                                          # no switch file
    sc.SWITCH.write_text("on")
    assert "not both set" in sc.gate({})                                      # run.ps1 holds keys, and is not read
    assert sc.gate({sc.ENV_ADDR: "0xabc", sc.ENV_KEY: " "}) is not None
    assert sc.gate(keys) is None
    calls = []
    assert sc.run(env={}, child=lambda *a, **k: calls.append(a))["ran"] is False and calls == []
    late = pd.Timestamp("2026-11-20 10:10", tz="UTC").timestamp()           # inside the testnet loop's minutes
    out = sc.run(env=keys, child=lambda *a, **k: calls.append(a), post=lambda *a, **k: calls.append(a), now=late)
    assert out["ran"] is False and "between :25 and :45" in out["why"] and calls == []
    assert sc.in_window(pd.Timestamp("2026-11-20 10:30", tz="UTC").timestamp())


def test_stage_c_config_is_testnet_capped_and_quiet_about_the_key(tmp_path):
    cfg = sc.node_config("0x" + "22" * 20, "0x" + "11" * 32, tmp_path, "orders")
    ex = cfg.exec_clients["HYPERLIQUID"]
    assert ex.environment == testnet() and cfg.data_clients["HYPERLIQUID"].environment == testnet()
    assert ex.account_address == "0x" + "22" * 20 and ex.include_builder_attribution is False
    assert cfg.logging.print_config is False
    assert cfg.exec_engine.filter_position_reports is True and len(cfg.exec_engine.reconciliation_instrument_ids) == 3
    assert set(cfg.risk_engine.max_notional_per_order.values()) == {sc.MAX_NOTIONAL_USD}


def test_stage_c_cancels_only_its_own_orders_one_by_one():
    src = Path(sc.__file__).read_text(encoding="utf-8")
    code = "\n".join(ln.split("#")[0] for ln in src.splitlines() if not ln.lstrip().startswith(("#", '"', "'")))
    for banned in ("cancel_all_orders(", "close_all_positions(", "external_order_claims=", "manage_stop=True", "MAINNET"):
        assert banned not in code
    journal = [{"client_order_id": "O-1", "cloid": "0xAA", "venue_order_id": "11"}, {"client_order_id": "O-2", "cloid": "0xbb"}]
    rows = [{"coin": "ETH", "oid": "11", "cloid": None}, {"coin": "BTC", "oid": "12", "cloid": "0xBB"},
            {"coin": "BTC", "oid": "99", "cloid": "0x09ebd998ff"}]                # stack_testnet's resting close: not ours
    assert [o["oid"] for o in sc.ours(rows, journal)] == ["11", "12"]
    assert sc.cloid("O-1").startswith("0x") and sc.cloid("O-1") == sc.cloid("O-1")


def test_stage_c_checks_read_the_report():
    rep = {"venue_before": [{"coin": "BTC", "oid": "5"}], "orders": {"killed": True, "result": {"at_start": {"venue_order_ids": ["5"]},
           "placed": {c: {"venue_order_id": str(i)} for i, c in enumerate(("BTC", "ETH", "SOL"))}}},
           "venue_after_kill": {"ours": [{"oid": "1"}]}, "recover": {"result": {"recovered": {"found": True, "canceled": True}}},
           "swept": [], "left_after_sweep": []}
    assert all(sc.checks(rep).values())
    rep["swept"] = ["1"]
    assert not sc.checks(rep)["nothing_left"]


def test_stage_c_strategy_and_node_build_offline_without_sending_anything(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    s = sc.trial_strategy("orders", tmp_path, lambda: None)
    assert str(s.id) == "NTQ-001"
    from nautilus_trader.live.node import TradingNode
    from nautilus_trader.adapters.hyperliquid import HYPERLIQUID, HyperliquidLiveDataClientFactory, HyperliquidLiveExecClientFactory
    node = TradingNode(config=sc.node_config("0x" + "22" * 20, "0x" + "11" * 32, tmp_path, "orders"), loop=sa.fresh_loop())
    node.add_data_client_factory(HYPERLIQUID, HyperliquidLiveDataClientFactory)
    node.add_exec_client_factory(HYPERLIQUID, HyperliquidLiveExecClientFactory)
    node.trader.add_strategy(s)
    node.build()
    try:
        assert [str(c) for c in node.kernel.exec_engine.registered_clients] == ["HYPERLIQUID"]
        assert sc.read_journal(tmp_path) == []                               # built, never run: no order was journalled or sent
    finally:
        node.dispose()

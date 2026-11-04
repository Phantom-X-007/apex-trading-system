import json

import numpy as np

from apex.alpha.smc import Confluence
from apex.ensemble.arbiter import Arbiter
from apex.execution.brokers import PaperBroker, ReplayFeed
from apex.live.runner import LiveRunner, SymbolRunner
from apex.risk.governor import RiskConfig, RiskGovernor
from tests.test_core import SPEC, synth


def make(tmp_path, df, start):
    feed = ReplayFeed(df, start)
    broker = PaperBroker({"TEST": SPEC}, 10_000, feeds={"TEST": feed})
    arb = Arbiter([Confluence()])
    sr = SymbolRunner("TEST", "M5", arb, arb.lifecycles(), window=1200)
    runner = LiveRunner(broker, [sr], RiskGovernor(RiskConfig(), peak_equity=10_000), str(tmp_path), 0)
    return feed, broker, runner


def test_replay_trades_and_journals(tmp_path):
    df = synth(2600)
    feed, broker, runner = make(tmp_path, df, 1300)
    runner.run(on_cycle=feed.advance)
    events = [json.loads(l)["event"] for l in (tmp_path / "journal.jsonl").read_text().splitlines()]
    assert "entry" in events and "error" not in events
    assert np.isfinite(broker.equity())
    # every entry was sent with a broker-side stop
    for l in (tmp_path / "journal.jsonl").read_text().splitlines():
        e = json.loads(l)
        if e["event"] == "entry":
            assert e["sl"] and (e["sl"] < e["price"]) == (e["side"] > 0)


def test_kill_switch_flattens(tmp_path):
    df = synth(2600)
    feed, broker, runner = make(tmp_path, df, 1300)
    n = {"i": 0}

    def cyc():
        n["i"] += 1
        if runner.runners[0].trade is not None:
            (tmp_path / "KILL").write_text("stop")
        return feed.advance()

    runner.run(on_cycle=cyc)
    assert broker.positions("TEST") == []


def test_state_survives_restart(tmp_path):
    df = synth(2600)
    feed, broker, runner = make(tmp_path, df, 1300)
    for _ in range(1300):
        runner.run(max_cycles=1, on_cycle=feed.advance)
        if runner.runners[0].trade is not None:
            break
    assert runner.runners[0].trade is not None
    # new process, same state dir and broker
    arb = Arbiter([Confluence()])
    sr = SymbolRunner("TEST", "M5", arb, arb.lifecycles(), window=1200)
    r2 = LiveRunner(broker, [sr], RiskGovernor(RiskConfig(), peak_equity=10_000), str(tmp_path), 0)
    t = r2.runners[0].trade
    assert t is not None and t.stop == runner.runners[0].trade.stop

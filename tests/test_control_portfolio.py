import json

import numpy as np
import pandas as pd
import pytest

from apex.live.control import Control, CircuitConfig
from apex.portfolio import Sleeve, block_bootstrap_mdd, combine, risk_parity, vol_target
from apex.risk.governor import RiskConfig


def _ctl(tmp_path):
    return Control(tmp_path, RiskConfig())


def test_pause_disable_and_size(tmp_path):
    c = _ctl(tmp_path)
    assert c.entry_allowed("XAUUSD", "trend_vt") is None
    c.execute({"cmd": "pause"})
    assert c.entry_allowed("XAUUSD", "trend_vt") == "operator_paused"
    c.execute({"cmd": "resume"})
    c.execute({"cmd": "disable_symbol", "symbol": "XAUUSD"})
    c.execute({"cmd": "disable_strategy", "strategy": "fast_hull"})
    assert c.entry_allowed("XAUUSD", "trend_vt") == "symbol_disabled"
    assert c.entry_allowed("BTCUSD", "fast_hull") == "strategy_disabled"
    assert c.execute({"cmd": "size_multiplier", "value": 0.5})["ok"]
    assert c.size_scale() == 0.5
    assert not c.execute({"cmd": "size_multiplier", "value": 5})["ok"]


def test_set_is_whitelisted_bounded_and_persisted(tmp_path):
    rc = RiskConfig()
    c = Control(tmp_path, rc)
    assert c.execute({"cmd": "set", "key": "risk_pct", "value": 0.0025})["ok"]
    assert rc.risk_pct == 0.0025
    assert not c.execute({"cmd": "set", "key": "risk_pct", "value": 0.5})["ok"]       # out of bounds
    assert not c.execute({"cmd": "set", "key": "max_lots", "value": 1e9})["ok"]       # not editable
    rc2 = RiskConfig()
    Control(tmp_path, rc2)                                                            # restart re-applies
    assert rc2.risk_pct == 0.0025


def test_circuit_breaker_ratchets_and_resets(tmp_path):
    c = Control(tmp_path, RiskConfig(), CircuitConfig(dd_levels=[0.01, 0.02, 0.03, 0.04, 0.05],
                                                      daily_levels=[1, 1, 1, 1, 1]))
    assert c.update_circuit(98.5, 100, 100) == 1 and c.size_scale() == 0.75
    assert c.update_circuit(99.0, 100, 100) is None and c.state.level == 1    # no automatic step-down
    assert c.update_circuit(95.5, 100, 100) == 4
    assert c.entry_allowed("X", "a") == "circuit_level_4"
    c.execute({"cmd": "circuit_reset"})
    assert c.state.level == 0
    c.execute({"cmd": "circuit_level", "level": 2})
    assert c.size_scale() == 0.5


def test_inbox_commands_and_actions(tmp_path):
    c = _ctl(tmp_path)
    calls = []
    c.actions["flatten_symbol"] = lambda sym, reason: calls.append((sym, reason)) or "done"
    (tmp_path / "commands" / "001.json").write_text(json.dumps({"cmd": "flatten_symbol", "symbol": "XAUUSD"}))
    (tmp_path / "commands" / "002.json").write_text("{not json")
    res = c.poll_inbox()
    assert res[0]["ok"] and calls == [("XAUUSD", "operator_flatten_symbol")]
    assert not res[1]["ok"]
    assert not list((tmp_path / "commands").glob("*.json"))
    assert len(list((tmp_path / "commands" / "done").glob("*.json"))) == 2


def test_risk_parity_is_causal_and_sums_to_one():
    idx = pd.date_range("2020-01-01", periods=200)
    rng = np.random.default_rng(0)
    R = pd.DataFrame({"a": rng.normal(0, 0.01, 200), "b": rng.normal(0, 0.03, 200)}, index=idx)
    w = risk_parity(R, vol_lookback=30, min_obs=10)
    assert np.allclose(w.sum(axis=1), 1.0)
    assert w["a"].iloc[-1] > w["b"].iloc[-1]                      # low vol gets more weight
    R2 = R.copy()
    R2.iloc[-1] = 10.0                                            # shock on the last day
    assert np.allclose(risk_parity(R2, 30, 10).iloc[-1], w.iloc[-1])   # today's weights ignore today


def test_vol_target_and_combine_gates():
    idx = pd.date_range("2015-01-01", periods=1500)
    rng = np.random.default_rng(1)
    sl = []
    for k in range(4):
        r = pd.Series(rng.normal(0.0004, 0.004, 1500), index=idx)
        t = pd.DataFrame({"r_multiple": rng.normal(0.1, 1.0, 60), "pnl": rng.normal(10, 100, 60),
                          "bars_held": 10, "mfe_r": 1.0, "mae_r": -0.5})
        sl.append(Sleeve(f"s{k}", r, t))
    vt = vol_target(sl[0].returns, 0.10, 252)
    assert abs(vt.iloc[200:].std() * np.sqrt(252) - 0.10) < 0.03
    rep = combine(sl, n_trials=4, periods=252, var_sr=1e-5)
    assert rep["dsr_method"] == "cross_variant" and rep["pooled_trades"] == 240
    assert set(rep["gates"]) == {"profit_factor", "psr", "dsr", "mc_mdd_p95", "min_trades"}
    assert 0 <= block_bootstrap_mdd(sl[0].returns)["mdd_p95"] < 1


def test_multi_market_runner_obeys_operator_commands(tmp_path):
    """Two real markets replayed through the live runner; operator disables one, then pauses everything."""
    from apex.alpha.trend_vt import TrendVT
    from apex.data.loaders import load_csv
    from apex.ensemble.arbiter import Arbiter
    from apex.execution.brokers import PaperBroker, ReplayFeed
    from apex.live.runner import LiveRunner, SymbolRunner
    from apex.risk.governor import RiskGovernor
    from apex.universe import market_spec
    from pathlib import Path

    paths = {s: Path("data/etf") / f"{s}_D1.csv" for s in ("GLD", "SPY")}
    if not all(p.exists() for p in paths.values()):
        pytest.skip("ETF data not downloaded")
    dfs = {s: load_csv(str(p)).iloc[-1600:] for s, p in paths.items()}
    feeds = {s: ReplayFeed(d, 700) for s, d in dfs.items()}
    specs = {s: market_spec(s, "metals" if s == "GLD" else "equity", float(d["close"].median())) for s, d in dfs.items()}
    broker = PaperBroker(specs, 1_000_000, feeds=feeds)
    runners = []
    for s in dfs:
        arb = Arbiter([TrendVT({"lb_fast": 21, "lb_mid": 63, "lb_slow": 252})])
        runners.append(SymbolRunner(s, "D1", arb, arb.lifecycles(), group=s, window=600))
    rk = RiskConfig(max_lots=1e9, loss_streak=1000)
    runner = LiveRunner(broker, runners, RiskGovernor(rk, peak_equity=1_000_000), str(tmp_path), 0)
    inbox = tmp_path / "commands"
    (inbox / "a.json").write_text(json.dumps({"cmd": "disable_symbol", "symbol": "SPY"}))
    n = {"i": 0}

    def cyc():
        n["i"] += 1
        if n["i"] == 600:
            (inbox / "b.json").write_text(json.dumps({"cmd": "pause"}))
        ok = [f.advance() for f in feeds.values()]
        return all(ok)

    runner.run(on_cycle=cyc)
    ev = [json.loads(l) for l in (tmp_path / "journal.jsonl").read_text().splitlines()]
    entries = [e for e in ev if e["event"] == "entry"]
    blocked = [e for e in ev if e["event"] == "entry_blocked"]
    assert entries and all(e["symbol"] == "GLD" for e in entries)          # SPY never traded
    assert any(b["reason"] == "symbol_disabled" for b in blocked)
    assert any(b["reason"] == "operator_paused" for b in blocked)
    paused_at = next(i for i, e in enumerate(ev) if e["event"] == "operator_command" and e["command"]["cmd"] == "pause")
    assert not [e for e in ev[paused_at:] if e["event"] == "entry"]       # nothing new after pause
    assert json.loads((tmp_path / "control.json").read_text())["paused"] is True


def test_a_bad_command_file_is_answered_and_removed_never_raised(tmp_path):
    """A command the runner cannot read or apply must leave the inbox, or it raises again every hour and the runner never trades."""
    from types import SimpleNamespace
    c = Control(tmp_path, SimpleNamespace())
    (c.inbox / "a.json").write_bytes(b'{"cmd": "pause", "reason": "\x81\x8d"}')     # not UTF-8
    (c.inbox / "b.json").write_text(json.dumps({"cmd": "set", "key": "risk_pct", "value": 0.01}), encoding="utf-8")  # runner has no risk_pct
    (c.inbox / "c.json").write_text(json.dumps({"cmd": "pause", "reason": "réunion"}), encoding="utf-8")
    res = c.poll_inbox()
    assert [r["ok"] for r in res] == [False, False, True]
    assert not list(c.inbox.glob("*.json")) and c.state.paused

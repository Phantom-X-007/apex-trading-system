"""stack_best (HL_EDGE section 76): stack_all plus the owner's three forward picks, known by name everywhere a runner list is kept."""
from __future__ import annotations

import contextlib
import re
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import tv_gold as g
from apex.app import data as D
from apex.fund import estate_shadow as es
from apex.live import stack_exec as se
from apex.live import stack_testnet as tn
from apex.live import testnet_gap as tg

ROOT = Path(__file__).resolve().parents[1]
NOW = pd.Timestamp("2026-11-16 05:00")


def test_stack_best_is_stack_all_with_its_own_folder_and_extras():
    b, a = se.runner_args("stack_best"), se.runner_args("stack_all")
    assert b["state"] == se.STATE_BEST != a["state"]
    assert b["extras"] is se._best_extras
    for k in ("targets_path", "limits", "margin_target", "net_cap", "cut_order"):
        assert b[k] == a[k], k


def test_extras_are_stack_alls_plus_the_three_picks(monkeypatch):
    monkeypatch.setattr(se, "_all_extras", lambda now: ({"BTC": 0.10, "ETH": -0.05}, ["all"]))
    monkeypatch.setattr(es, "superatr_extras", lambda now: ({"BTC": 0.012, "PAXG": 0.12}, ["superatr"]))
    monkeypatch.setattr(es, "lab_family_extras", lambda now: ({"INJ": -0.006}, []))
    out, notes = se._best_extras(NOW)
    assert out == pytest.approx({"BTC": 0.112, "ETH": -0.05, "PAXG": 0.12, "INJ": -0.006}) and notes == ["all", "superatr"]


def _bars(n=400, seed=3):
    rng = np.random.default_rng(seed)
    c = 100 * np.exp(np.cumsum(rng.normal(0.001, 0.01, n)))
    idx = pd.date_range(NOW - pd.Timedelta(hours=n), periods=n, freq="h")
    return pd.DataFrame({"open": c, "high": c * 1.004, "low": c * 0.996, "close": c, "volume": 1.0}, index=idx)


def test_superatr_weights_follow_the_rules_open_position_and_skip_stale_coins(tmp_path):
    bars = _bars()
    bars.to_parquet(tmp_path / "BTC_1h.parquet")
    bars.iloc[:-10].to_parquet(tmp_path / "ETH_1h.parquet")                # ends 10 h ago: stale
    w, notes = es.superatr_extras(NOW, root=tmp_path, bars_path=tmp_path / "none.parquet")
    size = g.simulate_superatr(bars, prm=g.SUPERATR_STOP).attrs["open_size"]
    assert w.get("BTC", 0.0) == pytest.approx(es.OWNER_PICK_WEIGHT / len(es.BREADTH) * size)
    assert "ETH" not in w and "PAXG" not in w
    assert any("PAXG bars stale" in n for n in notes) and any("coins without fresh bars" in n for n in notes)


def test_open_size_is_the_unsold_share_of_the_open_lots():
    t = g.simulate_superatr(_bars(), prm=g.SUPERATR_STOP)
    open_rows = t[t["open"]]
    s = t.attrs["open_size"]
    assert abs(s) <= 1.0 + 1e-9
    assert (s == 0) == (len(open_rows) == 0)
    if len(open_rows):
        assert np.sign(s) == open_rows["side"].iloc[-1]


def test_a_lab_family_is_one_twentieth_of_the_weight_a_coin(monkeypatch):
    monkeypatch.setattr(es, "lab_positions", lambda now, root=None: {"bayesian_trend": {"BTC": 1, "INJ": -1, "ETH": 0}, "super_volume": {"BTC": 1}})
    w, notes = es.lab_family_extras(NOW)
    per = es.OWNER_PICK_WEIGHT / len(es.LAB_COINS)
    assert w == pytest.approx({"BTC": per, "INJ": -per}) and notes == []


def test_hourly_maps_best_to_stack_best(monkeypatch):
    seen = {}
    monkeypatch.setattr(se, "run", lambda **kw: seen.update(kw) or {"status": "held"})
    monkeypatch.setattr(se, "SLEEVES_MAX", ())
    monkeypatch.setattr(se, "state_lock", contextlib.nullcontext)
    se.hourly(best=True, env={})
    assert seen["state"] == se.STATE_BEST


def test_every_runner_list_knows_stack_best():
    assert "stack_best" in tn.RUNNERS and "stack_best" in tg.STACK_RUNNERS
    assert "stack_best" in D.RUNNER_ORDER and "stack_best" in D.TESTNET_RUNNERS
    ps1 = (ROOT / "scripts" / "keepalive.ps1").read_text(encoding="utf-8")
    listed = re.search(r'-in @\(([^)]*)\)', ps1).group(1)
    assert set(re.findall(r'"([a-z0-9_]+)"', listed)) == set(tn.RUNNERS)
    tick = (ROOT / "scripts" / "fund_tick.py").read_text(encoding="utf-8")
    assert "hourly(best=True)" in tick and "hourly(limits_only=True, best=True)" in tick
    status = (ROOT / "apex" / "hl_status.py").read_text(encoding="utf-8")
    from apex import runner_names
    assert "_runner_names.STACK_RUNNERS" in status and "stack_best" in runner_names.STACK_RUNNERS     # one list (apex/runner_names.py)


def test_a_geared_testnet_copy_plans_legs_down_to_its_own_minimum():
    from apex.live import hl_core_exec as hx

    class Geared:
        min_order_usd = tn.MIN_ORDER_USD / 5.0

    class Paper:
        pass

    class Odd:
        min_order_usd = float("nan")

    assert hx.planner_min(Geared()) == pytest.approx(2.0)
    assert hx.planner_min(Paper()) == hx.MIN_NOTIONAL
    assert hx.planner_min(Odd()) == hx.MIN_NOTIONAL

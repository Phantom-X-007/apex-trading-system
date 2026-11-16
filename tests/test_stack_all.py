"""stack_all (HL_EDGE section 73): stack_max's runner with the two chassis rules added, known by name everywhere a runner list is kept."""
from __future__ import annotations

import contextlib
import re
from pathlib import Path

import pandas as pd
import pytest

from apex.fund import estate_shadow as es
from apex.live import stack_exec as se
from apex.live import stack_testnet as tn
from apex.live import testnet_gap as tg

ROOT = Path(__file__).resolve().parents[1]


def test_stack_all_is_stack_max_with_its_own_folder_and_extras():
    a, m = se.runner_args("stack_all"), se.runner_args("stack_max")
    assert a["state"] == se.STATE_ALL != m["state"]
    assert a["extras"] is se._all_extras
    for k in ("targets_path", "limits", "margin_target", "net_cap", "cut_order"):
        assert a[k] == m[k], k


def test_extras_are_stack_maxs_plus_the_chassis_rules(monkeypatch):
    monkeypatch.setattr(se, "_max_all_extras", lambda now: ({"BTC": 0.10, "ETH": -0.05}, ["max"]))
    monkeypatch.setattr(es, "chassis_extras", lambda now: ({"BTC": 0.02, "SOL": 0.03}, ["chassis"]))
    out, notes = se._all_extras(pd.Timestamp("2026-11-16 04:00"))
    assert out == pytest.approx({"BTC": 0.12, "ETH": -0.05, "SOL": 0.03}) and notes == ["max", "chassis"]


def test_chassis_weights_are_crypto_only_and_skip_stale_coins(tmp_path):
    w, notes = es.chassis_extras(pd.Timestamp("2026-11-16 04:00"), root=tmp_path)
    assert w == {} and "coins without fresh bars" in notes[0]
    try:
        es.chassis_extras(pd.Timestamp("2026-11-16 04:00"), root=tmp_path, coins=("xyz:GOLD",))
    except ValueError as e:
        assert "crypto rule" in str(e)
    else:
        raise AssertionError("a non-crypto coin must be refused")


def test_hourly_maps_everything_to_stack_all(monkeypatch):
    seen = {}
    monkeypatch.setattr(se, "run", lambda **kw: seen.update(kw) or {"status": "held"})
    monkeypatch.setattr(se, "SLEEVES_MAX", ())
    monkeypatch.setattr(se, "state_lock", contextlib.nullcontext)        # never wait on the live runners' lock
    se.hourly(everything=True, env={})
    assert seen["state"] == se.STATE_ALL


def test_every_runner_list_knows_stack_all():
    assert "stack_all" in tn.RUNNERS and "stack_all" in tg.STACK_RUNNERS
    ps1 = (ROOT / "scripts" / "keepalive.ps1").read_text(encoding="utf-8")
    listed = re.search(r'-in @\(([^)]*)\)', ps1).group(1)
    assert set(re.findall(r'"([a-z0-9_]+)"', listed)) == set(tn.RUNNERS)
    tick = (ROOT / "scripts" / "fund_tick.py").read_text(encoding="utf-8")
    assert "hourly(everything=True)" in tick and "hourly(limits_only=True, everything=True)" in tick

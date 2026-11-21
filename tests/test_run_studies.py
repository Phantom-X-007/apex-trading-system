"""Offline unit tests for apex/strategies/run_studies.py (HL_EDGE 142-145)."""
from __future__ import annotations

import re
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex.strategies import HoldoutGuard, run_studies as RS
from apex.trials import REGISTRY_TRIALS


def _synthetic_panel(seed: int = 42, n_days: int = 920, n_coins: int = 16) -> dict:
    """Synthetic multi-coin panel spanning 2023-06-01 .. ~2025-12-08 (covers dev windows)."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2023-06-01", periods=n_days, freq="D")
    coins = ["BTC", "ETH"] + [f"ALT{i}" for i in range(n_coins - 2)]
    mkt = rng.normal(0.0, 0.02, size=(n_days, 1))
    idio = rng.normal(0.0, 0.025, size=(n_days, n_coins))
    rets = 0.6 * mkt + idio
    prices = 100.0 * np.exp(np.cumsum(rets, axis=0))
    vols = rng.uniform(2e6, 5e7, size=(n_days, n_coins))
    bf = rng.normal(0.0001, 0.0003, size=(n_days, n_coins))
    f = bf + rng.normal(0.0, 0.00005, size=(n_days, n_coins))
    return {
        "P": pd.DataFrame(prices, index=idx, columns=coins),
        "V": pd.DataFrame(vols, index=idx, columns=coins),
        "BF": pd.DataFrame(bf, index=idx, columns=coins),
        "F": pd.DataFrame(f, index=idx, columns=coins),
    }


def test_registry_trials_matches_hl_edge_doc():
    doc = Path(__file__).resolve().parents[1] / "docs" / "HL_EDGE.md"
    matches = re.findall(r"Trial count goes to (\d+)\.", doc.read_text(encoding="utf-8"))
    assert matches, "No trial count declaration found in docs/HL_EDGE.md"
    assert int(matches[-1]) == REGISTRY_TRIALS == 314


def test_cut_truncates_without_mutating_input():
    data = _synthetic_panel(n_days=20)
    orig_len = len(data["P"])
    cut_end = data["P"].index[9]
    sub = RS._cut(data, cut_end)
    assert len(sub["P"]) == 10
    assert sub["P"].index.max() == cut_end
    assert len(data["P"]) == orig_len


def test_funding_persistence_deterministic_and_blocks_holdout_on_fail(tmp_path):
    data = _synthetic_panel(seed=101, n_days=920, n_coins=16)
    r1 = RS.run_funding_persistence(data, open_holdout=False, reports_dir=tmp_path)
    r2 = RS.run_funding_persistence(data, open_holdout=False, reports_dir=tmp_path)
    assert r1 == r2
    assert r1["cluster"] == 311
    assert r1["trials"] == REGISTRY_TRIALS
    assert r1["holdout"] is None
    assert r1["dev"]["pass"] is False

    marker = tmp_path / "funding_persistence_holdout_opened.txt"
    with pytest.raises(PermissionError, match="development"):
        RS.run_funding_persistence(data, open_holdout=True, reports_dir=tmp_path)
    assert not marker.exists()


def test_orthogonal_and_combo_deterministic_and_guard_holdout(tmp_path):
    data = _synthetic_panel(seed=202, n_days=920, n_coins=16)
    ro = RS.run_orthogonal_factors(data, open_holdout=False, reports_dir=tmp_path)
    rc = RS.run_core_netted_combo(data, open_holdout=False, reports_dir=tmp_path)
    assert ro["cluster"] == 312 and ro["holdout"] is None
    assert rc["cluster"] == 313 and rc["holdout"] is None
    assert "turnover_reduction_pct" in rc["dev"]
    assert rc["dev"]["pass"] is False

    with pytest.raises(PermissionError, match="development"):
        RS.run_core_netted_combo(data, open_holdout=True, reports_dir=tmp_path)
    assert not (tmp_path / "core_netted_combo_holdout_opened.txt").exists()


def test_holdout_guard_single_use(tmp_path):
    marker = tmp_path / "demo_holdout_opened.txt"
    g = HoldoutGuard(marker, "demo")
    g.open_once(True)
    assert marker.exists()
    with pytest.raises(RuntimeError, match="already opened"):
        g.open_once(True)

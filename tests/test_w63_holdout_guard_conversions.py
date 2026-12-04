"""W63 (Pure Lane A): the readers converted onto apex/holdout_guard.py, on synthetic fixtures only (no real data, no study is run).

Each converted module checks every frame at its read choke point against the sealed DATE windows:
- with the module's registered development cut, a lake that holds rows inside a window comes back exactly as before (cut, not refused);
- with the cut moved into a window (monkeypatched), the same read raises HoldoutGuardError naming the module's purpose;
- dataset_of / guard_read recognise a sealed folder from the file path, also in a lake copied to a folder not called data/.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import holdout_guard as HG


def _daily(start: str, end: str, col: str = "c", tz=None) -> pd.DataFrame:
    idx = pd.date_range(start, end, freq="D", tz=tz)
    return pd.DataFrame({col: np.linspace(100.0, 200.0, len(idx))}, index=idx)


def _put(root: Path, rel: str, df: pd.DataFrame) -> Path:
    p = root.joinpath(*rel.split("/"))
    p.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(p)
    return p


# ------------------------------------------------------------------------------------------------ the helpers
@pytest.mark.parametrize("path,root,want", [
    ("C:/x/lake/hl/d1/BTC.parquet", None, "hl/d1/BTC.parquet"),
    ("C:/x/data/hl/d1/BTC.parquet", None, "hl/d1/BTC.parquet"),
    ("/tmp/p/funding/binance_BTCUSDT.parquet", None, "funding/binance_BTCUSDT.parquet"),
    ("/tmp/p/mirror/lab/y2026/ETH.parquet", None, "lab/y2026/ETH.parquet"),
])
def test_dataset_of_finds_the_sealed_folder_in_any_lake(path, root, want):
    assert HG.dataset_of(path, root) == want


@pytest.mark.parametrize("path", ["/tmp/p/archive/perp_BTC_1h.parquet", "C:/x/live_hl/BTC_1h.parquet", "C:/x/hl/live/d1/BTC.parquet",
                                  "C:/x/universe_ohlcv/BTCUSDT.parquet", "C:/x/hl/d1x/BTC.parquet"])
def test_dataset_of_leaves_unsealed_files_unsealed(path):
    assert HG.windows_for(HG.dataset_of(path)) == ()


def test_dataset_of_prefers_the_given_root(tmp_path):
    p = tmp_path / "hl" / "xyz" / "d1" / "xyz_TSLA.parquet"
    assert HG.dataset_of(p, tmp_path) == "hl/xyz/d1/xyz_TSLA.parquet"
    assert [w.window_id for w in HG.windows_for(HG.dataset_of(p, tmp_path))] == ["xyz_holdout"]


def test_guard_read_refuses_sealed_rows_and_passes_everything_else(tmp_path):
    rec = tmp_path / "none.jsonl"
    inside = _daily("2025-06-28", "2025-07-02")
    with pytest.raises(HG.HoldoutGuardError, match="hl_native_holdout"):
        HG.guard_read(inside, "a_reader", tmp_path / "hl" / "d1" / "BTC.parquet", records=rec)
    assert HG.guard_read(inside, "a_reader", tmp_path / "live_hl" / "BTC_1h.parquet", records=rec) is inside
    before = inside.loc[:"2025-06-30"]
    assert HG.guard_read(before, "a_reader", tmp_path / "hl" / "d1" / "BTC.parquet", records=rec) is before
    empty = inside.iloc[:0]
    assert HG.guard_read(empty, "a_reader", tmp_path / "hl" / "d1" / "BTC.parquet", records=rec) is empty
    col = pd.DataFrame({"t": inside.index, "x": 1.0})                           # time in a column
    with pytest.raises(HG.HoldoutGuardError):
        HG.guard_read(col, "a_reader", "funding/hyperliquid_BTC.parquet", index=col["t"], records=rec)
    with pytest.raises(ValueError):
        HG.guard_read(inside, "", "hl/d1/BTC.parquet", records=rec)


# ------------------------------------------------------------------------------------------------ frontier_feature_store
def test_frontier_feature_store_read_is_guarded(tmp_path, monkeypatch):
    from apex.features import frontier_feature_store as M

    monkeypatch.setattr(HG, "DEFAULT_RECORDS", tmp_path / "no_records.jsonl")
    p = _put(tmp_path, "funding/hyperliquid_ETH.parquet", _daily("2024-11-01", "2025-08-31", "rate"))
    out = M._read_parquet_pre_holdout(p, M.BINANCE_DEV_END)
    assert len(out) and out.index.max() <= M.BINANCE_DEV_END                  # the registered cut: unchanged, nothing refused
    with pytest.raises(HG.HoldoutGuardError, match="frontier_feature_store"):
        M._read_parquet_pre_holdout(p, pd.Timestamp("2025-08-31"))           # a cut inside hl_native_holdout is refused
    assert M.HOLDOUT_GUARD_PURPOSE == "frontier_feature_store"


# ------------------------------------------------------------------------------------------------ hl_tradable_kalman_statarb
def _kalman_lake(root: Path, coins=("BTC", "ETH")) -> None:
    days = pd.date_range("2023-06-01", "2025-12-31", freq="D")
    rows = [{"time": d, "coin": c, "daily_usd_volume": 1e7, "sum_funding": 0.01} for d in days for c in coins]
    stats = pd.DataFrame(rows)
    (root / "hl" / "stats").mkdir(parents=True)
    stats[["time", "coin", "daily_usd_volume"]].to_parquet(root / "hl" / "stats" / "daily_usd_volume_by_coin.parquet")
    stats[["time", "coin", "sum_funding"]].to_parquet(root / "hl" / "stats" / "funding_rate.parquet")
    for i, c in enumerate(coins):
        _put(root, f"hl/d1/{c}.parquet", pd.DataFrame({"c": 100.0 * (i + 1) + np.arange(len(days), dtype=float)}, index=days))


def test_kalman_statarb_panel_is_guarded(tmp_path, monkeypatch):
    from apex import hl_tradable_kalman_statarb as M

    monkeypatch.setattr(HG, "DEFAULT_RECORDS", tmp_path / "no_records.jsonl")
    _kalman_lake(tmp_path / "a")
    M._PANEL_CACHE.clear()
    panel = M.load_hl_dev_panel(tmp_path / "a", ["BTC", "ETH"])
    assert panel is not None and panel["P"].index.max() == M.DEV_END            # cut at 2025-06-30, as registered
    _kalman_lake(tmp_path / "b")
    monkeypatch.setattr(M, "DEV_END", pd.Timestamp("2025-09-30"))
    with pytest.raises(HG.HoldoutGuardError, match="hl_tradable_kalman_statarb"):
        M.load_hl_dev_panel(tmp_path / "b", ["BTC", "ETH"])
    M._PANEL_CACHE.clear()


# ------------------------------------------------------------------------------------------------ p14 / p02 / coupled / p05
def test_p14_choke_point_is_guarded(tmp_path, monkeypatch):
    from apex import p14_hl_maker_residual_book as M

    monkeypatch.setattr(HG, "DEFAULT_RECORDS", tmp_path / "no_records.jsonl")
    _put(tmp_path, "hl/d1/BTC.parquet", _daily("2024-06-01", "2025-09-30"))
    df = pd.DataFrame({"time": pd.date_range("2024-06-01", "2025-09-30", freq="D"), "rate": 1e-5})
    (tmp_path / "funding").mkdir()
    df.to_parquet(tmp_path / "funding" / "hyperliquid_BTC.parquet")
    assert M._read_parquet_pre_holdout(tmp_path, ("hl", "d1", "BTC.parquet")).index.max() <= M.DEV_END
    assert M._read_parquet_pre_holdout(tmp_path, ("funding", "hyperliquid_BTC.parquet"), time_col="time")["time"].max() <= M.DEV_END
    monkeypatch.setattr(M, "DEV_END", pd.Timestamp("2025-09-30"))
    with pytest.raises(HG.HoldoutGuardError, match="p14_hl_maker_residual_book"):
        M._read_parquet_pre_holdout(tmp_path, ("hl", "d1", "BTC.parquet"))
    with pytest.raises(HG.HoldoutGuardError, match="p14_hl_maker_residual_book"):
        M._read_parquet_pre_holdout(tmp_path, ("funding", "hyperliquid_BTC.parquet"), time_col="time")


def test_p02_choke_point_is_guarded(tmp_path, monkeypatch):
    from apex import p02_intraday_1h_grid_lab as M

    monkeypatch.setattr(HG, "DEFAULT_RECORDS", tmp_path / "no_records.jsonl")
    _put(tmp_path, "funding/binance_BTCUSDT.parquet", _daily("2024-10-01", "2025-03-31", "rate"))
    assert M._read_parquet_pre_holdout(tmp_path, ("funding", "binance_BTCUSDT.parquet")).index.max() <= M.DEV_END
    monkeypatch.setattr(M, "DEV_END", pd.Timestamp("2025-03-31"))
    with pytest.raises(HG.HoldoutGuardError, match="binance_858_holdout"):
        M._read_parquet_pre_holdout(tmp_path, ("funding", "binance_BTCUSDT.parquet"))


def test_coupled_choke_point_is_guarded_under_the_callers_purpose(tmp_path, monkeypatch):
    from apex import coupled_alpha_discovery_lab as M

    monkeypatch.setattr(HG, "DEFAULT_RECORDS", tmp_path / "no_records.jsonl")
    _put(tmp_path, "funding/binance_ETHUSDT.parquet", _daily("2024-10-01", "2025-03-31", "rate"))
    rel = ("funding", "binance_ETHUSDT.parquet")
    assert M._read_pre_holdout(tmp_path, rel, M._LoadCounter()).index.max() <= M.DEV_END
    monkeypatch.setattr(M, "DEV_END", pd.Timestamp("2025-03-31"))
    with pytest.raises(HG.HoldoutGuardError, match="coupled_alpha_discovery_lab"):
        M._read_pre_holdout(tmp_path, rel, M._LoadCounter())
    with pytest.raises(HG.HoldoutGuardError, match="p05_unified_event_book"):
        M._read_pre_holdout(tmp_path, rel, M._LoadCounter(), purpose="p05_unified_event_book")


def test_p05_table_choke_point_is_guarded(tmp_path, monkeypatch):
    from apex import coupled_alpha_discovery_lab as C
    from apex import p05_unified_event_book as M

    monkeypatch.setattr(HG, "DEFAULT_RECORDS", tmp_path / "no_records.jsonl")
    (tmp_path / "funding").mkdir()
    pd.DataFrame({"time": pd.date_range("2024-11-01", "2025-02-28", freq="D"), "rate": 1e-4}).to_parquet(
        tmp_path / "funding" / "binance_SOLUSDT.parquet")
    out = M._read_table_pre_holdout(tmp_path, ("funding", "binance_SOLUSDT.parquet"), "time", C._LoadCounter())
    assert len(out) and out["time"].max() < M.HOLDOUT_TS
    monkeypatch.setattr(M, "HOLDOUT_TS", pd.Timestamp("2025-03-01"))
    with pytest.raises(HG.HoldoutGuardError, match="p05_unified_event_book"):
        M._read_table_pre_holdout(tmp_path, ("funding", "binance_SOLUSDT.parquet"), "time", C._LoadCounter())
    assert M.HOLDOUT_GUARD_PURPOSE == "p05_unified_event_book"


# ------------------------------------------------------------------------------------------------ hl_xyz
def test_hl_xyz_dates_are_its_window_and_openings_record_it(monkeypatch, tmp_path):
    from apex import hl_xyz as M

    monkeypatch.setattr(HG, "DEFAULT_RECORDS", tmp_path / "no_records.jsonl")
    w = {x.window_id: x for x in HG.SEALED_WINDOWS}[M.HOLDOUT_WINDOW]
    assert (w.start, w.end) == (M.HOLD_START, M.HOLD_END)
    assert HG.last_development_day("hl/xyz", "2099-01-01") == M.DEV_END
    r = pd.Series(1.0, index=pd.date_range("2026-06-01", "2026-07-31"))
    assert M._slice(r, False).index.max() == pd.Timestamp(M.DEV_END)            # development slice unchanged
    monkeypatch.setattr(M, "DEV_END", "2026-07-15")
    with pytest.raises(HG.HoldoutGuardError, match="xyz_holdout"):
        M._slice(r, False)                                                     # a development slice reaching the holdout raises
    src = Path(M.__file__).read_text(encoding="utf-8")
    assert src.count("OPENED, __file__, windows=(HOLDOUT_WINDOW,))") == 2 and "OPENED, __file__)" not in src

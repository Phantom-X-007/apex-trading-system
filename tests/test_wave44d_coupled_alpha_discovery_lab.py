"""Wave 44-D verification suite: Cross-Desk Coupled Alpha Discovery Lab (Pure Lane A, strictly pre-holdout).

Covers the five pre-registered couplings, 5/5 prefix_sha256 causality proofs and 5/5 leaky negative controls, hard
holdout refusal proven with a POISONED post-2024 data lake, missing-data_dir offline degradation (never the main
checkout), fail-closed NaN/Inf/empty handling, zero-float viewer-safe sealed wire output, SHA-256 tamper rejection and an
honest real-data pre-holdout smoke test (skipped cleanly when no lake exists). Result VALUES on real data are never
pinned: the lab reports what it measures, pass or fail.
"""
from __future__ import annotations

import ast
import copy
import dataclasses
import json
import math
import re
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

import numpy as np
import pandas as pd
import pytest

from apex import coupled_alpha_discovery_lab as lab
from apex.trials import REGISTRY_TRIALS

ROOT = Path(__file__).resolve().parents[1]
NOW_MS = 1_700_000_000_000
CIDS = lab.COUPLING_IDS
MINI_COINS = ("BTC", "ETH", "BNB", "SOL", "XRP", "ADA", "DOGE", "LINK", "LTC", "AVAX", "DOT", "UNI", "ATOM", "NEAR")


def _has_raw_float(obj: Any) -> bool:
    if isinstance(obj, float):
        return True
    if isinstance(obj, Mapping):
        return any(_has_raw_float(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_has_raw_float(v) for v in obj)
    return False


# ---------------------------------------------------------------------------
# A deterministic mini data lake in the real on-disk layout (clean and poisoned)
# ---------------------------------------------------------------------------
def _write_lake(root: Path, *, poison: bool) -> Path:
    rng = np.random.default_rng(1144)
    dates = pd.date_range("2023-01-01", "2024-12-31", freq="D")
    t_len, n = len(dates), len(MINI_COINS)
    common = rng.normal(0.0004, 0.022, size=t_len)
    drift = np.zeros((t_len, n))
    for t in range(1, t_len):
        drift[t] = 0.95 * drift[t - 1] + rng.normal(0.0, 0.0013, size=n)
    ret = 1.1 * common[:, None] + drift + rng.normal(0.0, 0.015, size=(t_len, n))
    close = 50.0 * np.exp(np.cumsum(ret, axis=0))
    spread = np.abs(rng.normal(0.01, 0.005, size=(t_len, n)))
    high, low = close * (1.0 + spread), close * (1.0 - spread)
    size = np.exp(rng.normal(math.log(2e8), 0.6, size=n))
    qvol = size[None, :] * np.exp(rng.normal(0.0, 0.25, size=(t_len, n)))
    snap_days = np.arange(0, t_len, 5)
    depth1 = qvol[snap_days] * 0.01
    skew = rng.normal(0.16, 0.1, size=(snap_days.size, n))
    prng = np.random.default_rng(99)
    post = pd.date_range("2025-01-01", "2025-02-28", freq="D")

    for j, coin in enumerate(MINI_COINS):
        uni = pd.DataFrame(
            {"open": close[:, j], "high": high[:, j], "low": low[:, j], "close": close[:, j], "volume": qvol[:, j] / close[:, j],
             "qvol": qvol[:, j], "trades": 1000},
            index=dates,
        )
        if poison:
            bad = pd.DataFrame(
                {"open": 1e9, "high": 2e9, "low": 5e8, "close": prng.uniform(1e8, 9e9, size=post.size), "volume": 1e12, "qvol": 1e18, "trades": 1},
                index=post,
            )
            uni = pd.concat([uni, bad])
        (root / "universe_ohlcv").mkdir(parents=True, exist_ok=True)
        uni.to_parquet(root / "universe_ohlcv" / f"{coin}USDT.parquet")

        def _funding(days: pd.DatetimeIndex, rate_mu: float) -> pd.DataFrame:
            stamps = []
            for d0 in days:
                stamps.extend([d0 + pd.Timedelta(milliseconds=6), d0 + pd.Timedelta(hours=8, milliseconds=2), d0 + pd.Timedelta(hours=16, milliseconds=2)])
            idx = pd.DatetimeIndex(stamps, name="calc_time")
            return pd.DataFrame({"rate": rng.normal(rate_mu, 0.00012, size=len(idx)) + 0.0001 * (j % 3)}, index=idx)

        (root / "funding_early").mkdir(parents=True, exist_ok=True)
        (root / "funding").mkdir(parents=True, exist_ok=True)
        _funding(dates[dates < "2024-01-01"], 0.0002).to_parquet(root / "funding_early" / f"{coin}.parquet")
        f24 = _funding(dates[dates >= "2024-01-01"], 0.0002)
        if poison:
            bad_f = pd.DataFrame({"rate": 5.0}, index=pd.DatetimeIndex([p + pd.Timedelta(hours=8) for p in post], name="calc_time"))
            f24 = pd.concat([f24, bad_f])
        f24.to_parquet(root / "funding" / f"binance_{coin}USDT.parquet")

        oi_idx = pd.date_range("2023-01-01", "2024-12-31 18:00", freq="6h", name=None)
        oi = pd.DataFrame({"oi_usd": np.repeat(qvol[:, j] * 6.0, 4)[: len(oi_idx)]}, index=oi_idx)
        if poison:
            oi = pd.concat([oi, pd.DataFrame({"oi_usd": 1e18}, index=pd.date_range("2025-01-01", "2025-02-28", freq="6h"))])
        (root / "metrics").mkdir(parents=True, exist_ok=True)
        oi.to_parquet(root / "metrics" / f"{coin}USDT_1h.parquet")

        dep = pd.DataFrame({"depth1": depth1[:, j], "depth5": depth1[:, j] * 3.5, "skew5": skew[:, j]}, index=dates[snap_days])
        if poison:
            dep = pd.concat([dep, pd.DataFrame({"depth1": 1e15, "depth5": 9e15, "skew5": 0.99}, index=pd.date_range("2025-01-02", "2025-02-20", freq="5D"))])
        (root / "depth").mkdir(parents=True, exist_ok=True)
        dep.to_parquet(root / "depth" / f"{coin}USDT.parquet")

    if poison:
        for sealed in (root / "m1_oos", root / "lab" / "y2026"):
            sealed.mkdir(parents=True, exist_ok=True)
            (sealed / "JUNK.parquet").write_bytes(b"this is not a parquet file: touching it would raise")
    return root


@pytest.fixture(scope="module")
def clean_lake(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _write_lake(tmp_path_factory.mktemp("lake_clean"), poison=False)


@pytest.fixture(scope="module")
def poisoned_lake(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _write_lake(tmp_path_factory.mktemp("lake_poison"), poison=True)


@pytest.fixture(scope="module")
def syn_panel() -> lab.Panel:
    return lab.synthetic_panel()


@pytest.fixture(scope="module")
def syn_doc() -> dict:
    return lab.build_coupled_alpha_lab_snapshot(offline_only=True, now_ms=NOW_MS)


@pytest.fixture(scope="module")
def clean_doc(clean_lake: Path) -> dict:
    return lab.build_coupled_alpha_lab_snapshot(data_dir=clean_lake, now_ms=NOW_MS)


@pytest.fixture(scope="module")
def poison_doc(poisoned_lake: Path) -> dict:
    return lab.build_coupled_alpha_lab_snapshot(data_dir=poisoned_lake, now_ms=NOW_MS)


# ---------------------------------------------------------------------------
# 1. Constitution: flags, no live/signing/network imports, no registry or file writes
# ---------------------------------------------------------------------------
def test_constitutional_flags_and_zero_live_network_or_write_paths():
    assert lab.PAPER_SHADOW_ONLY is True
    assert lab.LIVE_ORDER_CAPABLE is False
    assert lab.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert lab.PROMOTION_CLAIM == "NONE"
    src = (ROOT / "apex" / "coupled_alpha_discovery_lab.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden_roots = {"ccxt", "web3", "eth_account", "hyperliquid", "solana", "solders", "requests", "urllib", "socket",
                       "subprocess", "http", "aiohttp", "websockets"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("apex.live")
                assert alias.name.split(".")[0] not in forbidden_roots
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("apex.live")
            assert node.module.split(".")[0] not in forbidden_roots
            if node.module == "apex.trials":
                assert [a.name for a in node.names] == ["REGISTRY_TRIALS"]  # read-only use of the trial count
    writers = {"write_text", "write_bytes", "to_parquet", "to_csv", "to_json", "unlink", "rmtree", "remove", "mkdir", "touch", "rename"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert node.attr not in writers, f"module must be read-only, found .{node.attr}"
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "open":
            raise AssertionError("module must not open files directly")
    assert "HL_EDGE" not in src.replace("registered in HL_EDGE", "")


def test_pre_registered_constants_are_pinned():
    assert lab.COST_SIDE_BP == 6.5 and lab.ROUND_TRIP_TAKER_BP == 13.0 and lab.COST_STRESS_MULT == 2.0
    assert lab.TAKER_FEE_BP == 4.5 and lab.MAKER_FEE_BP == 1.5 and lab.SLIPPAGE_BP == 2.0
    assert lab.SHARPE_MIN == 0.75 and lab.MIN_TRADES == 30 and lab.CONTROL_DRAWS == 30
    assert lab.BUILD_END == pd.Timestamp("2023-12-31") and lab.OOS_START == pd.Timestamp("2024-01-01")
    assert lab.HOLDOUT_FROM == "2025-01-01" and lab.DEV_END < pd.Timestamp(lab.HOLDOUT_FROM)
    assert len(CIDS) == 5 and CIDS[0] == "CL01_TREND_X_REGIME_TURBULENCE" and CIDS[4] == "CL05_COUPLED_HRP_COMBINED_BOOK"
    assert REGISTRY_TRIALS == 320


# ---------------------------------------------------------------------------
# 2. Sealed paths, data-dir discovery, offline degradation
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("bad_sub", ["m1_oos", "y2026", "mainnet", "testnet", ".git"])
def test_sealed_and_forbidden_paths_fail_closed(tmp_path: Path, bad_sub: str):
    bad = tmp_path / bad_sub
    bad.mkdir()
    with pytest.raises(lab.CoupledLabInputError):
        lab.resolve_lab_data_dir(bad)
    with pytest.raises(lab.CoupledLabInputError):
        lab.build_coupled_alpha_lab_snapshot(data_dir=bad, now_ms=NOW_MS)
    with pytest.raises(lab.CoupledLabInputError):
        lab._read_pre_holdout(tmp_path, (bad_sub, "x.parquet"), lab._LoadCounter())
    with pytest.raises(lab.CoupledLabInputError):
        lab._read_pre_holdout(tmp_path, ("lab", bad_sub, "x.parquet"), lab._LoadCounter())


def test_forbidden_apex_data_dir_env_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    bad = tmp_path / "m1_oos"
    bad.mkdir()
    monkeypatch.setenv("APEX_DATA_DIR", str(bad))
    with pytest.raises(lab.CoupledLabInputError):
        lab.resolve_lab_data_dir(None)


def test_apex_data_dir_override_and_worktree_git_pointer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env_lake = tmp_path / "env_lake"
    env_lake.mkdir()
    monkeypatch.setenv("APEX_DATA_DIR", str(env_lake))
    assert lab.resolve_lab_data_dir(None) == env_lake
    monkeypatch.delenv("APEX_DATA_DIR")
    main = tmp_path / "main"
    (main / "data").mkdir(parents=True)
    (main / ".git" / "worktrees" / "wt").mkdir(parents=True)
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {(main / '.git' / 'worktrees' / 'wt').as_posix()}\n", encoding="utf-8")
    monkeypatch.setattr(lab, "_repo_root", lambda: wt)
    assert lab.resolve_lab_data_dir(None) == main / "data"  # discovered through the .git pointer


def test_missing_explicit_data_dir_degrades_offline_and_never_reads_main_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    assert lab.resolve_lab_data_dir(tmp_path / "does_not_exist") is None
    assert lab.resolve_lab_data_dir("") is None
    assert lab.resolve_lab_data_dir("   ") is None

    def _boom(*a: Any, **k: Any):
        raise AssertionError("a read was attempted although the explicit data_dir is missing")

    monkeypatch.setattr(lab, "_read_pre_holdout", _boom)
    monkeypatch.setattr(lab, "_repo_root", lambda: pytest.fail("main-checkout discovery must not run for an explicit dir"))
    doc = lab.build_coupled_alpha_lab_snapshot(data_dir=tmp_path / "does_not_exist", now_ms=NOW_MS)
    assert doc["data_origin"] == lab.ORIGIN_SYNTHETIC
    assert doc["evidence_grade"] == "SYNTHETIC_PLUMBING_ONLY"
    assert doc["pass_bar_cleared_count"] == 0
    assert lab.verify_coupled_alpha_lab_snapshot(doc)


def test_offline_only_ignores_a_valid_lake_and_env_override(clean_lake: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APEX_DATA_DIR", str(clean_lake))
    assert lab.resolve_lab_data_dir(None, offline_only=True) is None
    doc = lab.build_coupled_alpha_lab_snapshot(offline_only=True, now_ms=NOW_MS)
    assert doc["data_origin"] == lab.ORIGIN_SYNTHETIC


def test_empty_data_dir_without_the_universe_degrades_offline(tmp_path: Path):
    doc = lab.build_coupled_alpha_lab_snapshot(data_dir=tmp_path, now_ms=NOW_MS)
    assert doc["data_origin"] == lab.ORIGIN_SYNTHETIC


# ---------------------------------------------------------------------------
# 3. ZERO holdout leakage, proven with a poisoned lake
# ---------------------------------------------------------------------------
def test_poisoned_post_holdout_rows_cannot_change_a_single_byte_of_the_snapshot(clean_lake, poisoned_lake, clean_doc, poison_doc):
    assert clean_doc["data_origin"] == lab.ORIGIN_REAL and poison_doc["data_origin"] == lab.ORIGIN_REAL
    p_clean = lab.load_real_panel(clean_lake)
    p_poison = lab.load_real_panel(poisoned_lake)
    assert p_clean.load_report["rows_discarded_after_cutoff"] == 0
    assert p_poison.load_report["rows_discarded_after_cutoff"] > 0  # the poison really was on disk and really was dropped
    for name in lab._PANEL_FLOAT_FIELDS:
        assert np.array_equal(getattr(p_clean, name), getattr(p_poison, name), equal_nan=True), name
    assert p_poison.dates[-1] <= lab.DEV_END and str(p_poison.dates[-1].date()) == "2024-12-31"
    assert clean_doc == poison_doc
    assert clean_doc["snapshot_sha256"] == poison_doc["snapshot_sha256"]
    assert np.nanmax(p_poison.close) < 1e6 and np.nanmax(p_poison.qvol) < 1e12 and np.nanmax(p_poison.oi_usd) < 1e15
    assert np.nanmax(p_poison.funding) < 1.0 and np.nanmax(p_poison.depth5) < 1e12


def test_sealed_directories_are_never_opened(poisoned_lake: Path, monkeypatch: pytest.MonkeyPatch):
    seen: list[str] = []
    real = pd.read_parquet

    def _spy(path, *a, **k):
        seen.append(str(path))
        return real(path, *a, **k)

    monkeypatch.setattr(pd, "read_parquet", _spy)
    doc = lab.build_coupled_alpha_lab_snapshot(data_dir=poisoned_lake, now_ms=NOW_MS)
    assert seen, "the lake must have been read"
    lowered = [s.lower().replace("\\", "/") for s in seen]
    assert not any("/m1_oos/" in s or "/y2026/" in s or "junk.parquet" in s for s in lowered)
    sealed = [r for r in doc["data_provenance"]["domains"] if r["role"] == "SEALED_NEVER_OPENED"]
    assert {r["domain"] for r in sealed} == {"m1_oos", "lab_y2026"} and all(r["bytes_read"] == 0 for r in sealed)


def test_read_choke_point_drops_every_row_after_the_dev_end(tmp_path: Path):
    idx = pd.DatetimeIndex([pd.Timestamp(x) for x in ("2024-12-30", "2024-12-31 23:59:59", "2025-01-01", "2026-06-01")])
    pd.DataFrame({"close": [1.0, 2.0, 3.0, 4.0]}, index=idx).to_parquet(tmp_path / "x.parquet")
    counter = lab._LoadCounter()
    df = lab._read_pre_holdout(tmp_path, ("x.parquet",), counter)
    assert list(df["close"]) == [1.0, 2.0] and counter.rows_discarded_after_cutoff == 2
    assert df.index.max() <= lab.DEV_END


def test_panel_rows_past_the_dev_end_are_refused(syn_panel: lab.Panel):
    shifted = dataclasses.replace(syn_panel, dates=syn_panel.dates + pd.Timedelta(days=400))
    with pytest.raises(lab.CoupledLabInputError):
        lab.validate_panel(shifted)


# ---------------------------------------------------------------------------
# 4. Timing conventions: funding bucket, publication lag, flat start
# ---------------------------------------------------------------------------
def test_funding_buckets_follow_the_hl_entry_instant_convention(tmp_path: Path):
    d0 = pd.Timestamp("2024-03-10")
    idx = pd.DatetimeIndex([
        d0 - pd.Timedelta(days=1) + pd.Timedelta(hours=8, milliseconds=2),
        d0 - pd.Timedelta(days=1) + pd.Timedelta(hours=16, milliseconds=2),
        d0 + pd.Timedelta(milliseconds=6),              # 00:00 settlement of d0 belongs to the day it CLOSES (d0 - 1)
        d0 + pd.Timedelta(hours=8, milliseconds=2),
        d0 + pd.Timedelta(hours=16, milliseconds=2),
        d0 + pd.Timedelta(days=1, milliseconds=6),      # 00:00 of d0 + 1 belongs to d0
    ], name="calc_time")
    (tmp_path / "funding").mkdir()
    pd.DataFrame({"rate": [0.1, 0.2, 0.4, 0.8, 1.6, 3.2]}, index=idx).to_parquet(tmp_path / "funding" / "binance_AAAUSDT.parquet")
    s = lab._daily_funding(tmp_path, "AAA", lab._LoadCounter())
    assert math.isclose(float(s.loc[d0 - pd.Timedelta(days=1)]), 0.1 + 0.2 + 0.4)  # 08:00, 16:00 and the 00:00 that closes the day
    assert math.isclose(float(s.loc[d0]), 0.8 + 1.6 + 3.2)
    assert pd.isna(s.reindex([d0 + pd.Timedelta(days=1)]).iloc[0])  # partial day => unknown, never a guess


def test_snapshot_series_are_lagged_one_extra_day(clean_lake: Path):
    p = lab.load_real_panel(clean_lake)
    dep = pd.read_parquet(clean_lake / "depth" / "BTCUSDT.parquet")
    j = p.coins.index("BTC")
    stamp = pd.Timestamp("2024-03-01")
    assert stamp in dep.index
    row = int(p.dates.get_loc(stamp))
    assert math.isclose(float(p.depth5[row + 1, j]), float(dep.loc[stamp, "depth5"]))  # visible from the NEXT day, not the stamp day
    assert not math.isclose(float(p.depth5[row, j]), float(dep.loc[stamp, "depth5"]))
    first = dep.index[0]
    assert first == p.dates[0] and np.isnan(p.depth5[0, j])  # the very first snapshot is not usable on its own stamp day
    assert math.isclose(float(p.depth5[1, j]), float(dep.iloc[0]["depth5"]))
    oi = pd.read_parquet(clean_lake / "metrics" / "BTCUSDT_1h.parquet")["oi_usd"]
    day = pd.Timestamp("2024-05-02")
    last_obs = float(oi.loc[day: day + pd.Timedelta(hours=23)].iloc[-1])
    assert math.isclose(float(p.oi_usd[int(p.dates.get_loc(day)) + 1, j]), last_obs)


def test_sleeve_accounting_cost_funding_delay_and_flat_start(syn_panel: lab.Panel):
    d = lab.Derived(syn_panel)
    oos, t_len = syn_panel.oos_start, syn_panel.close.shape[0]
    j = 0
    w = np.zeros((t_len, syn_panel.close.shape[1]))
    w[oos + 10, j] = 1.0
    c = lab.COST_SIDE_BP * 1e-4
    run = lab.sleeve_run(w, d, "perp")
    exp = np.zeros(t_len - oos)
    exp[11] = d.ret0[oos + 11, j] - d.fund_acct[oos + 11, j] - c
    exp[12] = -c
    assert np.allclose(run["net"], exp, atol=1e-15) and run["trades"] == 1
    late = lab.sleeve_run(w, d, "perp", delay=1)
    exp_late = np.zeros(t_len - oos)
    exp_late[12] = d.ret0[oos + 12, j] - d.fund_acct[oos + 12, j] - c
    exp_late[13] = -c
    assert np.allclose(late["net"], exp_late, atol=1e-15)
    dbl = lab.sleeve_run(w, d, "perp", cost_mult=2.0)
    assert np.isclose(dbl["net"][12], -2.0 * c)
    carry = lab.sleeve_run(w, d, "carry")
    assert np.isclose(carry["net"][11], d.fund_carry[oos + 11, j] - 2.0 * c)  # two legs per side
    assert np.isclose(carry["net"][12], -2.0 * c)
    # a position decided before the window opens is NOT carried in: every sleeve starts flat at 2024-01-01
    w2 = np.zeros_like(w)
    w2[oos - 1, j] = 1.0
    first = lab.sleeve_run(w2, d, "perp")
    assert np.isclose(first["net"][0], d.ret0[oos, j] - d.fund_acct[oos, j] - c) and first["trades"] == 1
    with pytest.raises(lab.CoupledLabInputError):
        lab.sleeve_run(w, d, "spot")


def test_random_side_control_keeps_size_and_timing_and_is_seeded(syn_panel: lab.Panel):
    d = lab.Derived(syn_panel)
    w = lab.build_cl01_trend_regime(d)
    a, b, a2 = lab.random_side(w, 7), lab.random_side(w, 8), lab.random_side(w, 7)
    assert np.array_equal(np.abs(a), np.abs(w)) and np.array_equal(a, a2)
    assert not np.array_equal(a, b) and not np.array_equal(a, w)
    assert np.all((np.sign(a) == np.sign(w)) | (np.sign(a) == -np.sign(w)))


# ---------------------------------------------------------------------------
# 5. The five couplings: structure, honest comparison, pass-bar consistency
# ---------------------------------------------------------------------------
def test_all_five_couplings_are_evaluated_with_solo_comparison_and_stress(syn_doc: dict):
    assert syn_doc["couplings_evaluated"] == 5 and list(syn_doc["couplings"]) == list(CIDS)
    assert [r["coupling"] for r in syn_doc["comparison_table"]] == list(CIDS)
    for cid in CIDS:
        c = syn_doc["couplings"][cid]
        assert {"solo", "coupled", "delta", "stress", "random_side_control", "dsr", "gate", "pass_bar", "verdict", "honesty_flags"} <= set(c)
        assert {"cost_2x", "one_bar_late"} == set(c["stress"])
        assert c["random_side_control"]["draws"] == 30
        assert c["dsr"]["registry_trials"] == REGISTRY_TRIALS == 320 and c["dsr"]["trials_with_lab"] == 325
        assert set(c["pass_bar"]) == {"sharpe_ge_0_75", "trades_ge_30", "beats_solo_baseline", "positive_at_2x_cost",
                                      "positive_one_bar_late", "beats_random_side_control"}
        assert c["pass_bar_cleared"] is False  # synthetic data is plumbing, never evidence
        assert isinstance(c["coupled"]["trades"], int) and c["coupled"]["n_days"] == 366
        if c["coupled"]["ann_sharpe"] is not None and c["solo"]["ann_sharpe"] is not None:
            gap = Decimal(c["delta"]["ann_sharpe"]) - (Decimal(c["coupled"]["ann_sharpe"]) - Decimal(c["solo"]["ann_sharpe"]))
            assert abs(gap) <= Decimal("0.000002")
        assert c["verdict"] == "SYNTHETIC_PLUMBING_ONLY_NOT_EVIDENCE"
    assert syn_doc["promotion_claim"] == "NONE" and syn_doc["pass_bar_cleared_count"] == 0


def test_pass_bar_is_the_conjunction_of_its_six_checks_on_real_shaped_data(clean_doc: dict):
    assert clean_doc["data_origin"] == lab.ORIGIN_REAL
    n_cleared = 0
    for cid in CIDS:
        c = clean_doc["couplings"][cid]
        assert c["pass_bar_cleared"] == all(c["pass_bar"].values()) == (not c["failed_checks"])
        assert sorted(c["failed_checks"]) == sorted(k for k, v in c["pass_bar"].items() if not v)
        n_cleared += int(c["pass_bar_cleared"])
        if c["pass_bar_cleared"]:
            assert c["verdict"] == "DEV_OOS_BAR_CLEARED_CANDIDATE_ONLY"
        sh = c["coupled"]["ann_sharpe"]
        assert c["pass_bar"]["sharpe_ge_0_75"] == (sh is not None and Decimal(sh) >= Decimal("0.75"))
        assert c["pass_bar"]["trades_ge_30"] == (c["coupled"]["trades"] >= 30)
        assert c["pass_bar"]["beats_solo_baseline"] == (c["delta"]["ann_sharpe"] is not None and Decimal(c["delta"]["ann_sharpe"]) > 0)
        assert c["pass_bar"]["beats_random_side_control"] == (Decimal(c["random_side_control"]["p_value"]) <= Decimal("0.05"))
    assert clean_doc["pass_bar_cleared_count"] == n_cleared
    assert clean_doc["promotion_claim"] == "NONE" and clean_doc["constitutional"]["registry_files_modified"] is False


def test_pass_bar_logic_rejects_each_single_failure(syn_panel: lab.Panel):
    d = lab.Derived(syn_panel)
    oos, t_len = syn_panel.oos_start, syn_panel.close.shape[0]
    n_oos = t_len - oos
    rng = np.random.default_rng(3)
    good = rng.normal(0.004, 0.006, size=n_oos)
    run = lambda net, trades: {"net": net, "gross": np.ones(n_oos), "trades": trades, "turnover": 0.1}  # noqa: E731
    solo = run(rng.normal(0.0, 0.01, size=n_oos), 50)
    stress = run(good * 0.8, 60)
    draws = [-1.0] * 30
    base = lab._assemble_result(CIDS[0],solo, run(good, 60), stress, stress, draws, {"gate_binding_rate": 0.3}, extra={"kind": "perp"})
    assert base["failed_checks"] == [] and base["pass_bar_cleared"]
    few = lab._assemble_result(CIDS[0],solo, run(good, 29), stress, stress, draws, {"gate_binding_rate": 0.3}, extra={"kind": "perp"})
    assert few["failed_checks"] == ["trades_ge_30"]
    neg2x = lab._assemble_result(CIDS[0],solo, run(good, 60), run(-good, 60), stress, draws, {"gate_binding_rate": 0.3}, extra={"kind": "perp"})
    assert neg2x["failed_checks"] == ["positive_at_2x_cost"]
    neglate = lab._assemble_result(CIDS[0],solo, run(good, 60), stress, run(-good, 60), draws, {"gate_binding_rate": 0.3}, extra={"kind": "perp"})
    assert neglate["failed_checks"] == ["positive_one_bar_late"]
    luckless = lab._assemble_result(CIDS[0],solo, run(good, 60), stress, stress, [100.0] + [-1.0] * 29, {"gate_binding_rate": 0.3}, extra={"kind": "perp"})
    assert luckless["failed_checks"] == ["beats_random_side_control"]
    better_solo = lab._assemble_result(CIDS[0],run(good * 1.5 + 0.001, 50), run(good, 60), stress, stress, draws, {"gate_binding_rate": 0.3}, extra={"kind": "perp"})
    assert better_solo["failed_checks"] == ["beats_solo_baseline"]
    weak_net = good - 0.00395  # tiny positive mean, same volatility: annualised Sharpe far below 0.75
    assert 0.0 < lab.sharpe_of(weak_net) < 0.75
    weak = lab._assemble_result(CIDS[0],run(weak_net - 0.01, 50), run(weak_net, 60), run(weak_net, 60), run(weak_net, 60), draws, {"gate_binding_rate": 0.3}, extra={"kind": "perp"})
    assert weak["failed_checks"] == ["sharpe_ge_0_75"]
    inert = lab._assemble_result(CIDS[0],run(good, 60), run(good, 60), stress, stress, draws, {"gate_binding_rate": 0.0}, extra={"kind": "perp"})
    assert inert["gate_inert"] and "beats_solo_baseline" in inert["failed_checks"]  # identical to solo can never "beat" it


def test_coupling_ids_titles_and_solo_baselines_are_complete():
    assert set(lab.COUPLING_TITLES) == set(CIDS) == set(lab.SOLO_NAMES)
    assert lab.SOLO_NAMES[CIDS[0]] == lab.SOLO_NAMES[CIDS[1]] == "SP02_TREND_SOLO"


# ---------------------------------------------------------------------------
# 6. Causality: 5/5 prefix_sha256 proofs, 5/5 leaky negative controls, vacuity, detection power
# ---------------------------------------------------------------------------
def _assert_all_proofs(doc: dict) -> None:
    assert doc["causal_proofs_passed"] == 5 and doc["negative_controls_caught"] == 5
    per = doc["causality"]["per_coupling"]
    assert list(per) == list(CIDS)
    for cid in CIDS:
        pr = per[cid]
        assert pr["passed"] and pr["prefix_identical"] and pr["negative_control_detected"] and not pr["vacuous"]
        assert pr["prefix_sha256"] == pr["shuffled_prefix_sha256"] and len(pr["prefix_sha256"]) == 64
        assert pr["negative_control_base_sha256"] != pr["negative_control_mutated_sha256"]
        assert pr["active_prefix_rows"] > 0 and pr["prefix_entries"] > 0 and pr["prefix_rows"] < pr["total_rows"]
        assert pr["negative_control_kind"]


def test_five_of_five_causal_proofs_and_leaky_controls_on_synthetic(syn_doc: dict):
    _assert_all_proofs(syn_doc)


def test_five_of_five_causal_proofs_and_leaky_controls_on_the_real_layout_lake(clean_doc: dict):
    assert clean_doc["data_origin"] == lab.ORIGIN_REAL
    _assert_all_proofs(clean_doc)


def test_suffix_replacement_leaves_every_pre_cut_decision_bit_identical(syn_panel: lab.Panel):
    d0 = lab.Derived(syn_panel)
    b0 = lab.build_sleeves(d0)
    cut = syn_panel.oos_start + 200
    mutated = lab.mutate_panel_suffix(syn_panel, cut, 5)
    assert not np.array_equal(mutated.close[cut:], syn_panel.close[cut:])
    assert np.array_equal(mutated.close[:cut], syn_panel.close[:cut], equal_nan=True)
    b1 = lab.build_sleeves(lab.Derived(mutated))
    for key, w in b0.weights.items():
        assert np.array_equal(w[:cut], b1.weights[key][:cut]), f"{key} decision weights changed before the cut"
    assert np.array_equal(b0.meta_trace[:cut], b1.meta_trace[:cut], equal_nan=True)


def test_the_proof_actually_detects_a_lookahead_in_an_honest_path(syn_panel: lab.Panel, monkeypatch: pytest.MonkeyPatch):
    honest = lab.build_trend_solo

    def _peeking_trend(d: lab.Derived) -> np.ndarray:
        w = honest(d)
        cs = np.cumsum(d.ret0, axis=0)
        ahead = np.minimum(np.arange(cs.shape[0]) + 20, cs.shape[0] - 1)
        nxt = cs[ahead] - cs  # the NEXT 20 days' return decides today's side
        return np.abs(w) * np.where(nxt >= 0.0, 1.0, -1.0)

    monkeypatch.setattr(lab, "build_trend_solo", _peeking_trend)
    proof = lab.prove_coupled_causality(syn_panel)
    assert proof["proofs"][CIDS[0]]["prefix_identical"] is False
    assert proof["proofs"][CIDS[0]]["passed"] is False


def test_vacuous_zero_activity_proofs_fail():
    t_len = 500
    dates = pd.date_range("2023-01-01", periods=t_len, freq="D")
    n = 8
    flat = np.full((t_len, n), 100.0)
    nan = np.full((t_len, n), np.nan)
    panel = lab.Panel(  # no volume anywhere => empty liquidity universe => nothing can ever trade
        origin=lab.ORIGIN_SYNTHETIC, dates=dates, coins=tuple(f"C{i}" for i in range(n)), close=flat, high=flat.copy(), low=flat.copy(),
        qvol=nan.copy(), funding=nan.copy(), oi_usd=nan.copy(), depth1=nan.copy(), depth5=nan.copy(), skew5=nan.copy(),
        oos_start=int(dates.searchsorted(lab.OOS_START)), sources=("flat",), load_report={},
    )
    proof = lab.prove_coupled_causality(panel)
    for cid in CIDS:
        assert proof["proofs"][cid]["vacuous"] is True
        assert proof["proofs"][cid]["passed"] is False
    assert proof["proofs_passed"] == 0


# ---------------------------------------------------------------------------
# 7. Frozen build-window meta-labeler and CL05 allocator properties
# ---------------------------------------------------------------------------
def test_meta_labeler_is_fitted_on_the_build_window_only_and_frozen(syn_panel: lab.Panel):
    d0 = lab.Derived(syn_panel)
    oos = syn_panel.oos_start
    _, trace0, info0 = lab.build_cl02_meta_trend(d0)
    assert info0["trained"] and info0["n_train_events"] >= lab.META_MIN_TRAIN_EVENTS
    mutated = lab.mutate_panel_suffix(syn_panel, oos, 11)  # every dev-OOS row replaced
    _, trace1, info1 = lab.build_cl02_meta_trend(lab.Derived(mutated))
    assert info1["n_train_events"] == info0["n_train_events"]
    assert info1["train_base_rate"] == info0["train_base_rate"]  # identical training set => the model never saw dev-OOS
    assert not np.array_equal(trace0[oos:], trace1[oos:], equal_nan=True)  # but its dev-OOS predictions do respond to dev-OOS inputs
    _, trace_l, info_l = lab.build_cl02_meta_trend(d0, leaky=True)
    assert info_l["n_train_events"] > info0["n_train_events"]  # the deliberate leak trains on dev-OOS events


def test_meta_bet_size_is_clip_two_p_minus_one(syn_panel: lab.Panel, monkeypatch: pytest.MonkeyPatch):
    class _Stub:
        """Frozen-model stand-in that emits every probability from 0.20 to 0.95 so the whole clip range is exercised."""

        def fit(self, *a: Any, **k: Any) -> "_Stub":
            return self

        def predict_proba(self, x: np.ndarray) -> np.ndarray:
            return np.linspace(0.20, 0.95, len(x))

    monkeypatch.setattr(lab, "CausalMetaLabeler", lambda **k: _Stub())
    d = lab.Derived(syn_panel)
    w, trace, info = lab.build_cl02_meta_trend(d)
    side, unit, _ = lab._trend_book(d)
    rows, cols = np.nonzero(np.isfinite(trace))
    p = trace[rows, cols]
    expected = side[rows, cols] * np.clip(2.0 * p - 1.0, 0.0, 1.0) * unit[rows, cols]
    assert rows.size > 100 and np.allclose(w[rows, cols], expected, atol=1e-15)
    assert np.any(p < 0.5) and np.any(p > 0.5) and np.any(w[rows, cols] == 0.0) and np.any(w[rows, cols] != 0.0)
    assert info["oos_p_win_max"] > 0.9 and info["mean_bet"] > 0.0 and info["oos_share_p_win_ge_half"] > 0.0
    assert np.all(np.sign(w[rows, cols][w[rows, cols] != 0.0]) == side[rows, cols][w[rows, cols] != 0.0])


def test_causal_hrp_allocation_properties():
    rng = np.random.default_rng(5)
    r = rng.normal(0.0, 0.01, size=(150, 4)) + np.array([0.0, 0.001, 0.0, -0.0005])
    r[:, 1] *= 3.0
    names = ["CL01", "CL02", "CL03", "CL04"]
    a = lab.causal_hrp_allocation(r, names)
    assert np.allclose(a[: lab.HRP_WARMUP], 0.25) and np.allclose(a.sum(axis=1), 1.0)
    assert np.all(a[lab.HRP_WARMUP:] >= 0.05 - 1e-9) and np.all(a[lab.HRP_WARMUP:] <= 0.60 + 1e-9)
    r2 = r.copy()
    r2[90:] = rng.normal(0.0, 0.05, size=(60, 4))
    a2 = lab.causal_hrp_allocation(r2, names)
    assert np.array_equal(a[:91], a2[:91])  # row j uses returns < j only
    assert not np.array_equal(a[91:], a2[91:])
    with pytest.raises(lab.CoupledLabInputError):
        lab.causal_hrp_allocation(np.where(r > 1e9, r, np.nan), names)


# ---------------------------------------------------------------------------
# 8. Fail closed on NaN / Inf / empty / malformed inputs
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("field", ["close", "high", "low", "qvol", "funding", "oi_usd", "depth1", "depth5", "skew5"])
def test_inf_in_any_panel_array_fails_closed(syn_panel: lab.Panel, field: str):
    arr = getattr(syn_panel, field).copy()
    arr[10, 2] = np.inf
    with pytest.raises(lab.CoupledLabInputError):
        lab.validate_panel(dataclasses.replace(syn_panel, **{field: arr}))


def test_empty_all_nan_nonpositive_and_misshapen_panels_fail_closed(syn_panel: lab.Panel):
    with pytest.raises(lab.CoupledLabInputError):
        lab.validate_panel(dataclasses.replace(syn_panel, close=np.empty((0, 0))))
    with pytest.raises(lab.CoupledLabInputError):
        lab.validate_panel(dataclasses.replace(syn_panel, close=np.full_like(syn_panel.close, np.nan)))
    bad = syn_panel.close.copy()
    bad[5, 5] = -1.0
    with pytest.raises(lab.CoupledLabInputError):
        lab.validate_panel(dataclasses.replace(syn_panel, close=bad))
    with pytest.raises(lab.CoupledLabInputError):
        lab.validate_panel(dataclasses.replace(syn_panel, high=syn_panel.high[:, :-1]))
    gappy = pd.DatetimeIndex([syn_panel.dates[0] - pd.Timedelta(days=1)]).append(syn_panel.dates.delete(100))  # same length, one 2-day hole
    assert len(gappy) == len(syn_panel.dates)
    with pytest.raises(lab.CoupledLabInputError):
        lab.validate_panel(dataclasses.replace(syn_panel, dates=gappy))
    with pytest.raises(lab.CoupledLabInputError):
        lab.validate_panel(dataclasses.replace(syn_panel, oos_start=10))
    with pytest.raises(lab.CoupledLabInputError):
        lab.validate_panel("not a panel")  # type: ignore[arg-type]


def test_non_finite_returns_and_metrics_fail_closed():
    for bad in (np.array([0.01, np.nan, 0.02, 0.0, 0.01]), np.array([0.01, np.inf, 0.0, 0.0, 0.0]), np.array([])):
        with pytest.raises(lab.CoupledLabInputError):
            lab.sharpe_of(bad)
        with pytest.raises(lab.CoupledLabInputError):
            lab.deflated_sharpe(bad, 320)
        with pytest.raises(lab.CoupledLabInputError):
            lab.compute_metrics({"net": bad, "gross": np.ones(max(bad.size, 1)), "trades": 1, "turnover": 0.0})
    assert lab.sharpe_of(np.zeros(30)) is None  # zero variance is undefined, not a huge number
    assert lab.deflated_sharpe(np.array([0.01, 0.02, 0.0]), 320) is None


@pytest.mark.parametrize("bad_now", [-1, True, 1.5, "1"])
def test_invalid_now_ms_fails_closed(bad_now):
    with pytest.raises(ValueError):
        lab.build_coupled_alpha_lab_snapshot(offline_only=True, now_ms=bad_now)


def test_infinite_values_in_the_lake_fail_closed(tmp_path: Path):
    lake = _write_lake(tmp_path / "inf_lake", poison=False)
    f = lake / "funding" / "binance_BTCUSDT.parquet"
    df = pd.read_parquet(f)
    df.iloc[3, 0] = np.inf
    df.to_parquet(f)
    with pytest.raises(lab.CoupledLabInputError):
        lab.build_coupled_alpha_lab_snapshot(data_dir=lake, now_ms=NOW_MS)
    lake2 = _write_lake(tmp_path / "inf_lake2", poison=False)
    u = lake2 / "universe_ohlcv" / "ETHUSDT.parquet"
    df = pd.read_parquet(u)
    df.iloc[7, df.columns.get_loc("close")] = np.inf
    df.to_parquet(u)
    with pytest.raises(lab.CoupledLabInputError):
        lab.build_coupled_alpha_lab_snapshot(data_dir=lake2, now_ms=NOW_MS)


# ---------------------------------------------------------------------------
# 9. Wire: zero floats, viewer safety, SHA-256 seal, tamper rejection, determinism
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("fixture_name", ["syn_doc", "clean_doc"])
def test_wire_has_zero_raw_floats_and_round_trips_through_json(request: pytest.FixtureRequest, fixture_name: str):
    doc = request.getfixturevalue(fixture_name)
    assert not _has_raw_float(doc)
    text = json.dumps(doc, allow_nan=False)
    back = json.loads(text, parse_float=lambda s: (_ for _ in ()).throw(AssertionError(f"raw float {s} on the wire")))
    assert back == doc and lab.verify_coupled_alpha_lab_snapshot(back)
    assert doc["schema"] == "apex.coupled_alpha_discovery_lab.v1" and doc["wave"] == "44-D"
    assert doc["couplings_evaluated"] == 5 and doc["paper_shadow_only"] is True and doc["live_order_capable"] is False
    assert doc["execution_mode"] == "PAPER_SHADOW_ONLY" and doc["constitutional"]["sealed_holdouts_respected"] is True


def test_wire_is_viewer_safe(syn_doc: dict, clean_doc: dict):
    for doc in (syn_doc, clean_doc):
        raw = json.dumps(doc)
        lab._assert_viewer_safe(doc)
        assert not re.search(r"https?://|wss?://", raw, re.IGNORECASE)
        assert not re.search(r"[A-Za-z]:[\\/]", raw) and "\\\\" not in raw
        assert not re.search(r"/(?:Users|home|root|var|tmp|etc|opt|srv|mnt)/", raw)
        assert not re.search(r"\b0x[0-9a-fA-F]{40,64}\b", raw)
        assert "PRIVATE KEY" not in raw and "Bearer " not in raw and "apex-trading-system" not in raw
        assert doc["data_provenance"]["coins_in_panel"] >= lab.MIN_COINS
    leaky = copy.deepcopy(syn_doc)
    leaky["caveats"].append("see https://example.com/leak")
    with pytest.raises(ValueError):
        lab._assert_viewer_safe(leaky)
    pathy = copy.deepcopy(syn_doc)
    pathy["caveats"].append("read C:\\Users\\someone\\data")
    with pytest.raises(ValueError):
        lab._assert_viewer_safe(pathy)


def test_snapshot_is_deterministic_and_sealed(syn_doc: dict):
    again = lab.build_coupled_alpha_lab_snapshot(offline_only=True, now_ms=NOW_MS)
    assert again == syn_doc and again["snapshot_sha256"] == syn_doc["snapshot_sha256"]
    assert syn_doc["snapshot_sha256"] == lab.compute_snapshot_sha256(syn_doc) and len(syn_doc["snapshot_sha256"]) == 64
    other = lab.build_coupled_alpha_lab_snapshot(offline_only=True, now_ms=NOW_MS + 1000)
    assert other["snapshot_sha256"] != syn_doc["snapshot_sha256"]


def test_sha256_tamper_rejection(syn_doc: dict):
    assert lab.verify_coupled_alpha_lab_snapshot(syn_doc) is True

    def _mutate(fn):
        d = copy.deepcopy(syn_doc)
        fn(d)
        return d

    cid = CIDS[2]
    tampered = [
        _mutate(lambda d: d["couplings"][cid]["coupled"].__setitem__("ann_sharpe", "9.999999")),
        _mutate(lambda d: d["couplings"][cid]["pass_bar"].__setitem__("sharpe_ge_0_75", not d["couplings"][cid]["pass_bar"]["sharpe_ge_0_75"])),
        _mutate(lambda d: d.__setitem__("pass_bar_cleared_count", 5)),
        _mutate(lambda d: d.__setitem__("causal_proofs_passed", 0)),
        _mutate(lambda d: d["caveats"].append("extra")),
        _mutate(lambda d: d.__setitem__("snapshot_sha256", "0" * 64)),
        _mutate(lambda d: d.__setitem__("snapshot_sha256", d["snapshot_sha256"][:-1])),
        _mutate(lambda d: d.pop("snapshot_sha256")),
        _mutate(lambda d: d.__setitem__("schema", "apex.something_else.v1")),
        _mutate(lambda d: d.__setitem__("promotion_claim", "PROMOTE")),
        _mutate(lambda d: d.__setitem__("live_order_capable", True)),
        _mutate(lambda d: d.__setitem__("paper_shadow_only", False)),
        _mutate(lambda d: d.__setitem__("couplings_evaluated", 4)),
        _mutate(lambda d: d["comparison_table"][0].__setitem__("sharpe_delta", 1.5)),  # a raw float is refused outright
    ]
    for bad in tampered:
        assert lab.verify_coupled_alpha_lab_snapshot(bad) is False
    # re-sealing a tampered body with a fresh hash is still rejected when it breaks a constitutional flag
    resealed = copy.deepcopy(syn_doc)
    resealed["live_order_capable"] = True
    resealed["snapshot_sha256"] = lab.compute_snapshot_sha256(resealed)
    assert lab.verify_coupled_alpha_lab_snapshot(resealed) is False
    assert lab.verify_coupled_alpha_lab_snapshot({}) is False and lab.verify_coupled_alpha_lab_snapshot(None) is False  # type: ignore[arg-type]
    assert lab.verify_coupled_alpha_lab_snapshot("not a doc") is False  # type: ignore[arg-type]


def test_provenance_marks_sealed_and_unused_domains_honestly(clean_doc: dict):
    rows = {r["domain"]: r for r in clean_doc["data_provenance"]["domains"]}
    assert rows["m1_oos"]["role"] == "SEALED_NEVER_OPENED" and rows["lab_y2026"]["role"] == "SEALED_NEVER_OPENED"
    assert rows["universe_ohlcv"]["role"].startswith("USED")
    for unused in ("h1_fresh", "m1"):
        assert rows[unused]["role"] in ("NOT_AVAILABLE",) or rows[unused]["role"].startswith("ON_DISK_NOT_USED")
        assert rows[unused].get("bytes_read", 0) == 0
    assert clean_doc["data_provenance"]["last_date"] == "2024-12-31" and clean_doc["data_provenance"]["first_date"] <= "2023-01-01"
    assert clean_doc["pre_registration"]["registered_before_first_run"] is True
    assert clean_doc["pre_registration"]["parameters_tuned_on_dev_oos"] is False
    assert clean_doc["pre_registration"]["windows"]["holdout_from_never_read"] == "2025-01-01"
    assert len(clean_doc["caveats"]) >= 6


# ---------------------------------------------------------------------------
# 10. Honest real-data pre-holdout smoke (skipped cleanly when the lake is absent)
# ---------------------------------------------------------------------------
def test_real_data_lake_pre_holdout_smoke():
    base = lab.resolve_lab_data_dir(None)
    if base is None or not (base / "universe_ohlcv").is_dir():
        pytest.skip("no local data/ lake in this checkout")
    doc = lab.build_coupled_alpha_lab_snapshot(now_ms=NOW_MS)
    if doc["data_origin"] != lab.ORIGIN_REAL:
        pytest.skip("local lake lacks the domains the lab needs")
    assert lab.verify_coupled_alpha_lab_snapshot(doc)
    prov = doc["data_provenance"]
    assert prov["last_date"] <= "2024-12-31" and prov["dev_oos_rows"] == 366 and prov["build_rows"] >= 365
    assert prov["coins_in_panel"] >= 100 and "depth" in prov["sources_loaded"] and "universe_ohlcv" in prov["sources_loaded"]
    assert doc["couplings_evaluated"] == 5 and doc["promotion_claim"] == "NONE"
    _assert_all_proofs(doc)
    assert doc["evidence_grade"] == "REAL_DATA_DEV_OOS_ONE_LOOK"
    assert doc["pass_bar_cleared_count"] == sum(1 for c in doc["couplings"].values() if c["pass_bar_cleared"])
    for row in doc["comparison_table"]:
        assert row["coupling"] in CIDS and row["verdict"] != "SYNTHETIC_PLUMBING_ONLY_NOT_EVIDENCE"
    for cid in CIDS:
        c = doc["couplings"][cid]
        assert c["dsr"]["registry_trials"] == REGISTRY_TRIALS
        assert 0 <= c["coupled"]["trades"] and c["coupled"]["n_days"] == 366
    assert not _has_raw_float(doc)

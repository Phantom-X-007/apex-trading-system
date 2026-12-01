"""Wave 45-B verification suite: P02 1h Intraday Grid Lab & P14 Hyperliquid Maker Residual Book.

Offline-safe for CI (runs deterministically without the local 15 GB ``data/`` lake) AND validates
against the real local pre-holdout lake when present on disk (skipping cleanly when absent; real
performance values are never pinned).

Covers:
  1. Constitutional posture (``PAPER_SHADOW_ONLY=True``, ``LIVE_ORDER_CAPABLE=False``,
     ``PROMOTION_CLAIM="NONE"``), zero ``apex.live`` / network / signing imports, read-only
     ``REGISTRY_TRIALS``, safe ``--out`` path guard.
  2. Wire schema, exact ``Decimal`` strings (zero raw floats), viewer safety (no URLs, ``0x``
     addresses, or OS host paths), determinism, and SHA-256 tamper detection.
  3. Locked post-holdout (``>= 2025-01-01``) poison invariance proven across BOTH P02 layouts
     (``archive/futures_um`` monthly zips + ``funding`` AND ``h1_fresh`` parquets) and P14's
     ``hl/d1`` + ``hl/stats`` layout.
  4. Sealed/forbidden path refusal (``m1_oos``, ``y2026``, ``mainnet``, ``testnet``, ``.git``),
     missing-``data_dir`` offline degradation without falling back to the main checkout, and
     fail-closed validation on ``Inf`` / non-positive prices / post-holdout rows.
  5. Causal ``prefix_sha256`` invariance proofs (3/3 families each) AND deliberate leaky negative
     controls caught (3/3 each).
  6. Execution realism & monotonicity: non-crossed ALO passive limits fill 0%, shallow strict
     crosses fill 50%, deep crosses fill 100%; higher cost degrades net return; VIP 0 bp beats
     base 1.5 bp; wider passive offset lowers fill rate; P14 HL universe screener rejects
     spot indices, builder markets, spot pairs and CEX-only decoys; P14 weights are dollar-neutral.
  7. Optional real-lake verification on this PC (skips cleanly in CI).
"""
from __future__ import annotations

import ast
import copy
import io
import json
import math
import re
import zipfile
from pathlib import Path
from typing import Any, Mapping

import numpy as np
import pandas as pd
import pytest

from apex import p02_intraday_1h_grid_lab as p02
from apex import p14_hl_maker_residual_book as p14
from apex.trials import REGISTRY_TRIALS

ROOT = Path(__file__).resolve().parents[1]
NOW_MS = 1_700_000_000_000

_URL_RE = re.compile(r"(?:https?|wss?|ftp)://", re.IGNORECASE)
_EVM_RE = re.compile(r"\b0x[0-9a-fA-F]{40}\b")
_WIN_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_])[A-Za-z]:(?:\\\\|\\|/)[^\s"'<>|]+""")
_UNIX_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_/])/(?:Users|home|root|var|tmp|etc|opt|srv|mnt)/[^\s"'<>|]+""")


def _has_raw_float(obj: Any) -> bool:
    if isinstance(obj, float):
        return True
    if isinstance(obj, Mapping):
        return any(_has_raw_float(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_has_raw_float(v) for v in obj)
    return False


# ---------------------------------------------------------------------------
# Deterministic mini-lakes in real on-disk layouts (clean and post-2024 poisoned)
# ---------------------------------------------------------------------------
_MINI_P02_COINS = ("BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "ADA", "AVAX", "LINK", "DOT")
_MINI_P14_COINS = (
    "BTC", "ETH", "SOL", "AVAX", "ARB", "OP", "SUI", "DOGE",
    "LINK", "AAVE", "UNI", "LDO", "ADA", "DOT", "LTC", "NEAR",
)


def _write_p02_archive_lake(root: Path, *, poison: bool) -> Path:
    """Create a mini archive/futures_um + funding lake spanning 2024-09 .. 2024-12 (plus 2025 poison)."""
    rng = np.random.default_rng(45020)
    times = pd.date_range("2024-09-01 00:00:00", "2024-12-31 23:00:00", freq="h")
    t_len, n = len(times), len(_MINI_P02_COINS)
    mkt = rng.normal(0.0, 0.005, size=t_len)
    ret = mkt[:, None] + rng.normal(0.0, 0.006, size=(t_len, n))
    close = 100.0 * np.exp(np.cumsum(ret, axis=0))
    open_px = np.vstack([close[:1], close[:-1]])
    sp = np.abs(rng.normal(0.003, 0.002, size=(t_len, n)))
    high = np.maximum(open_px, close) * (1.0 + sp)
    low = np.minimum(open_px, close) * np.maximum(1.0 - sp, 0.5)
    qvol = np.exp(rng.normal(math.log(2e7), 0.5, size=(t_len, n)))
    fund_rates = rng.normal(0.000015, 0.00002, size=(t_len, n))

    post_times = pd.date_range("2025-01-01 00:00:00", "2025-01-15 23:00:00", freq="h")
    prng = np.random.default_rng(9991)

    for j, coin in enumerate(_MINI_P02_COINS):
        sym = f"{coin}USDT"
        h1_dir = root / "archive" / "futures_um" / sym / "1h"
        h1_dir.mkdir(parents=True, exist_ok=True)
        df_coin = pd.DataFrame(
            {
                "open_time": (times.astype("int64") // 10**6),
                "open": open_px[:, j],
                "high": high[:, j],
                "low": low[:, j],
                "close": close[:, j],
                "volume": qvol[:, j] / close[:, j],
                "close_time": (times.astype("int64") // 10**6) + 3_599_999,
                "quote_volume": qvol[:, j],
                "count": 500,
                "taker_buy_volume": qvol[:, j] / close[:, j] * 0.5,
                "taker_buy_quote_volume": qvol[:, j] * 0.5,
                "ignore": 0,
            }
        )
        for ym in ("2024-09", "2024-10", "2024-11", "2024-12"):
            mask = times.strftime("%Y-%m") == ym
            part = df_coin.loc[mask].copy()
            if poison and ym == "2024-12":
                # Append poisoned 2025 rows directly INSIDE the 2024-12 archive!
                bad = pd.DataFrame(
                    {
                        "open_time": (post_times.astype("int64") // 10**6),
                        "open": 1e9,
                        "high": 2e9,
                        "low": 5e8,
                        "close": prng.uniform(5e8, 1.5e9, size=len(post_times)),
                        "volume": 1e10,
                        "close_time": (post_times.astype("int64") // 10**6) + 3_599_999,
                        "quote_volume": 1e18,
                        "count": 1,
                        "taker_buy_volume": 1.0,
                        "taker_buy_quote_volume": 1.0,
                        "ignore": 0,
                    }
                )
                part = pd.concat([part, bad], ignore_index=True)
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr(f"{sym}-1h-{ym}.csv", part.to_csv(index=False))
            (h1_dir / f"{sym}-1h-{ym}.zip").write_bytes(buf.getvalue())

        if poison:
            # Also drop an unreadable/corrupt 2025-01 zip that MUST NEVER be opened!
            (h1_dir / f"{sym}-1h-2025-01.zip").write_bytes(b"corrupt post-holdout zip: opening would raise")

        fdir = root / "funding"
        fdir.mkdir(parents=True, exist_ok=True)
        # Settlement timestamp is bar close = times + 1h
        f_idx = times + pd.Timedelta(hours=1)
        fdf = pd.DataFrame({"rate": fund_rates[:, j]}, index=f_idx)
        if poison:
            bad_f = pd.DataFrame({"rate": 5.0}, index=post_times + pd.Timedelta(hours=1))
            fdf = pd.concat([fdf, bad_f])
        fdf.to_parquet(fdir / f"hyperliquid_{coin}.parquet")

    if poison:
        # Brand-new 2025-only coin (like HYPE) + corrupt sealed directories
        hype_dir = root / "archive" / "futures_um" / "HYPEUSDT" / "1h"
        hype_dir.mkdir(parents=True, exist_ok=True)
        (hype_dir / "HYPEUSDT-1h-2025-05.zip").write_bytes(b"not a zip")
        for sealed in (root / "m1_oos", root / "lab" / "y2026"):
            sealed.mkdir(parents=True, exist_ok=True)
            (sealed / "SEALED.parquet").write_bytes(b"corrupt sealed file")
    return root


def _write_p02_h1_fresh_lake(root: Path, *, poison: bool) -> Path:
    rng = np.random.default_rng(45021)
    times = pd.date_range("2024-09-01 00:00:00", "2024-12-31 23:00:00", freq="h")
    post_times = pd.date_range("2025-01-01 00:00:00", "2025-01-10 23:00:00", freq="h")
    t_len, n = len(times), len(_MINI_P02_COINS)
    ret = rng.normal(0.0, 0.007, size=(t_len, n))
    close = 50.0 * np.exp(np.cumsum(ret, axis=0))
    open_px = np.vstack([close[:1], close[:-1]])
    sp = np.abs(rng.normal(0.003, 0.002, size=(t_len, n)))
    high = np.maximum(open_px, close) * (1.0 + sp)
    low = np.minimum(open_px, close) * np.maximum(1.0 - sp, 0.5)
    h1_dir = root / "h1_fresh"
    h1_dir.mkdir(parents=True, exist_ok=True)
    for j, coin in enumerate(_MINI_P02_COINS):
        df = pd.DataFrame(
            {"open": open_px[:, j], "high": high[:, j], "low": low[:, j], "close": close[:, j]},
            index=times,
        )
        if poison:
            bad = pd.DataFrame({"open": 1e9, "high": 2e9, "low": 5e8, "close": 1.2e9}, index=post_times)
            df = pd.concat([df, bad])
        df.to_parquet(h1_dir / f"{coin}.parquet")
    return root


def _write_p14_hl_lake(root: Path, *, poison: bool) -> Path:
    """Create a mini Hyperliquid-native hl/d1 + hl/stats lake (clean and post-2024 poisoned)."""
    rng = np.random.default_rng(45140)
    dates = pd.date_range("2024-05-01", "2024-12-31", freq="D")
    post = pd.date_range("2025-01-01", "2025-02-15", freq="D")
    t_len, n = len(dates), len(_MINI_P14_COINS)
    mkt = rng.normal(0.001, 0.024, size=t_len)
    f2 = rng.normal(0.0, 0.015, size=t_len)
    b1 = rng.uniform(0.8, 1.3, size=n)
    b2 = rng.normal(0.0, 0.5, size=n)
    ret = mkt[:, None] * b1[None, :] + f2[:, None] * b2[None, :] + rng.normal(0.0, 0.022, size=(t_len, n))
    close = 40.0 * np.exp(np.cumsum(ret, axis=0))
    open_px = np.vstack([close[:1], close[:-1]])
    sp = np.abs(rng.normal(0.02, 0.01, size=(t_len, n)))
    high = np.maximum(open_px, close) * (1.0 + sp)
    low = np.minimum(open_px, close) * np.maximum(1.0 - sp, 0.5)
    uvol = np.exp(rng.normal(math.log(5e7), 0.7, size=(t_len, n)))
    ann_fund = rng.normal(0.11, 0.10, size=(t_len, n))

    d1_dir = root / "hl" / "d1"
    st_dir = root / "hl" / "stats"
    d1_dir.mkdir(parents=True, exist_ok=True)
    st_dir.mkdir(parents=True, exist_ok=True)

    vol_rows = []
    fund_rows = []
    for j, coin in enumerate(_MINI_P14_COINS):
        df = pd.DataFrame(
            {"o": open_px[:, j], "h": high[:, j], "l": low[:, j], "c": close[:, j], "v": uvol[:, j] / close[:, j]},
            index=dates,
        )
        if poison:
            bad = pd.DataFrame({"o": 1e9, "h": 2e9, "l": 5e8, "c": 1.3e9, "v": 1e9}, index=post)
            df = pd.concat([df, bad])
        df.to_parquet(d1_dir / f"{coin}.parquet")
        for i, dt in enumerate(dates):
            vol_rows.append({"time": dt.strftime("%Y-%m-%dT00:00:00"), "coin": coin, "daily_usd_volume": float(uvol[i, j])})
            fund_rows.append({"time": dt.strftime("%Y-%m-%dT00:00:00"), "coin": coin, "sum_funding": float(ann_fund[i, j])})
        if poison:
            for dt in post:
                vol_rows.append({"time": dt.strftime("%Y-%m-%dT00:00:00"), "coin": coin, "daily_usd_volume": 1e15})
                fund_rows.append({"time": dt.strftime("%Y-%m-%dT00:00:00"), "coin": coin, "sum_funding": 500.0})

    # Always include non-core spot-index file @107 to verify exclusion (identical across clean/poison)
    pd.DataFrame({"o": [1.0], "h": [1.1], "l": [0.9], "c": [1.0], "v": [10.0]}, index=[dates[0]]).to_parquet(
        d1_dir / "@107.parquet"
    )
    if poison:
        # Brand-new 2025-only coin must not enter pre-holdout panel or change snapshot_sha256!
        pd.DataFrame({"o": 20.0, "h": 25.0, "l": 18.0, "c": 22.0, "v": 1e7}, index=post).to_parquet(
            d1_dir / "NEW2025.parquet"
        )
        for dt in post:
            vol_rows.append({"time": dt.strftime("%Y-%m-%dT00:00:00"), "coin": "NEW2025", "daily_usd_volume": 1e9})
            fund_rows.append({"time": dt.strftime("%Y-%m-%dT00:00:00"), "coin": "NEW2025", "sum_funding": 2.0})
        for sealed in (root / "m1_oos", root / "lab" / "y2026"):
            sealed.mkdir(parents=True, exist_ok=True)
            (sealed / "SEALED.parquet").write_bytes(b"corrupt sealed file")

    pd.DataFrame(vol_rows).to_parquet(st_dir / "daily_usd_volume_by_coin.parquet")
    pd.DataFrame(fund_rows).to_parquet(st_dir / "funding_rate.parquet")
    return root


# ---------------------------------------------------------------------------
# Module-scoped cached synthetic snapshots for fast tests
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def p02_syn_doc() -> dict:
    return p02.build_p02_intraday_1h_grid_snapshot(offline_only=True, now_ms=NOW_MS)


@pytest.fixture(scope="module")
def p14_syn_doc() -> dict:
    return p14.build_p14_hl_maker_residual_snapshot(offline_only=True, now_ms=NOW_MS)


# ---------------------------------------------------------------------------
# 1. Constitutional flags, AST isolation, zero live/network imports
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("mod", "rel_path"),
    [
        (p02, "apex/p02_intraday_1h_grid_lab.py"),
        (p14, "apex/p14_hl_maker_residual_book.py"),
    ],
)
def test_constitutional_flags_and_zero_live_or_network_imports(mod: Any, rel_path: str):
    assert mod.PAPER_SHADOW_ONLY is True
    assert mod.LIVE_ORDER_CAPABLE is False
    assert mod.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert mod.PROMOTION_CLAIM == "NONE"
    assert mod.HOLDOUT_FROM == "2025-01-01"
    assert mod.DEV_END < pd.Timestamp(mod.HOLDOUT_FROM)
    assert REGISTRY_TRIALS == 320

    src = (ROOT / rel_path).read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden = {
        "ccxt", "web3", "eth_account", "hyperliquid", "solana", "solders",
        "requests", "urllib", "socket", "subprocess", "http", "aiohttp", "websockets",
    }
    saw_trials_import = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("apex.live")
                assert alias.name.split(".")[0] not in forbidden
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("apex.live")
            assert node.module.split(".")[0] not in forbidden
            if node.module == "apex.trials":
                assert [a.name for a in node.names] == ["REGISTRY_TRIALS"]
                saw_trials_import = True
    assert saw_trials_import, f"{rel_path} must read REGISTRY_TRIALS from apex.trials"


@pytest.mark.parametrize("bad_out", ["state/mainnet/x.json", "state/testnet/x.json", "docs/HL_EDGE.md", "apex/trials.py", "docs/pending/x.md", "../escape.json"])
def test_cli_out_guard_refuses_protected_paths(bad_out: str):
    with pytest.raises(p02.P02LabInputError):
        p02._safe_write_out(bad_out, {"ok": True})
    with pytest.raises(p14.P14LabInputError):
        p14._safe_write_out(bad_out, {"ok": True})


# ---------------------------------------------------------------------------
# 2. Schema, zero raw floats, viewer safety, SHA-256 sealing & tamper detection
# ---------------------------------------------------------------------------
def test_p02_snapshot_schema_zero_floats_viewer_safe_and_tamper_rejected(p02_syn_doc: dict):
    assert p02.verify_p02_snapshot(p02_syn_doc) is True
    assert p02_syn_doc["schema"] == p02.SCHEMA
    assert p02_syn_doc["pillar_id"] == "P02"
    assert p02_syn_doc["paper_shadow_only"] is True
    assert p02_syn_doc["live_order_capable"] is False
    assert p02_syn_doc["promotion_claim"] == "NONE"
    assert p02_syn_doc["data_origin"] == p02.ORIGIN_SYNTHETIC
    assert p02_syn_doc["overall_verdict"] == p02.VERDICT_SYNTHETIC
    assert p02_syn_doc["survivors_count"] == 0
    assert p02_syn_doc["grid_size"] == 8
    assert set(p02_syn_doc["strategies"]) == set(p02.GRID_IDS)
    assert not _has_raw_float(p02_syn_doc)

    raw = json.dumps(p02_syn_doc, sort_keys=True)
    assert not _URL_RE.search(raw)
    assert not _EVM_RE.search(raw)
    assert not _WIN_PATH_RE.search(raw)
    assert not _UNIX_PATH_RE.search(raw)

    # Determinism check
    doc2 = p02.build_p02_intraday_1h_grid_snapshot(offline_only=True, now_ms=NOW_MS)
    assert doc2 == p02_syn_doc

    # Tamper checks
    t1 = copy.deepcopy(p02_syn_doc)
    t1["survivors_count"] = 1
    assert p02.verify_p02_snapshot(t1) is False

    t2 = copy.deepcopy(p02_syn_doc)
    t2["strategies"]["P02_MOM_24H"]["metrics_1x"]["ann_sharpe"] = 9.99  # raw float
    assert p02.verify_p02_snapshot(t2) is False

    t3 = copy.deepcopy(p02_syn_doc)
    t3["live_order_capable"] = True
    t3["snapshot_sha256"] = p02.compute_snapshot_sha256(t3)
    assert p02.verify_p02_snapshot(t3) is False


def test_p14_snapshot_schema_zero_floats_viewer_safe_and_tamper_rejected(p14_syn_doc: dict):
    assert p14.verify_p14_snapshot(p14_syn_doc) is True
    assert p14_syn_doc["schema"] == p14.SCHEMA
    assert p14_syn_doc["pillar_id"] == "P14"
    assert p14_syn_doc["paper_shadow_only"] is True
    assert p14_syn_doc["live_order_capable"] is False
    assert p14_syn_doc["promotion_claim"] == "NONE"
    assert p14_syn_doc["data_origin"] == p14.ORIGIN_SYNTHETIC
    assert p14_syn_doc["overall_verdict"] == p14.VERDICT_SYNTHETIC
    assert p14_syn_doc["survivors_count"] == 0
    assert p14_syn_doc["grid_size"] == 6
    assert set(p14_syn_doc["strategies"]) == set(p14.GRID_IDS)
    assert not _has_raw_float(p14_syn_doc)

    raw = json.dumps(p14_syn_doc, sort_keys=True)
    assert not _URL_RE.search(raw)
    assert not _EVM_RE.search(raw)
    assert not _WIN_PATH_RE.search(raw)
    assert not _UNIX_PATH_RE.search(raw)

    # VIP 0 bp sensitivity AND taker reference are both present on every strategy
    for sid in p14.GRID_IDS:
        st = p14_syn_doc["strategies"][sid]
        assert st["maker_vip_0_0bp"]["maker_fee_bp"] == "0"
        assert "ann_sharpe" in st["maker_vip_0_0bp"]
        assert "ann_sharpe" in st["taker_reference"]
        assert "fill_rate" in st["alo_execution_diagnostics"]

    # Determinism check
    doc2 = p14.build_p14_hl_maker_residual_snapshot(offline_only=True, now_ms=NOW_MS)
    assert doc2 == p14_syn_doc

    # Tamper checks
    t1 = copy.deepcopy(p14_syn_doc)
    t1["overall_verdict"] = p14.VERDICT_PASS
    assert p14.verify_p14_snapshot(t1) is False

    t2 = copy.deepcopy(p14_syn_doc)
    t2["strategies"]["P14_PCA2_RES_MR_3D"]["maker_base_1_5bp"]["ann_sharpe"] = 3.14
    assert p14.verify_p14_snapshot(t2) is False


# ---------------------------------------------------------------------------
# 3. Sealed/forbidden paths, missing data_dir degradation & fail-closed checks
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("bad_sub", ["m1_oos", "y2026", "y2026_ext", "mainnet", "testnet", ".git"])
def test_sealed_and_forbidden_paths_fail_closed(tmp_path: Path, bad_sub: str):
    bad = tmp_path / bad_sub
    bad.mkdir()
    with pytest.raises(p02.P02LabInputError):
        p02.resolve_p02_data_dir(bad)
    with pytest.raises(p02.P02LabInputError):
        p02.build_p02_intraday_1h_grid_snapshot(data_dir=bad, now_ms=NOW_MS)
    with pytest.raises(p14.P14LabInputError):
        p14.resolve_p14_data_dir(bad)
    with pytest.raises(p14.P14LabInputError):
        p14.build_p14_hl_maker_residual_snapshot(data_dir=bad, now_ms=NOW_MS)


def test_missing_explicit_data_dir_degrades_offline_never_main_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    missing = tmp_path / "does_not_exist"
    monkeypatch.setattr(p02, "_repo_root", lambda: pytest.fail("must not probe repo root for explicit data_dir"))
    monkeypatch.setattr(p14, "_repo_root", lambda: pytest.fail("must not probe repo root for explicit data_dir"))

    assert p02.resolve_p02_data_dir(missing) is None
    assert p02.resolve_p02_data_dir("") is None
    assert p14.resolve_p14_data_dir(missing) is None
    assert p14.resolve_p14_data_dir("   ") is None

    d2 = p02.build_p02_intraday_1h_grid_snapshot(data_dir=missing, now_ms=NOW_MS)
    d14 = p14.build_p14_hl_maker_residual_snapshot(data_dir=missing, now_ms=NOW_MS)
    assert d2["data_origin"] == p02.ORIGIN_SYNTHETIC and p02.verify_p02_snapshot(d2)
    assert d14["data_origin"] == p14.ORIGIN_SYNTHETIC and p14.verify_p14_snapshot(d14)


def test_fail_closed_validation_rejects_inf_and_post_holdout():
    panel2 = p02.synthetic_hourly_panel()
    bad_c = panel2.close.copy()
    bad_c[10, 0] = np.inf
    with pytest.raises(p02.P02LabInputError):
        p02.validate_hourly_panel(p02.HourlyPanel(
            origin=panel2.origin, times=panel2.times, coins=panel2.coins,
            open=panel2.open, high=panel2.high, low=panel2.low, close=bad_c,
            qvol=panel2.qvol, funding=panel2.funding, funding_observed_mask=panel2.funding_observed_mask,
            sources=panel2.sources, layout=panel2.layout,
            coins_with_real_funding=panel2.coins_with_real_funding, coins_with_hl_funding=panel2.coins_with_hl_funding,
        ))

    shifted_times = panel2.times + pd.Timedelta(days=10)
    with pytest.raises(p02.P02LabInputError):
        p02.validate_hourly_panel(p02.HourlyPanel(
            origin=panel2.origin, times=shifted_times, coins=panel2.coins,
            open=panel2.open, high=panel2.high, low=panel2.low, close=panel2.close,
            qvol=panel2.qvol, funding=panel2.funding, funding_observed_mask=panel2.funding_observed_mask,
            sources=panel2.sources, layout=panel2.layout,
            coins_with_real_funding=panel2.coins_with_real_funding, coins_with_hl_funding=panel2.coins_with_hl_funding,
        ))

    panel14 = p14.synthetic_hl_panel()
    bad_c14 = panel14.close.copy()
    bad_c14[5, 0] = -1.0
    with pytest.raises(p14.P14LabInputError):
        p14.validate_hl_panel(p14.HLDailyPanel(
            origin=panel14.origin, dates=panel14.dates, coins=panel14.coins,
            open=panel14.open, high=panel14.high, low=panel14.low, close=bad_c14,
            usd_vol=panel14.usd_vol, funding=panel14.funding, sources=panel14.sources,
            hl_universe_count=panel14.hl_universe_count, rejected_non_core_files=0,
        ))


# ---------------------------------------------------------------------------
# 4. Causal prefix_sha256 proofs + deliberate leaky negative controls
# ---------------------------------------------------------------------------
def test_p02_causal_proofs_pass_and_leaky_controls_caught(p02_syn_doc: dict):
    caus = p02_syn_doc["causality"]
    assert caus["families_tested"] == 3
    assert caus["proofs_passed"] == 3
    assert caus["negative_controls_caught"] == 3
    for fam in p02.FAMILIES:
        pf = caus["per_family"][fam]
        assert pf["passed"] is True
        assert pf["prefix_identical"] is True
        assert pf["vacuous"] is False
        assert pf["prefix_sha256"] == pf["mutated_prefix_sha256"]
        assert pf["negative_control_detected"] is True
        assert pf["negative_control_base_sha256"] != pf["negative_control_mutated_sha256"]


def test_p14_causal_proofs_pass_and_leaky_controls_caught(p14_syn_doc: dict):
    caus = p14_syn_doc["causality"]
    assert caus["families_tested"] == 3
    assert caus["proofs_passed"] == 3
    assert caus["negative_controls_caught"] == 3
    for fam in p14.PROOF_FAMILIES:
        pf = caus["per_family"][fam]
        assert pf["passed"] is True
        assert pf["prefix_identical"] is True
        assert pf["vacuous"] is False
        assert pf["prefix_sha256"] == pf["mutated_prefix_sha256"]
        assert pf["negative_control_detected"] is True
        assert pf["negative_control_base_sha256"] != pf["negative_control_mutated_sha256"]


# ---------------------------------------------------------------------------
# 5. Post-holdout (>= 2025-01-01) poison invariance proofs (byte-identical!)
# ---------------------------------------------------------------------------
def test_p02_post_holdout_poison_invariance_archive_layout(tmp_path: Path):
    clean_dir = _write_p02_archive_lake(tmp_path / "p02_clean", poison=False)
    poison_dir = _write_p02_archive_lake(tmp_path / "p02_poison", poison=True)
    clean_doc = p02.build_p02_intraday_1h_grid_snapshot(data_dir=clean_dir, now_ms=NOW_MS)
    poison_doc = p02.build_p02_intraday_1h_grid_snapshot(data_dir=poison_dir, now_ms=NOW_MS)

    assert clean_doc["data_origin"] == p02.ORIGIN_REAL
    assert clean_doc["data_provenance"]["layout"] == "archive/futures_um"
    assert clean_doc["data_provenance"]["last_bar_utc"].startswith("2024-12-31")
    assert clean_doc == poison_doc
    assert clean_doc["snapshot_sha256"] == poison_doc["snapshot_sha256"]
    assert p02.verify_p02_snapshot(clean_doc) is True


def test_p02_post_holdout_poison_invariance_h1_fresh_layout(tmp_path: Path):
    clean_dir = _write_p02_h1_fresh_lake(tmp_path / "h1_clean", poison=False)
    poison_dir = _write_p02_h1_fresh_lake(tmp_path / "h1_poison", poison=True)
    clean_doc = p02.build_p02_intraday_1h_grid_snapshot(data_dir=clean_dir, now_ms=NOW_MS)
    poison_doc = p02.build_p02_intraday_1h_grid_snapshot(data_dir=poison_dir, now_ms=NOW_MS)

    assert clean_doc["data_origin"] == p02.ORIGIN_REAL
    assert clean_doc["data_provenance"]["layout"] == "h1_fresh"
    assert clean_doc == poison_doc
    assert clean_doc["snapshot_sha256"] == poison_doc["snapshot_sha256"]


def test_p14_post_holdout_poison_invariance_hl_layout(tmp_path: Path):
    clean_dir = _write_p14_hl_lake(tmp_path / "p14_clean", poison=False)
    poison_dir = _write_p14_hl_lake(tmp_path / "p14_poison", poison=True)
    clean_doc = p14.build_p14_hl_maker_residual_snapshot(data_dir=clean_dir, now_ms=NOW_MS)
    poison_doc = p14.build_p14_hl_maker_residual_snapshot(data_dir=poison_dir, now_ms=NOW_MS)

    assert clean_doc["data_origin"] == p14.ORIGIN_REAL
    assert clean_doc["data_provenance"]["last_date"] == "2024-12-31"
    assert clean_doc["hl_universe_restriction"]["hl_core_perps_in_panel"] == len(_MINI_P14_COINS)
    assert clean_doc["hl_universe_restriction"]["non_core_lake_files_excluded"] == 1  # @107.parquet
    assert clean_doc == poison_doc
    assert clean_doc["snapshot_sha256"] == poison_doc["snapshot_sha256"]
    assert p14.verify_p14_snapshot(clean_doc) is True


# ---------------------------------------------------------------------------
# 6. Execution realism, ALO passive crossing, monotonicity & HL universe screen
# ---------------------------------------------------------------------------
def test_alo_maker_non_crossed_limits_never_fill():
    # Buy order: ref = min(100.0, 100.0) = 100.0, offset 2 bp -> lim_buy = 99.98
    # Case 1: bar low strictly above limit -> 0 fill
    r_above = p14.simulate_alo_maker_bar(0.10, 100.0, 100.0, 102.0, 99.99, 101.5, passive_offset_bp=2.0, queue_clear_bp=2.0)
    assert r_above["fill_frac"] == 0.0 and r_above["filled_dw"] == 0.0 and r_above["entry_bar_pnl"] == 0.0

    # Case 2: exact touch (low == lim_buy == 99.98) -> STRICT crossing required -> 0 fill!
    r_touch = p14.simulate_alo_maker_bar(0.10, 100.0, 100.0, 102.0, 99.98, 101.5, passive_offset_bp=2.0, queue_clear_bp=2.0)
    assert r_touch["fill_frac"] == 0.0 and r_touch["filled_dw"] == 0.0

    # Case 3: shallow strict cross (99.97 < 99.98, but >= 99.98 * (1 - 2bp) = 99.960004) -> 50% partial queue fill
    r_part = p14.simulate_alo_maker_bar(0.10, 100.0, 100.0, 102.0, 99.97, 101.0, passive_offset_bp=2.0, queue_clear_bp=2.0)
    assert r_part["fill_frac"] == 0.5 and math.isclose(r_part["filled_dw"], 0.05)

    # Case 4: deep penetration (99.50 < 99.96) -> 100% fill at limit price (not open/mid!)
    r_full = p14.simulate_alo_maker_bar(0.10, 100.0, 100.0, 102.0, 99.50, 101.0, passive_offset_bp=2.0, queue_clear_bp=2.0)
    assert r_full["fill_frac"] == 1.0 and math.isclose(r_full["filled_dw"], 0.10)
    assert math.isclose(r_full["entry_bar_pnl"], 0.10 * (101.0 / 99.98 - 1.0), rel_tol=1e-9)

    # Mirror sell tests: lim_sell = 100.02
    s_miss = p14.simulate_alo_maker_bar(-0.10, 100.0, 100.0, 100.02, 98.0, 99.0, passive_offset_bp=2.0, queue_clear_bp=2.0)
    assert s_miss["fill_frac"] == 0.0 and s_miss["filled_dw"] == 0.0
    s_part = p14.simulate_alo_maker_bar(-0.10, 100.0, 100.0, 100.03, 98.0, 99.0, passive_offset_bp=2.0, queue_clear_bp=2.0)
    assert s_part["fill_frac"] == 0.5
    s_full = p14.simulate_alo_maker_bar(-0.10, 100.0, 100.0, 101.00, 98.0, 99.0, passive_offset_bp=2.0, queue_clear_bp=2.0)
    assert s_full["fill_frac"] == 1.0


def test_cost_fee_and_offset_monotonicity_both_labs():
    # P02: taker 2x cost < 1x cost; maker VIP 0bp > base 1.5bp > 2x cost; wider offset lowers fill rate
    panel2 = p02.synthetic_hourly_panel()
    d2 = p02.HourlyDerived(panel2)
    w_mom = p02.build_strategy_weights(d2, p02.GRID_SPECS[0])
    t1 = p02.simulate_taker_1h(w_mom, d2, cost_mult=1.0)
    t2 = p02.simulate_taker_1h(w_mom, d2, cost_mult=2.0)
    assert float(np.sum(t2["net_h"])) < float(np.sum(t1["net_h"]))

    w_rev = p02.build_strategy_weights(d2, p02.GRID_SPECS[5])
    m_vip = p02.simulate_maker_alo_1h(w_rev, d2, maker_fee_bp=0.0, cost_mult=1.0)
    m_base = p02.simulate_maker_alo_1h(w_rev, d2, maker_fee_bp=1.5, cost_mult=1.0)
    m_2x = p02.simulate_maker_alo_1h(w_rev, d2, maker_fee_bp=1.5, cost_mult=2.0)
    m_wide = p02.simulate_maker_alo_1h(w_rev, d2, passive_offset_bp=40.0)
    assert float(np.sum(m_vip["net_h"])) > float(np.sum(m_base["net_h"])) > float(np.sum(m_2x["net_h"]))
    assert m_wide["fill_rate"] < m_base["fill_rate"]

    # P14: VIP 0bp > base 1.5bp > 2x cost; wider passive offset strictly reduces fill rate
    panel14 = p14.synthetic_hl_panel()
    d14 = p14.HLDailyDerived(panel14)
    w_all = p14.build_all_residual_weights(d14)
    w_pca = w_all["P14_PCA2_RES_MR_3D"]
    s_vip = p14.simulate_alo_maker_book(w_pca, d14, maker_fee_bp=0.0, cost_mult=1.0)
    s_base = p14.simulate_alo_maker_book(w_pca, d14, maker_fee_bp=1.5, cost_mult=1.0)
    s_2x = p14.simulate_alo_maker_book(w_pca, d14, maker_fee_bp=1.5, cost_mult=2.0)
    s_wide = p14.simulate_alo_maker_book(w_pca, d14, passive_offset_bp=150.0)
    assert float(np.sum(s_vip["net_d"])) > float(np.sum(s_base["net_d"])) > float(np.sum(s_2x["net_d"]))
    assert s_wide["fill_rate"] < s_base["fill_rate"]

    # Neutrality & weight-cap check on active P14 rows
    active = np.any(w_pca != 0.0, axis=1)
    assert bool(active.any())
    assert float(np.max(np.abs(np.sum(w_pca[active], axis=1)))) < 1e-5
    assert float(np.max(np.abs(w_pca[active]))) <= p14.COIN_WEIGHT_CAP + 1e-9
    assert float(np.max(np.sum(np.abs(w_pca[active]), axis=1))) <= p14.GROSS_CAP + 1e-6


def test_p14_hl_universe_screener_rejects_non_hl_and_decoys():
    res = p14.screen_hl_universe(
        ["BTC", "ETH", "PEPE", "1INCH", "ANKR", "xyz:AAPL", "@107", "BTC/USDC", "", None],
        p14.HL_CORE_REFERENCE,
    )
    assert res["accepted"] == ["BTC", "ETH", "kPEPE"]
    reasons = {r["symbol"]: r["reason"] for r in res["rejected"]}
    assert reasons["1INCH"] == "NOT_IN_HL_PERP_UNIVERSE"
    assert reasons["ANKR"] == "NOT_IN_HL_PERP_UNIVERSE"
    assert reasons["xyz:AAPL"] == "BUILDER_DEX_NOT_CORE_PERP"
    assert reasons["@107"] == "SPOT_INDEX_NOT_CORE_PERP"
    assert reasons["BTC/USDC"] == "SPOT_PAIR_NOT_CORE_PERP"


def test_cli_json_and_safe_out_offline(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    out2 = tmp_path / "p02_out.json"
    assert p02.main(["--offline-only", "--json", "--out", str(out2)]) == 0
    raw2 = capsys.readouterr().out
    parsed2 = json.loads(raw2)
    assert p02.verify_p02_snapshot(parsed2) is True
    assert json.loads(out2.read_text(encoding="utf-8")) == parsed2

    out14 = tmp_path / "p14_out.json"
    assert p14.main(["--offline-only", "--json", "--out", str(out14)]) == 0
    raw14 = capsys.readouterr().out
    parsed14 = json.loads(raw14)
    assert p14.verify_p14_snapshot(parsed14) is True
    assert json.loads(out14.read_text(encoding="utf-8")) == parsed14


# ---------------------------------------------------------------------------
# 7. Real local data-lake validation (runs on this PC; skips cleanly in CI)
# ---------------------------------------------------------------------------
def test_p14_real_local_hl_lake_smoke():
    base = p14.resolve_p14_data_dir(None)
    if base is None or not (base / "hl" / "d1").is_dir():
        pytest.skip("Local Hyperliquid data/hl/d1 lake not present in this environment")
    doc = p14.build_p14_hl_maker_residual_snapshot(now_ms=NOW_MS)
    assert p14.verify_p14_snapshot(doc) is True
    assert doc["data_origin"] == p14.ORIGIN_REAL
    assert doc["data_provenance"]["last_date"] <= "2024-12-31"
    assert doc["constitutional"]["holdout_opened"] is False
    assert doc["promotion_claim"] == "NONE"
    assert doc["causality"]["proofs_passed"] == 3
    assert doc["causality"]["negative_controls_caught"] == 3
    assert doc["hl_universe_restriction"]["hl_core_perps_in_panel"] >= 50


def test_p02_real_local_1h_lake_loader_and_causality_smoke():
    base = p02.resolve_p02_data_dir(None)
    if base is None or not (base / "archive" / "futures_um").is_dir():
        pytest.skip("Local 30-coin data/archive/futures_um 1h lake not present in this environment")
    panel = p02.load_real_hourly_panel(base)
    assert panel is not None
    assert panel.origin == p02.ORIGIN_REAL
    assert panel.layout == "archive/futures_um"
    assert len(panel.coins) >= 25
    assert pd.Timestamp(panel.times[-1]) <= p02.DEV_END
    caus = p02.prove_p02_causality(panel)
    assert caus["proofs_passed"] == 3
    assert caus["negative_controls_caught"] == 3

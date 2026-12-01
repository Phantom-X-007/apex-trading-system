"""Wave 48-C (Pure Lane A): intraday ``carry_sameday`` target writer + Lean-Pro deploy kit tests.

Covers:
  1. Pure Lane A posture & zero live/exchange/key imports (and unreachable from live entry points).
  2. Causal lookahead-shuffling ``prefix_sha256`` proof (docs/GROUND_TRUTH.md §0 & §6).
  3. Exact Decimal carry math parity with ``carry_sameday_and_glide_study`` / ``hl_shadow`` and
     proven 24h freshness advantage (lag=0 vs day-late lag=1).
  4. Direct schema compatibility against ``apex.live.mainnet.carry_targets``, ``renorm_carry``,
     ``pilot_cap_clipping_audit``, ``hl_core_exec.perp_targets`` and ``stack_exec.stack_targets``.
  5. Fail-closed rejection on NaN/Inf, stale (>48h), future, unsorted, duplicate, non-positive
     price, negative volume, under-populated universe, tamper, and protected ``state/mainnet/`` paths.
  6. Atomic write via ``apex.fsutil.replace_retry`` under Windows transient reader contention,
     local cache loader (including torn JSONL lines), and CLI ``--dry-run`` / ``--offline-fixture``.
  7. ``deploy/.env.example`` zero-secret + strictly disarmed invariants, ``deploy/README_VPS_FLEET.md``
     operator pointers, and ``deploy/tomorrow_golive_launch.mjs`` Lean-Pro phase alignment.
"""
from __future__ import annotations

import ast
import copy
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import carry_sameday_and_glide_study as CS
from apex import fsutil
from apex import security_audit as SA
from apex.fund import hl_sameday_writer as W
from apex.live import hl_core_exec as hx
from apex.live import mainnet as M
from apex.live import stack_exec as se
from tests.test_live_reachability import compute_live_reachable

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
NOW = pd.Timestamp("2026-11-18 13:30:00")
NOW_ISO = "2026-11-18T13:30:00Z"


# =========================================================================== 1. Lane A boundary & reachability
def test_lane_a_posture_no_live_imports_and_unreachable_from_live():
    assert W.PAPER_SHADOW_ONLY is True
    assert W.LIVE_ORDER_CAPABLE is False
    assert W.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert W.SCHEMA == "apex.hl_core_sameday_targets.v1"

    forbidden_prefixes = (
        "apex.live",
        "apex.carry_exec",
        "apex.desk.execution",
        "ccxt",
        "requests",
        "urllib",
        "socket",
        "web3",
        "eth_account",
    )
    for rel in ("apex/fund/hl_sameday_writer.py", "scripts/write_hl_sameday_targets.py"):
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"), filename=rel)
        modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules.add(node.module)
        leaked = [m for m in sorted(modules) if m.startswith(forbidden_prefixes)]
        assert leaked == [], f"{rel} imported forbidden modules: {leaked}"

    reachable = compute_live_reachable(ROOT)
    assert "apex/fund/hl_sameday_writer.py" not in reachable


# =========================================================================== 2. Causal lookahead-shuffling prefix_sha256 proof
def test_causal_lookahead_shuffling_prefix_sha256_proof_daily_and_predictions():
    # 70-day fixture ending 10 days AFTER cut_utc so there is rich past AND future data.
    fixture_end = NOW + pd.Timedelta(days=10)
    fx = W.build_offline_fixture_inputs(as_of_utc=fixture_end, n_days=70, seed=20261201)

    proof_pred = W.run_causal_prefix_proof(
        P=fx["P"],
        V=fx["V"],
        predictions=fx["predictions"],
        cut_utc=NOW,
        membership=fx["membership"],
        hype_hourly_funding=fx["hype_hourly_funding"],
        rebalance_days=W.MONDAY_DAYS,
        seed=20261201,
    )
    assert proof_pred["ok"] is True
    assert proof_pred["prefix_sha256"] == proof_pred["prefix_sha256_shuffled"]
    assert proof_pred["target_sha256"] == proof_pred["target_sha256_shuffled"]
    assert proof_pred["full_differs"] is True
    assert proof_pred["cut_bar_date"] == "2026-11-17"

    # Also test directly with a daily B frame + extreme adversarial future shock after NOW.
    B_full, _ = W.aggregate_predicted_daily_causal(fx["predictions"], fixture_end)
    proof_b = W.run_causal_prefix_proof(
        P=fx["P"],
        V=fx["V"],
        B=B_full,
        cut_utc=NOW,
        membership=fx["membership"],
        hype_hourly_funding=fx["hype_hourly_funding"],
        rebalance_days=W.SEVEN_TRANCHE_DAYS,
        seed=42,
    )
    assert proof_b["ok"] is True
    assert proof_b["prefix_sha256"] == proof_b["prefix_sha256_shuffled"]
    assert proof_b["target_sha256"] == proof_b["target_sha256_shuffled"]
    assert proof_b["full_differs"] is True

    # Inject huge future shocks strictly after NOW (bar_close_utc > NOW) and assert bit-identical targets at NOW.
    P_shock = fx["P"].copy()
    V_shock = fx["V"].copy()
    B_shock = B_full.copy()
    fut_mask = (P_shock.index + pd.Timedelta(days=1)) > NOW
    assert fut_mask.any()
    P_shock.loc[fut_mask] = P_shock.loc[fut_mask] * 10.0
    V_shock.loc[fut_mask] = V_shock.loc[fut_mask] * 100.0
    B_shock.loc[fut_mask] = -B_shock.loc[fut_mask] * 50.0

    t_orig = W.build_sameday_targets(P=fx["P"], V=fx["V"], B=B_full, as_of_utc=NOW, membership=fx["membership"])
    t_shock = W.build_sameday_targets(P=P_shock, V=V_shock, B=B_shock, as_of_utc=NOW, membership=fx["membership"])
    assert t_orig == t_shock
    assert t_orig["content_sha256"] == t_shock["content_sha256"]


# =========================================================================== 3. Carry math parity & 24h freshness gain
def test_sameday_carry_math_matches_study_and_beats_day_late_lag():
    fx = W.build_offline_fixture_inputs(as_of_utc=NOW, n_days=60, seed=137)
    B_daily, _ = W.aggregate_predicted_daily_causal(fx["predictions"], NOW)
    P, V = fx["P"], fx["V"]
    B_aligned = B_daily.reindex(index=P.index, columns=P.columns)

    sig_w = W.compute_sameday_signal(B_aligned, membership=fx["membership"])
    w_monday = W.compute_carry_weights(sig_w, P, V, rebalance_days=W.MONDAY_DAYS)
    w_seven = W.compute_carry_weights(sig_w, P, V, rebalance_days=W.SEVEN_TRANCHE_DAYS)

    # Compare against carry_sameday_and_glide_study (lag = 0) on rows after 7-day warm-up.
    sig_ref = CS.sameday_signal(B_aligned).where(fx["membership"])
    sig_ref.iloc[: W.SAMEDAY_MIN_RECORDED_DAYS - 1] = np.nan
    w_ref_mon = CS.carry_weights(sig_ref, P, V, days=CS.MONDAY)
    w_ref_sev = CS.carry_weights(sig_ref, P, V, days=CS.SEVEN)

    np.testing.assert_allclose(w_monday.to_numpy(), w_ref_mon.to_numpy(), atol=1e-12, rtol=1e-10)
    np.testing.assert_allclose(w_seven.to_numpy(), w_ref_sev.to_numpy(), atol=1e-12, rtol=1e-10)

    # Verify 24h freshness gain: invert funding on the latest closed Monday (2026-11-16);
    # lag=0 same-day signal reacts on 2026-11-16's close whereas lag=1 day-late misses it!
    monday_close = pd.Timestamp("2026-11-17 01:00:00")  # bar 2026-11-16 (Monday) just closed at 00:00 UTC
    B_flip = B_aligned.copy()
    B_flip.loc[pd.Timestamp("2026-11-16")] = -B_flip.loc[pd.Timestamp("2026-11-16")] * 25.0
    sig_same = W.compute_sameday_signal(B_flip.loc[: pd.Timestamp("2026-11-16")])
    sig_late = sig_same.shift(1)
    w_same_mon = W.compute_carry_weights(sig_same, P.loc[: pd.Timestamp("2026-11-16")], V.loc[: pd.Timestamp("2026-11-16")])
    w_late_mon = W.compute_carry_weights(sig_late, P.loc[: pd.Timestamp("2026-11-16")], V.loc[: pd.Timestamp("2026-11-16")])
    assert not np.allclose(w_same_mon.iloc[-1].to_numpy(), w_late_mon.iloc[-1].to_numpy())

    t_mon = W.build_sameday_targets(
        P=P,
        V=V,
        B=B_flip,
        as_of_utc=monday_close,
        hype_hourly_funding=fx["hype_hourly_funding"],
    )
    assert t_mon["as_of"] == "2026-11-16"
    assert t_mon["provenance"]["signal_lag_days"] == 0
    assert t_mon["provenance"]["freshness_gain_hours_vs_day_late"] == 24
    assert t_mon["hype_sleeve"] == {"spot_HYPE": 0.33333, "perp_HYPE": -0.33333}
    assert W.verify_sameday_targets(t_mon) is True


def test_hype_sleeve_off_and_causal_vol_scaling():
    fx = W.build_offline_fixture_inputs(as_of_utc=NOW, n_days=60, seed=7)
    # Negative HYPE funding keeps HYPE hedge strictly flat (0.0 / 0.0).
    hype_neg = fx["hype_hourly_funding"] * -1.0
    # Provide 45 days of realized daily returns to trigger causal_90d_vol scaling.
    rng = np.random.default_rng(7)
    carry_net = pd.Series(rng.normal(0.0004, 0.0025, size=len(fx["P"])), index=fx["P"].index)

    t = W.build_sameday_targets(
        P=fx["P"],
        V=fx["V"],
        predictions=fx["predictions"],
        as_of_utc=NOW,
        membership=fx["membership"],
        hype_hourly_funding=hype_neg,
        carry_net=carry_net,
    )
    assert W.verify_sameday_targets(t) is True
    assert t["hype_sleeve"] == {"spot_HYPE": 0.0, "perp_HYPE": 0.0}
    assert t["provenance"]["hype_on"] is False
    assert t["provenance"]["scale_source"] == "causal_90d_vol"
    scale_val = Decimal(t["provenance"]["sleeve_scale"])
    assert Decimal("0") < scale_val <= W.SLEEVE_SCALE_MAX


# =========================================================================== 4. Direct mainnet.carry_targets schema compatibility
def test_schema_compatibility_with_mainnet_carry_sameday_reader_and_exec(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APEX_HOST_ID", "tokyo-test-1")

    fx = W.build_offline_fixture_inputs(as_of_utc=NOW, n_days=60, seed=20261201)
    targets = W.build_sameday_targets(
        P=fx["P"],
        V=fx["V"],
        predictions=fx["predictions"],
        as_of_utc=NOW,
        membership=fx["membership"],
        hype_hourly_funding=fx["hype_hourly_funding"],
        data_source="offline_fixture",
    )
    written = W.write_sameday_targets_atomic(targets, M.CARRY_SAMEDAY_TARGETS)
    assert written == M.CARRY_SAMEDAY_TARGETS and written.is_file()

    # Switch OFF by default -> mainnet still uses day-late file.
    assert M.config()["carry_sameday"] is False
    assert M.carry_targets({**M.config(), "runner": "stack_core"}, NOW)[0] == hx.TARGETS

    # Switch ON -> mainnet.carry_targets accepts our generated file for stack_core and stack!
    M.set_config({"carry_sameday": True})
    for runner in ("stack_core", "stack"):
        path, detail = M.carry_targets({**M.config(), "runner": runner}, NOW)
        assert path == M.CARRY_SAMEDAY_TARGETS, (runner, detail)
        assert detail == "same-day carry signal (hl_core_sameday_targets.json, as of 2026-11-17)"

    # Down-stream readers: hl_core_exec, stack_exec, renorm_carry, pilot_cap_clipping_audit.
    loaded = hx.read_targets(M.CARRY_SAMEDAY_TARGETS)
    assert W.verify_sameday_targets(loaded) is True
    perp_t = hx.perp_targets(loaded, spot_held_frac=0.10)
    assert all(np.isfinite(v) for v in perp_t.values())
    assert hx.has_hedge_sleeve(loaded, spot_qty=0.0, px=25.0, floor_usd=10.0) is True

    stacked = se.stack_targets(loaded, {})
    assert stacked["as_of"] == "2026-11-17"
    assert stacked["hype_sleeve"] == {"spot_HYPE": se.HYPE_UNITS, "perp_HYPE": -se.HYPE_UNITS}

    k_renorm, _note = M.renorm_carry((3.0, "carry at 3.0x"), M.CARRY_SAMEDAY_TARGETS)
    assert 0.0 < k_renorm <= 3.0
    audit = M.pilot_cap_clipping_audit(loaded)
    assert audit["status"] in ("OK", "WARN") and audit["invalid_coins"] == []

    # Tamper detection on the sealed document.
    tampered = copy.deepcopy(loaded)
    first_coin = next(iter(tampered["binance_sleeve_perps"]))
    tampered["binance_sleeve_perps"][first_coin] = round(tampered["binance_sleeve_perps"][first_coin] + 0.001, 5)
    assert W.verify_sameday_targets(tampered) is False


# =========================================================================== 5. Fail-closed tests (NaN/Inf/stale/future/protected)
def test_fail_closed_on_nan_inf_stale_future_and_thin_inputs():
    fx = W.build_offline_fixture_inputs(as_of_utc=NOW, n_days=60, seed=11)
    B_daily, _ = W.aggregate_predicted_daily_causal(fx["predictions"], NOW)

    # 1. Stale data (> 48h old)
    with pytest.raises(ValueError, match="stale or future"):
        W.build_sameday_targets(P=fx["P"], V=fx["V"], B=B_daily, as_of_utc=NOW + pd.Timedelta(hours=60))

    # 2. Infinite price / volume / funding / prediction rate
    P_inf = fx["P"].copy()
    P_inf.iloc[10, 0] = float("inf")
    with pytest.raises(ValueError, match="infinite"):
        W.build_sameday_targets(P=P_inf, V=fx["V"], B=B_daily, as_of_utc=NOW)

    V_neg = fx["V"].copy()
    V_neg.iloc[10, 0] = -1.0
    with pytest.raises(ValueError, match="negative"):
        W.build_sameday_targets(P=fx["P"], V=V_neg, B=B_daily, as_of_utc=NOW)

    P_zero = fx["P"].copy()
    P_zero.iloc[10, 0] = 0.0
    with pytest.raises(ValueError, match="non-positive"):
        W.build_sameday_targets(P=P_zero, V=fx["V"], B=B_daily, as_of_utc=NOW)

    B_inf = B_daily.copy()
    B_inf.iloc[-1, 0] = float("-inf")
    with pytest.raises(ValueError, match="infinite"):
        W.build_sameday_targets(P=fx["P"], V=fx["V"], B=B_inf, as_of_utc=NOW)

    bad_pred = fx["predictions"].copy()
    bad_pred.loc[0, "rate"] = float("nan")
    with pytest.raises(ValueError, match="NaN"):
        W.build_sameday_targets(P=fx["P"], V=fx["V"], predictions=bad_pred, as_of_utc=NOW)

    # 3. Unsorted index & duplicate timestamps
    P_unsorted = fx["P"].iloc[::-1]
    with pytest.raises(ValueError, match="not sorted"):
        W.build_sameday_targets(P=P_unsorted, V=fx["V"], B=B_daily, as_of_utc=NOW)

    P_dup = pd.concat([fx["P"], fx["P"].iloc[-1:]])
    with pytest.raises(ValueError, match="duplicate"):
        W.build_sameday_targets(P=P_dup, V=fx["V"], B=B_daily, as_of_utc=NOW)

    # 4. Fewer than MIN_NAMES eligible coins -> no active legs -> fail closed
    P_thin = fx["P"].iloc[:, :10]
    V_thin = fx["V"].iloc[:, :10]
    B_thin = B_daily.reindex(columns=P_thin.columns)
    with pytest.raises(ValueError, match="no active carry legs"):
        W.build_sameday_targets(P=P_thin, V=V_thin, B=B_thin, as_of_utc=NOW)

    # 5. Fewer than SAMEDAY_MIN_RECORDED_DAYS recorded funding days -> fail closed
    B_short = B_daily.iloc[-4:]
    with pytest.raises(ValueError, match="no active carry legs"):
        W.build_sameday_targets(P=fx["P"], V=fx["V"], B=B_short, as_of_utc=NOW)

    # 6. All NaN prices on latest day -> fail closed
    P_all_nan = fx["P"].copy()
    P_all_nan.iloc[-1, :] = np.nan
    with pytest.raises(ValueError, match="no active carry legs"):
        W.build_sameday_targets(P=P_all_nan, V=fx["V"], B=B_daily, as_of_utc=NOW)


def test_atomic_write_uses_replace_retry_and_refuses_state_mainnet(tmp_path, monkeypatch):
    fx = W.build_offline_fixture_inputs(as_of_utc=NOW, n_days=60, seed=19)
    targets = W.build_sameday_targets(P=fx["P"], V=fx["V"], predictions=fx["predictions"], as_of_utc=NOW)

    # Refuses state/mainnet/*
    with pytest.raises(ValueError, match="state/mainnet"):
        W.write_sameday_targets_atomic(targets, tmp_path / "state" / "mainnet" / "hl_core_sameday_targets.json")
    assert not (tmp_path / "state" / "mainnet").exists()

    # Refuses invalid/tampered payload before touching disk
    dest = tmp_path / "state" / "fund" / "hl_shadow" / "hl_core_sameday_targets.json"
    bad = {**targets, "live_order_capable": True}
    with pytest.raises(ValueError, match="invalid or unsealed"):
        W.write_sameday_targets_atomic(bad, dest)
    assert not dest.exists()

    # Retries transient Windows reader contention through fsutil.replace_retry
    real_replace = os.replace
    attempts = {"n": 0}

    def flaky_replace(src, dst):
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise PermissionError(32, "file locked by reader")
        real_replace(src, dst)

    monkeypatch.setattr(fsutil.time, "sleep", lambda _s: None)
    monkeypatch.setattr(fsutil.os, "replace", flaky_replace)
    out = W.write_sameday_targets_atomic(targets, dest)
    monkeypatch.setattr(fsutil.os, "replace", real_replace)

    assert out == dest and attempts["n"] == 3
    assert W.verify_sameday_targets(json.loads(dest.read_text(encoding="utf-8"))) is True
    assert not list(dest.parent.glob("*.tmp"))


# =========================================================================== 6. Local cache loader & CLI end-to-end
def test_local_cache_loader_handles_gzip_recorder_torn_lines_and_future_reads(tmp_path):
    fx = W.build_offline_fixture_inputs(as_of_utc=NOW + pd.Timedelta(days=2), n_days=62, seed=99)
    live_root = tmp_path / "data" / "hl" / "live"
    venues_root = tmp_path / "data" / "venues" / "funding" / "hyperliquid"
    (live_root / "d1").mkdir(parents=True)
    (live_root / "carry_universes").mkdir(parents=True)
    (live_root / "pairs").mkdir(parents=True)
    venues_root.mkdir(parents=True)

    for coin in fx["P"].columns:
        c_ser = fx["P"][coin]
        v_ser = fx["V"][coin] / c_ser
        pd.DataFrame({"c": c_ser, "v": v_ser, "h": c_ser * 1.01, "l": c_ser * 0.99}).to_parquet(live_root / "d1" / f"{coin}.parquet")

    for day in fx["P"].index:
        (live_root / "carry_universes" / f"{day:%Y-%m-%d}.json").write_text(
            json.dumps({"day": f"{day:%Y-%m-%d}", "coins": list(fx["P"].columns)}),
            encoding="utf-8",
        )

    fx["hype_hourly_funding"].to_frame("rate").to_parquet(live_root / "pairs" / "HYPE_funding.parquet")

    # Write gzipped venue_recorder files grouped by read_at UTC day, plus one torn line and one null-rate row.
    preds = fx["predictions"].copy()
    preds["file_day"] = preds["read_at"].dt.strftime("%Y-%m-%d")
    for fday, grp in preds.groupby("file_day"):
        gz_path = venues_root / f"{fday}.jsonl.gz"
        with gzip.open(gz_path, "wt", encoding="utf-8") as fh:
            for row in grp.itertuples(index=False):
                rec = {
                    "read_at": row.read_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "venue": "hyperliquid",
                    "symbol": row.coin,
                    "rate": 0.0000125,
                    "bin_rate": float(row.rate),
                    "bin_next_ms": int(row.settle.timestamp() * 1000),
                    "bin_interval_h": int(row.interval_h),
                }
                fh.write(json.dumps(rec) + "\n")
            fh.write(json.dumps({"read_at": f"{fday}T12:00:00Z", "symbol": "UNLISTED_COIN", "bin_rate": None, "bin_next_ms": None}) + "\n")
            fh.write('{"read_at": "torn-json-line"\n')

    loaded = W.load_local_sameday_inputs(as_of_utc=NOW, live_root=live_root, venues_root=venues_root, carry_daily_path=None)
    t = W.build_sameday_targets(
        P=loaded["P"],
        V=loaded["V"],
        predictions=loaded["predictions"],
        as_of_utc=NOW,
        membership=loaded["membership"],
        hype_hourly_funding=loaded["hype_hourly_funding"],
        data_source=loaded["data_source"],
    )
    assert W.verify_sameday_targets(t) is True
    assert t["as_of"] == "2026-11-17"
    assert t["provenance"]["data_source"] == "local_cache"
    assert t["hype_sleeve"] == {"spot_HYPE": 0.33333, "perp_HYPE": -0.33333}


def test_cli_dry_run_offline_fixture_write_and_protected_refusal(tmp_path):
    script = ROOT / "scripts" / "write_hl_sameday_targets.py"
    out_file = tmp_path / "hl_core_sameday_targets.json"

    # 1. --dry-run --offline-fixture --verify-causal --json writes nothing and passes causal proof
    dry = subprocess.run(
        [sys.executable, "-X", "specialize=0", str(script), "--dry-run", "--offline-fixture", "--verify-causal", "--json", "--output", str(out_file)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert dry.returncode == 0, dry.stderr
    assert not out_file.exists()
    payload = json.loads(dry.stdout)
    assert payload["status"] == "DRY_RUN_OK" and payload["dry_run"] is True
    assert payload["causal_proof"]["ok"] is True
    assert W.verify_sameday_targets(payload["targets"]) is True

    # 2. Real atomic write to tmp output
    wr = subprocess.run(
        [sys.executable, "-X", "specialize=0", str(script), "--offline-fixture", "--output", str(out_file)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert wr.returncode == 0, wr.stderr
    assert out_file.is_file()
    disk_doc = json.loads(out_file.read_text(encoding="utf-8"))
    assert W.verify_sameday_targets(disk_doc) is True
    assert disk_doc == payload["targets"]

    # 3. Refuses state/mainnet destination even in --dry-run
    bad = subprocess.run(
        [sys.executable, "-X", "specialize=0", str(script), "--dry-run", "--offline-fixture", "--output", str(tmp_path / "state" / "mainnet" / "x.json")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert bad.returncode == 1 and "state/mainnet" in bad.stderr


# =========================================================================== 7. deploy/.env.example + README + tomorrow_golive_launch.mjs
def test_deploy_env_example_is_zero_secret_strictly_disarmed_and_complete():
    env_example = ROOT / "deploy" / ".env.example"
    assert env_example.is_file(), "deploy/.env.example missing"
    text = env_example.read_text(encoding="utf-8")

    # 1. Every *_ARMED line MUST be strictly "0"
    armed_assignments: dict[str, str] = {}
    all_assignments: dict[str, str] = {}
    for lineno, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^(?:export\s+)?([A-Z][A-Z0-9_]*)\s*=\s*(.*)$", line)
        assert m, f"unexpected active line {lineno} in deploy/.env.example: {line!r}"
        key, val = m.group(1), m.group(2).split(" #")[0].strip().strip("'\"")
        all_assignments[key] = val
        if key.endswith("ARMED"):
            armed_assignments[key] = val
            assert val == "0", f"deploy/.env.example:{lineno} {key}={val!r} must be 0"

    expected_armed = {
        "APEX_FLEET_LIVE_ARMED",
        "APEX_MEV_LIVE_ARMED",
        "APEX_DEPLOY_ARMED",
        "APEX_FELIX_LIVE_ARMED",
        "APEX_MULTICHAIN_LIVE_ARMED",
        "PGA_LIVE_ARMED",
        "HYPERCORE_ARB_LIVE_ARMED",
        "SUI_MEV_LIVE_ARMED",
        "KEEPER_LIVE_ARMED",
        "STABLE_DEPEG_LIVE_ARMED",
        "HIDDEN_EDGES_LIVE_ARMED",
        "UNIV4_FLUID_LIVE_ARMED",
        "ORACLE_REBASE_LIVE_ARMED",
        "SOL_JITO_LIVE_ARMED",
        "MEME_JITO_LIVE_ARMED",
        "SOL_RELAY_LIVE_ARMED",
    }
    assert expected_armed <= set(armed_assignments), sorted(expected_armed - set(armed_assignments))

    # 2. Zero hardcoded secrets (run security_audit.SECRET_PATTERNS directly on deploy/.env.example)
    for lineno, line in enumerate(text.splitlines(), 1):
        for rule_id, pat, msg in SA.SECRET_PATTERNS:
            m = pat.search(line)
            if not m:
                continue
            if rule_id in {"env_secret_literal", "private_rpc_url"}:
                tok = next((g for g in m.groups() if g), m.group(0)).upper()
                if any(marker in tok for marker in SA._PLACEHOLDER_MARKERS):
                    continue
            pytest.fail(f"deploy/.env.example:{lineno} tripped {rule_id}: {msg}")

    # 3. Host ID is unique (never shared default apex-server), mainnet keys never assigned here
    assert all_assignments.get("APEX_HOST_ID") and all_assignments["APEX_HOST_ID"].lower() != "apex-server"
    assert "HL_MAINNET_AGENT_KEY" not in all_assignments
    assert "HL_MAINNET_ADDRESS" not in all_assignments
    assert "APEX_DEPLOYER_KEY" not in all_assignments
    assert all_assignments.get("APEX_MAINNET_ENV_FILE") == "/etc/apex/mainnet.env"

    # 4. References all 4 Lean-Pro phases and the runbook
    for marker in ("docs/LEAN_PRO_GOLIVE_RUNBOOK.md", "PHASE 1", "PHASE 2", "PHASE 3", "PHASE 4"):
        assert marker in text

    # 5. README_VPS_FLEET.md points operators to runbook, deploy/.env.example, and sameday writer
    readme = (ROOT / "deploy" / "README_VPS_FLEET.md").read_text(encoding="utf-8")
    for marker in ("docs/LEAN_PRO_GOLIVE_RUNBOOK.md", "deploy/.env.example", "scripts/write_hl_sameday_targets.py"):
        assert marker in readme


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_tomorrow_golive_launch_lean_pro_alignment_and_env_example_guard(tmp_path):
    mjs = ROOT / "deploy" / "tomorrow_golive_launch.mjs"
    clean_env = {k: v for k, v in os.environ.items() if not k.upper().endswith("ARMED")}

    # Full manifest includes Lean-Pro 4-phase plan, deploy/.env.example check, and sameday carry writer status
    proc = subprocess.run([NODE, str(mjs), "--dry-run-manifest", "--json"], cwd=ROOT, capture_output=True, text=True, env=clean_env, timeout=60)
    assert proc.returncode == 0, proc.stderr
    m = json.loads(proc.stdout)
    assert m["ok"] is True and m["violations"] == []
    assert m["deploy_env_example"]["present"] is True
    assert m["deploy_env_example"]["default_armed_all_zero"] is True
    assert m["deploy_env_example"]["nonzero_armed_keys"] == []

    lp = m["lean_pro_plan"]
    assert lp["runbook"] == "docs/LEAN_PRO_GOLIVE_RUNBOOK.md" and lp["runbook_present"] is True
    assert lp["env_template"] == "deploy/.env.example"
    assert [p["phase_number"] for p in lp["phases"]] == [1, 2, 3, 4]
    assert [p["phase_id"] for p in lp["phases"]] == [
        "PHASE_1_TOKYO_CORE",
        "PHASE_2_HL_MAINNET_STACK_CORE",
        "PHASE_3_WEEK2_TOKYO_EXPANSION",
        "PHASE_4_OPTIONAL_EU_US_SOLANA",
    ]
    assert lp["sameday_carry_writer"]["module_present"] is True
    assert lp["sameday_carry_writer"]["cli_present"] is True

    # Phase filtering works cleanly and rejects invalid phase values with exit 2
    p1 = subprocess.run([NODE, str(mjs), "--dry-run-manifest", "--json", "--phase", "1"], cwd=ROOT, capture_output=True, text=True, env=clean_env, timeout=60)
    assert p1.returncode == 0, p1.stderr
    p1_doc = json.loads(p1.stdout)
    assert p1_doc["lean_pro_plan"]["phase_filter"] == "1"
    assert [p["phase_id"] for p in p1_doc["lean_pro_plan"]["phases"]] == ["PHASE_1_TOKYO_CORE"]
    assert p1_doc["lean_pro_plan"]["selected_bot_ids"] == ["mev_bot", "pga_gas_optimizer", "hypercore_evm_arb"]

    bad_phase = subprocess.run([NODE, str(mjs), "--dry-run-manifest", "--phase", "9"], cwd=ROOT, capture_output=True, text=True, env=clean_env, timeout=60)
    assert bad_phase.returncode == 2

    # Tampering deploy/.env.example to arm a flag fails closed (exit 1, BLOCKED)
    fake_root = tmp_path / "repo"
    (fake_root / "deploy").mkdir(parents=True)
    (fake_root / "deploy" / ".env.example").write_text("APEX_MEV_LIVE_ARMED=1\n", encoding="utf-8")
    tampered = subprocess.run(
        [NODE, str(mjs), "--dry-run-manifest", "--json", "--root", str(fake_root)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        env=clean_env,
        timeout=60,
    )
    assert tampered.returncode == 1
    tm = json.loads(tampered.stdout)
    assert tm["ok"] is False and tm["verdict"] == "BLOCKED"
    assert "DEPLOY_ENV_EXAMPLE_ARMED_FLAG_NONZERO:APEX_MEV_LIVE_ARMED" in tm["violations"]

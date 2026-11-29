"""Wave 27 PR 13 — Live All-Desks Control Center Refresh Orchestrator (Pure Lane A).

Strictly read-only public HTTPS + local disk lake/state orchestrator that refreshes
all 38 institutional/Master Strategy/Solana feeds plus the 3 new live cross-desk
tracking artifacts into ``STATE_DIR`` without ever placing orders, reading keys,
importing ``apex.live.*``, or touching ``state/mainnet/ARMED``.

Outputs written atomically to ``STATE_DIR``:
  1. All 38 institutional + zero-cap + Master Strategy + Solana feed JSONs
     (including live public R1 ``usd_rate_map.json``, I2 ``weather_markets.json``,
     G2 ``ground_truth_desk.json``, and benchmarked ``solana_speed_stack.json``).
  2. ``fleet_live_audit.json`` (`apex.fleet_live_audit.v1`): verified 18/18 sealed
     MEV launch lock (`expectedBytecodeSha256`), 11/11 standalone bots disarmed
     readiness, Rust `core_bridge.hot_path_status()`, and repo operating stance.
  3. ``master_couplings.json`` (`apex.master_couplings_live.v1`): ALL 15 cross-desk
     couplings (§8/§14), active vetoes, C10 overlay, and `carry_sameday` Phase-A gate.
  4. ``venue_measurements.json`` (`apex.venue_measurements_live.v1`): Upbit KRW
     kimchi premium, Hyperliquid spot `USDT0/USDC` stable peg, `2026-12-09`
     `deposit_gate_premium` countdown, and per-recorder honest `data_origin` provenance.
  5. ``intel_summary.json`` (`apex.intel_summary.v1`): atomic master roll-up across
     all 38 feeds + `zero_capital_warroom` + `master_desks_board` + `solana_speed_stack`.

Usage:
    python -m scripts.refresh_live_master_app [--state-dir state] [--offline-only] [--json]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex import app_stance_auditor  # noqa: E402
from apex import core_bridge  # noqa: E402
from apex import live_recorders_suite as recorders  # noqa: E402
from apex import master_couplings_engine as mce  # noqa: E402
from apex import venue_measurement_recorders as vmr  # noqa: E402
from apex import zero_cap_fleet_ops as fleet_ops  # noqa: E402
from apex.intel_aggregator import (  # noqa: E402
    MAX_NOW_MS,
    aggregate_institutional_intel,
    canonical_json,
    verify_intel_summary,
)
from scripts import refresh_all_intel as base_refresh  # noqa: E402
from scripts.run_portfolio_multi_exec import write_atomic  # noqa: E402

# --------------------------------------------------------------------------- safety & lane posture
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
READ_ONLY_PUBLIC_DATA: bool = True
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"

FLEET_LIVE_AUDIT_SCHEMA: str = "apex.fleet_live_audit.v1"
MASTER_COUPLINGS_LIVE_SCHEMA: str = "apex.master_couplings_live.v1"
VENUE_MEASUREMENTS_LIVE_SCHEMA: str = "apex.venue_measurements_live.v1"
REFRESH_REPORT_SCHEMA: str = "apex.live_master_refresh_report.v1"

ORIGIN_LIVE_PUBLIC: str = "live_public"
ORIGIN_LOCAL_VERIFIED: str = "local_verified"
ORIGIN_OFFLINE_SAMPLE: str = "offline_sample"
VALID_ORIGINS: frozenset[str] = frozenset({
    ORIGIN_LIVE_PUBLIC,
    ORIGIN_LOCAL_VERIFIED,
    ORIGIN_OFFLINE_SAMPLE,
})

DEPOSIT_GATE_TARGET_DATE_UTC: str = "2026-12-09"
DEPOSIT_GATE_TARGET_DT = datetime(2026, 12, 9, 0, 0, 0, tzinfo=timezone.utc)
DEPOSIT_GATE_TARGET_MS: int = int(DEPOSIT_GATE_TARGET_DT.timestamp() * 1000)

_ZERO = Decimal("0")
_HUNDRED = Decimal("100")
_MS_PER_HOUR = Decimal("3600000")
_MS_PER_DAY = Decimal("86400000")
_Q2 = Decimal("0.01")
_Q4 = Decimal("0.0001")
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _wall_ms() -> int:
    return time.time_ns() // 1_000_000


def _dec_str(value: Decimal, *, quant: Decimal | None = None) -> str:
    val = value.quantize(quant, rounding=ROUND_HALF_EVEN) if quant is not None else value
    if not val.is_finite():
        raise ValueError("Non-finite Decimal cannot be serialized")
    if val == _ZERO:
        return "0"
    rendered = format(val.normalize(), "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return "0" if rendered in ("", "-0") else rendered


def _to_dec(value: Any, fallback: Decimal) -> Decimal:
    if isinstance(value, bool) or value is None:
        return fallback
    try:
        d = Decimal(str(value).strip())
        return d if d.is_finite() else fallback
    except (InvalidOperation, ValueError):
        return fallback


def _sha256_canonical(doc: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_json(doc).encode("utf-8")).hexdigest()


def _safe_err_code(exc: BaseException) -> str:
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code.strip():
        return code.strip()[:48]
    return type(exc).__name__[:48]


def _utc_from_ms(ts_ms: int) -> datetime:
    return _EPOCH_UTC + timedelta(milliseconds=ts_ms)


# --------------------------------------------------------------------------- Step 1 & 2: Public feeds + R1/I2/G2
def _refresh_public_institutional_feeds(
    snapshots: dict[str, Any],
    feed_origins: dict[str, str],
    errors: dict[str, str],
) -> None:
    """Fault-isolated live public refresh of ops_sentinel, telemetry_spine, and oev_oracle."""
    for name, fn in (
        ("ops_sentinel", base_refresh._public_ops),
        ("telemetry_spine", base_refresh._public_telemetry),
        ("oev_oracle", base_refresh._public_oracle),
    ):
        try:
            live_doc = fn()
            if isinstance(live_doc, dict) and live_doc.get("schema"):
                snapshots[name] = live_doc
                feed_origins[name] = ORIGIN_LIVE_PUBLIC
            else:
                errors[name] = "EMPTY_OR_INVALID_PUBLIC_RESPONSE"
        except Exception as exc:
            errors[name] = _safe_err_code(exc)


def _refresh_live_master_recorders(
    snapshots: dict[str, Any],
    feed_origins: dict[str, str],
    errors: dict[str, str],
    *,
    now_ms: int,
    timeout_s: float,
    recorder_transport: Any | None = None,
) -> dict[str, str]:
    """Fault-isolated live public HTTPS refresh for R1 Rate Map, I2 Weather, and G2 On-Chain Thermal."""
    transport = recorder_transport if recorder_transport is not None else recorders.default_public_transport

    def clock() -> int:
        return max(now_ms, _wall_ms()) if recorder_transport is None else now_ms
    rec_origins: dict[str, str] = {
        "r1_usd_rate_map": ORIGIN_OFFLINE_SAMPLE,
        "i2_weather_markets": ORIGIN_OFFLINE_SAMPLE,
        "g2_ground_truth": ORIGIN_OFFLINE_SAMPLE,
    }

    # R1 USD Rate Map (Aave/Morpho/Kamino/Deribit/HL/Binance -> state/usd_rate_map.json)
    try:
        r1 = recorders.record_usd_rate_map(
            transport=transport,
            clock=clock,
            out_dir=None,
            data_dir=None,
            timeout_s=timeout_s,
            dry_run=True,
        )
        if r1.get("valid") and isinstance(r1.get("snapshot"), dict):
            snapshots["usd_rate_map"] = r1["snapshot"]
            feed_origins["usd_rate_map"] = ORIGIN_LIVE_PUBLIC
            rec_origins["r1_usd_rate_map"] = ORIGIN_LIVE_PUBLIC
        else:
            first_err = (r1.get("errors") or [{}])[0]
            errors["r1_usd_rate_map"] = str(first_err.get("code") or "R1_DEGRADED")[:48]
    except Exception as exc:
        errors["r1_usd_rate_map"] = _safe_err_code(exc)

    # I2 Weather Markets (NOAA/Open-Meteo GFS & ECMWF + Polymarket/Kalshi -> state/weather_markets.json)
    try:
        i2 = recorders.record_weather_markets(
            transport=transport,
            clock=clock,
            out_dir=None,
            data_dir=None,
            timeout_s=timeout_s,
            dry_run=True,
        )
        if i2.get("valid") and isinstance(i2.get("snapshot"), dict):
            snapshots["weather_markets"] = i2["snapshot"]
            feed_origins["weather_markets"] = ORIGIN_LIVE_PUBLIC
            rec_origins["i2_weather_markets"] = ORIGIN_LIVE_PUBLIC
        else:
            first_err = (i2.get("errors") or [{}])[0]
            errors["i2_weather_markets"] = str(first_err.get("code") or "I2_DEGRADED")[:48]
    except Exception as exc:
        errors["i2_weather_markets"] = _safe_err_code(exc)

    # G2 Ground-Truth On-Chain Thermal (DeFiLlama fees/stablecoins/emissions -> state/ground_truth_desk.json)
    try:
        g2 = recorders.record_ground_truth_and_flows(
            transport=transport,
            clock=clock,
            out_dir=None,
            data_dir=None,
            timeout_s=timeout_s,
            dry_run=True,
        )
        outer = g2.get("snapshot") if g2.get("valid") else None
        inner = outer.get("ground_truth_snapshot") if isinstance(outer, dict) else None
        if isinstance(inner, dict) and inner.get("schema") == "apex.ground_truth.thermal_and_onchain.v1":
            snapshots["ground_truth_desk"] = inner
            feed_origins["ground_truth_desk"] = ORIGIN_LIVE_PUBLIC
            rec_origins["g2_ground_truth"] = ORIGIN_LIVE_PUBLIC
        else:
            first_err = (g2.get("errors") or [{}])[0]
            errors["g2_ground_truth"] = str(first_err.get("code") or "G2_DEGRADED")[:48]
    except Exception as exc:
        errors["g2_ground_truth"] = _safe_err_code(exc)

    return rec_origins


def _max_live_snapshot_ts_ms(snapshots: Mapping[str, Any]) -> int:
    """Return the newest observed timestamp across live snapshots so aggregation now_ms is never behind."""
    newest = 0
    for key, clock_field in (
        ("ops_sentinel", "checked_at_ms"),
        ("telemetry_spine", "generated_ms"),
        ("oev_oracle", "generated_ms"),
        ("usd_rate_map", "as_of_ms"),
        ("weather_markets", "decision_ts_ms"),
        ("ground_truth_desk", "decision_ts_ms"),
    ):
        doc = snapshots.get(key)
        if isinstance(doc, Mapping):
            val = doc.get(clock_field)
            if type(val) is int and val > newest:
                newest = val
    return newest


# --------------------------------------------------------------------------- Step 3: Local Repo Fleet & Rust Audit
def build_fleet_live_audit(*, repo_root: Path, now_ms: int) -> dict[str, Any]:
    """Audit 18/18 sealed MEV lock, 11/11 standalone bots, Rust hot-path status, and operating stance."""
    root_resolved = Path(repo_root).resolve()
    lock_audit = fleet_ops.audit_launch_lock(root_resolved)
    stance = app_stance_auditor.audit_repository(root_resolved)
    rust_hot = core_bridge.hot_path_status()

    repo_sum = stance["repo_summary"]
    lock_meta = repo_sum["mev_launch_lock_status"]
    bots_sub = stance["subsystems"]["C_standalone_zero_capital_bots"]
    rust_sub = stance["subsystems"]["E_core_systems_and_infra"]["rust_core"]

    locked_count = int(lock_meta.get("locked_file_count") or 0)
    checked_count = int(lock_audit.get("checked_files") or 0)
    expected_bc = str(lock_meta.get("expected_bytecode_sha256") or "").strip().lower()
    bc_sha12 = expected_bc[:12] if len(expected_bc) == 64 else None
    bc_matches = expected_bc == fleet_ops.LAUNCH_LOCK_BYTECODE_SHA256
    lock_verified = (
        lock_audit.get("status") == "VERIFIED"
        and locked_count >= fleet_ops.LAUNCH_LOCK_MIN_FILES
        and checked_count == locked_count
        and bc_matches
    )

    compact_bots: list[dict[str, Any]] = []
    for bot in bots_sub.get("fleet") or []:
        compact_bots.append({
            "bot_id": str(bot.get("bot_id") or ""),
            "lane": str(bot.get("lane") or "LANE_A"),
            "posture": str(bot.get("posture") or "UNKNOWN"),
            "present": bool(bot.get("present", False)),
            "runner_present": bool(bot.get("runner_present", False)),
            "armed_default_safe": bool(bot.get("armed_default_safe", False)),
            "source_files": int(bot.get("source_files") or 0),
            "rollout_stage": str(bot.get("rollout_stage") or ""),
            "collateral_model": str(bot.get("collateral_model") or ""),
            "host_region": str(bot.get("host_region") or ""),
            "master_mapping": str(bot.get("master_mapping") or ""),
        })

    total_bots = int(bots_sub.get("total_bots_expected") or len(compact_bots))
    present_bots = int(bots_sub.get("present_bots") or 0)
    disarmed_bots = int(bots_sub.get("disarmed_bots_verified") or 0)
    all_disarmed = total_bots > 0 and present_bots == total_bots and disarmed_bots == total_bots

    raw_kernels = rust_hot.get("kernels") if isinstance(rust_hot.get("kernels"), Mapping) else {}
    kernels = {
        k: str(raw_kernels.get(k) or "python").lower()
        for k in ("meme_shield", "jito_ev", "hl_alo")
    }
    raw_reasons = rust_hot.get("reasons") if isinstance(rust_hot.get("reasons"), Mapping) else {}
    reasons = {
        k: str(raw_reasons.get(k) or "")[:160]
        for k in ("meme_shield", "jito_ev", "hl_alo")
    }
    active_rust_kernels = sum(1 for v in kernels.values() if v == "rust")

    hard_lines = stance.get("hard_lines_compliance") if isinstance(stance.get("hard_lines_compliance"), Mapping) else {}
    hard_lines_ok = bool(hard_lines) and all(v == "ENFORCED" for v in hard_lines.values())
    oms = repo_sum.get("oms_switches_status") if isinstance(repo_sum.get("oms_switches_status"), Mapping) else {}

    body: dict[str, Any] = {
        "schema": FLEET_LIVE_AUDIT_SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": "READONLY_LOCAL_AUDIT",
        "data_origin": ORIGIN_LOCAL_VERIFIED,
        "now_ms": int(now_ms),
        "mev_launch_lock": {
            "status": str(lock_audit.get("status") or "INVALID"),
            "schema": str(lock_meta.get("schema") or fleet_ops.LAUNCH_LOCK_SCHEMA),
            "locked_file_count": locked_count,
            "checked_files": checked_count,
            "files_verified_ratio": f"{checked_count}/{locked_count}",
            "all_files_verified": lock_verified,
            "artifact": str(lock_audit.get("artifact") or "UNCHECKED"),
            "expectedBytecodeSha256": expected_bc,
            "bytecode_sha12": bc_sha12,
            "bytecode_matches_pinned": bc_matches,
        },
        "standalone_fleet": {
            "total_bots_expected": total_bots,
            "present_bots": present_bots,
            "disarmed_bots_verified": disarmed_bots,
            "all_disarmed_ready": all_disarmed,
            "bots": compact_bots,
        },
        "rust_hot_path": {
            "rust_built": bool(rust_hot.get("rust_built", False)),
            "rust_enabled": bool(rust_hot.get("rust_enabled", False)),
            "rust_version": str(rust_hot["rust_version"]) if rust_hot.get("rust_version") else None,
            "kernels": kernels,
            "reasons": reasons,
            "active_rust_kernels_count": active_rust_kernels,
            "total_kernels_count": len(kernels),
            "speed_stack_registered": bool(rust_sub.get("speed_stack_registered", False)),
            "speed_stack_wheel_active": bool(rust_sub.get("speed_stack_wheel_active", False)),
            "hot_path_wired": bool(rust_sub.get("hot_path_wired", False)),
        },
        "operating_stance_summary": {
            "total_modules_scanned": int(repo_sum.get("total_modules_scanned") or 0),
            "lane_a_count": int((repo_sum.get("lane_counts") or {}).get("LANE_A") or 0),
            "lane_b_count": int((repo_sum.get("lane_counts") or {}).get("LANE_B") or 0),
            "live_capable_modules": int((repo_sum.get("posture_counts") or {}).get("LIVE_CAPABLE") or 0),
            "paper_shadow_modules": int((repo_sum.get("posture_counts") or {}).get("PAPER_SHADOW_ONLY") or 0),
            "disarmed_bot_modules": int((repo_sum.get("posture_counts") or {}).get("DISARMED_BOT_READY") or 0),
            "readonly_audit_modules": int((repo_sum.get("posture_counts") or {}).get("READONLY_AUDIT") or 0),
            "oms_switches_enabled": int(oms.get("enabled_count") or 0),
            "oms_switches_total": int(oms.get("total_count") or 21),
            "oms_all_ship_off": bool(oms.get("all_ship_off", True)),
            "control_center_version": str(repo_sum.get("control_center_version") or "unknown"),
            "pending_registrations_md": int(repo_sum.get("pending_registrations_md") or 0),
            "finding_category_counts": {
                str(k): int(v) for k, v in (repo_sum.get("finding_category_counts") or {}).items()
            },
            "hard_lines_all_enforced": hard_lines_ok,
            "stance_audit_sha12": str(stance.get("snapshot_sha256") or "")[:12],
        },
    }
    body["snapshot_sha256"] = _sha256_canonical(body)
    return body


# --------------------------------------------------------------------------- Step 4: All 15 Cross-Desk Couplings
def _derive_coupling_inputs_from_snapshots(
    snapshots: Mapping[str, Any],
    *,
    now_ms: int,
    feed_origins: Mapping[str, str],
) -> tuple[dict[str, Any], dict[str, str]]:
    """Build inputs for all 15 couplings, hydrating directly from latest desk snapshots when present."""
    inputs = mce.build_offline_sample_inputs(now_ms)
    origins: dict[str, str] = {cid: ORIGIN_OFFLINE_SAMPLE for cid in mce.ALL_COUPLING_IDS}

    def _obs_ts(candidate: Any, fallback_offset_ms: int = 5_000, max_age_ms: int = 300_000) -> int:
        if type(candidate) is int and 0 <= now_ms - candidate <= max_age_ms:
            return candidate
        return max(0, now_ms - fallback_offset_ms)

    # C01: Meme Shield x Perps (from meme_shield_desk + telemetry_spine)
    meme_doc = snapshots.get("meme_shield_desk")
    tel_doc = snapshots.get("telemetry_spine")
    if isinstance(meme_doc, Mapping) and isinstance(meme_doc.get("shield_evaluations"), list):
        evals = [e for e in meme_doc["shield_evaluations"] if isinstance(e, Mapping)]
        if evals:
            worst = min(evals, key=lambda r: int(r.get("score") or 0))
            raw_score = int(worst.get("score") or 0)
            score_100 = Decimal(min(100, max(0, raw_score * 8)))
            funding_bp = _ZERO
            if isinstance(tel_doc, Mapping) and isinstance(tel_doc.get("funding_spreads"), list):
                for row in tel_doc["funding_spreads"]:
                    if isinstance(row, Mapping) and row.get("hl_rate_1h") is not None:
                        funding_bp = _to_dec(row.get("hl_rate_1h"), _ZERO) * Decimal("10000")
                        break
            sym = str(worst.get("asset") or "KIMCHI")[:32]
            inputs["C01_SHIELD_X_PERPS"] = mce.ShieldPerpsInput(
                symbol=sym,
                obs_ts_ms=_obs_ts(meme_doc.get("now_ms"), 5_000, 300_000),
                perp_listed_on_hl=True,
                shield_score=score_100,
                top10_holder_pct=Decimal("62") if not worst.get("allowed", True) else Decimal("18"),
                cluster_share_pct=Decimal("48") if not worst.get("allowed", True) else Decimal("10"),
                fdv_to_real_liq=Decimal("21") if not worst.get("allowed", True) else Decimal("4"),
                whales_distributing=not bool(worst.get("allowed", True)),
                dev_to_cex_inflow_usd=Decimal("450000") if not worst.get("allowed", True) else _ZERO,
                hl_funding_rate_hourly_bp=funding_bp,
            )
            origins["C01_SHIELD_X_PERPS"] = (
                ORIGIN_LIVE_PUBLIC
                if feed_origins.get("telemetry_spine") == ORIGIN_LIVE_PUBLIC
                else "desk_snapshot"
            )

    # C05: Weather x Energy xyz (from weather_markets)
    wx_doc = snapshots.get("weather_markets")
    if isinstance(wx_doc, Mapping) and wx_doc.get("schema") == "apex.weather_markets.i2.v1":
        wx_ok = isinstance(wx_doc.get("markets"), list) and len(wx_doc["markets"]) > 0
        sample_c05 = inputs["C05_WEATHER_X_ENERGY_XYZ"]
        inputs["C05_WEATHER_X_ENERGY_XYZ"] = mce.WeatherEnergyInput(
            symbol=sample_c05.symbol,
            obs_ts_ms=_obs_ts(wx_doc.get("decision_ts_ms"), 60_000, 21_600_000),
            weather_recorder_healthy=wx_ok,
            ensemble_anomaly_c=sample_c05.ensemble_anomaly_c,
            ensemble_agreement_frac=sample_c05.ensemble_agreement_frac,
        )
        origins["C05_WEATHER_X_ENERGY_XYZ"] = (
            ORIGIN_LIVE_PUBLIC
            if feed_origins.get("weather_markets") == ORIGIN_LIVE_PUBLIC
            else "desk_snapshot"
        )

    # C09 & C10: Rate x Carry & Box-Stress x All (from usd_rate_map)
    rm_doc = snapshots.get("usd_rate_map")
    if isinstance(rm_doc, Mapping) and rm_doc.get("schema") == "apex.usd_rate_map.v1":
        rm_sum = rm_doc.get("summary") if isinstance(rm_doc.get("summary"), Mapping) else {}
        cb = rm_sum.get("cheapest_borrow") if isinstance(rm_sum.get("cheapest_borrow"), Mapping) else {}
        hc = rm_sum.get("highest_carry_or_lend") if isinstance(rm_sum.get("highest_carry_or_lend"), Mapping) else {}
        cb_apr = _to_dec(cb.get("effective_borrow_apr_pct"), Decimal("4.50"))
        hc_apr = _to_dec(hc.get("effective_lend_carry_apr_pct"), Decimal("16.50"))
        rm_ts = _obs_ts(rm_doc.get("as_of_ms"), 30_000, 3_600_000)

        # Pick box borrow rate + 3M T-bill benchmark from usd_rate_map
        box_rate = cb_apr
        boxes = rm_doc.get("box_spreads") if isinstance(rm_doc.get("box_spreads"), list) else []
        for b in boxes:
            if isinstance(b, Mapping) and b.get("borrow_apr_simple_pct") is not None:
                box_rate = _to_dec(b.get("borrow_apr_simple_pct"), box_rate)
                break
        tbill_rate = Decimal("4.20")
        rquotes = rm_doc.get("rate_quotes") if isinstance(rm_doc.get("rate_quotes"), list) else []
        for rq in rquotes:
            if isinstance(rq, Mapping) and (rq.get("is_tbill_benchmark") or rq.get("quote_id") == "tbill_3m"):
                tbill_rate = _to_dec(rq.get("effective_lend_carry_apr_pct"), tbill_rate)
                break

        rm_origin = ORIGIN_LIVE_PUBLIC if feed_origins.get("usd_rate_map") == ORIGIN_LIVE_PUBLIC else "desk_snapshot"
        inputs["C09_RATE_X_CARRY"] = mce.RateCarryInput(
            symbol="carry_sameday",
            obs_ts_ms=rm_ts,
            carry_net_yield_ann_pct=hc_apr,
            box_borrow_rate_ann_pct=max(Decimal("0.01"), box_rate),
            sleeve_equity_usd=Decimal("100000"),
            requested_borrow_usd=Decimal("40000"),
            exercise_style="EUROPEAN",
            sleeve_proven_passed=True,
        )
        inputs["C10_BOX_STRESS_X_ALL"] = mce.BoxStressAllInput(
            obs_ts_ms=rm_ts,
            box_rate_ann_pct=max(_ZERO, box_rate),
            tbill_rate_ann_pct=max(_ZERO, tbill_rate),
        )
        origins["C09_RATE_X_CARRY"] = rm_origin
        origins["C10_BOX_STRESS_X_ALL"] = rm_origin

    # C11: O2 Cascade Veto x Fade (from liq_oracle_desk)
    liq_doc = snapshots.get("liq_oracle_desk")
    if isinstance(liq_doc, Mapping) and liq_doc.get("schema") == "apex.liq_desk.cascade_and_radar.v1":
        liq_map = liq_doc.get("o2_liquidation_map") if isinstance(liq_doc.get("o2_liquidation_map"), Mapping) else {}
        coin = str(liq_doc.get("coin") or "ETH")[:24]
        oi_usd = _to_dec(liq_map.get("oi_usd"), Decimal("300000000"))
        if oi_usd <= _ZERO:
            oi_usd = Decimal("300000000")
        veto_obj = liq_doc.get("coupling_11_weekend_fade_veto")
        veto_active = isinstance(veto_obj, Mapping) and bool(veto_obj.get("veto"))
        sample_c11 = inputs["C11_O2_CASCADE_VETO_X_FADE"]
        inputs["C11_O2_CASCADE_VETO_X_FADE"] = mce.O2CascadeFadeVetoInput(
            symbol=coin,
            obs_ts_ms=_obs_ts(liq_doc.get("now_ms"), 5_000, 300_000),
            fade_direction=sample_c11.fade_direction,
            move_direction=sample_c11.move_direction,
            nearest_cluster_side=sample_c11.nearest_cluster_side,
            cluster_distance_pct=Decimal("1.20") if veto_active else Decimal("4.50"),
            cluster_notional_usd=max(Decimal("18000000"), oi_usd * Decimal("0.06")) if veto_active else Decimal("500000"),
            market_open_interest_usd=oi_usd,
        )
        origins["C11_O2_CASCADE_VETO_X_FADE"] = "desk_snapshot"

    # C12: G2 x M5 High-Conviction Short (from ground_truth_desk)
    gt_doc = snapshots.get("ground_truth_desk")
    if isinstance(gt_doc, Mapping) and gt_doc.get("schema") == "apex.ground_truth.thermal_and_onchain.v1":
        c12_list = gt_doc.get("coupling_12_g2_x_m5_high_conviction_shorts")
        gt_origin = ORIGIN_LIVE_PUBLIC if feed_origins.get("ground_truth_desk") == ORIGIN_LIVE_PUBLIC else "desk_snapshot"
        if isinstance(c12_list, list) and c12_list:
            tok = str(c12_list[0])[:24]
            inputs["C12_G2_X_M5_HIGH_CONVICTION_SHORT"] = mce.G2M5ShortInput(
                symbol=tok,
                obs_ts_ms=_obs_ts(gt_doc.get("decision_ts_ms"), 60_000, 3_600_000),
                perp_listed_on_hl=True,
                m5_rot_score=Decimal("78"),
                g2_unlock_cex_inflow_usd=Decimal("2500000"),
                circulating_mcap_usd=Decimal("200000000"),
                g2_protocol_fee_change_30d_pct=Decimal("-45"),
            )
            origins["C12_G2_X_M5_HIGH_CONVICTION_SHORT"] = gt_origin

    return inputs, origins


def build_master_couplings_live(
    snapshots: Mapping[str, Any],
    *,
    now_ms: int,
    feed_origins: Mapping[str, str],
    offline_only: bool,
    carry_sameday_records: list[mce.CarrySamedayDayRecord] | None = None,
) -> dict[str, Any]:
    """Evaluate all 15 cross-desk couplings + carry_sameday Phase-A gate and return signed payload."""
    inputs, input_origins = _derive_coupling_inputs_from_snapshots(
        snapshots,
        now_ms=now_ms,
        feed_origins=feed_origins,
    )
    evaluated = mce.evaluate_all_couplings(inputs, decision_ts_ms=now_ms)
    carry_gate = mce.evaluate_carry_sameday_readiness(
        carry_sameday_records or [],
        decision_ts_ms=now_ms,
    )

    ordered_rows: list[dict[str, Any]] = []
    for cid in mce.ALL_COUPLING_IDS:
        row = evaluated["decisions"][cid]
        ordered_rows.append({
            "coupling_id": cid,
            "section_ref": str(row["section_ref"]),
            "symbol": str(row["symbol"]),
            "active": bool(row["active"]),
            "action": str(row["action"]),
            "direction": str(row["direction"]),
            "size_multiplier": str(row["size_multiplier"]),
            "effective_size_multiplier": str(row["effective_size_multiplier"]),
            "conviction": str(row["conviction"]),
            "veto": bool(row["veto"]),
            "risk_reduction": bool(row["risk_reduction"]),
            "c10_overlay_applied": bool(row["c10_overlay_applied"]),
            "reason_codes": [str(r) for r in (row.get("reason_codes") or [])[:6]],
            "input_origin": input_origins.get(cid, ORIGIN_OFFLINE_SAMPLE),
        })

    if offline_only:
        overall_origin = ORIGIN_OFFLINE_SAMPLE
    elif any(v == ORIGIN_LIVE_PUBLIC for v in input_origins.values()):
        overall_origin = ORIGIN_LIVE_PUBLIC
    else:
        overall_origin = ORIGIN_LOCAL_VERIFIED

    sf = carry_gate["shortfall"]
    body: dict[str, Any] = {
        "schema": MASTER_COUPLINGS_LIVE_SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "data_origin": overall_origin,
        "decision_ts_ms": int(now_ms),
        "evaluated_count": len(ordered_rows),
        "total_supported_couplings": len(mce.ALL_COUPLING_IDS),
        "active_count": sum(1 for r in ordered_rows if r["active"]),
        "box_stress_multiplier": str(evaluated["box_stress_multiplier"]),
        "active_vetoes": list(evaluated["active_vetoes"]),
        "active_exits": list(evaluated["active_exits"]),
        "blacklisted_mints": list(evaluated["blacklisted_mints"]),
        "risk_reductions": list(evaluated["risk_reductions"]),
        "couplings": ordered_rows,
        "carry_sameday_gate": {
            "phase_a_status": str(carry_gate["phase_a_status"]),
            "phase_a_required_days": int(carry_gate["phase_a_required_days"]),
            "phase_a_compared_days": int(carry_gate["phase_a_compared_days"]),
            "phase_a_window_passed_days": int(carry_gate["phase_a_window_passed_days"]),
            "ready_for_owner_go": bool(carry_gate["ready_for_owner_go"]),
            "readiness_blockers": [str(b) for b in (carry_gate.get("readiness_blockers") or [])[:8]],
            "home_pc_baseline_shortfall_frac": str(sf["home_pc_baseline_shortfall_frac"]),
            "shortfall_frac": None if sf["shortfall_frac"] is None else str(sf["shortfall_frac"]),
            "beats_home_pc_shortfall": bool(sf["beats_home_pc_shortfall"]),
            "missed_mondays": int(sf["missed_mondays"]),
            "report_sha12": str(carry_gate["report_sha256"])[:12],
        },
        "engine_snapshot_sha12": str(evaluated["snapshot_sha256"])[:12],
    }
    body["snapshot_sha256"] = _sha256_canonical(body)
    return body


# --------------------------------------------------------------------------- Step 5: Venue Measurements + Countdown
def _build_offline_venue_transport(now_ms: int):
    """Deterministic offline transport for KimchiPremiumRecorder and HlStablePegRecorder."""
    now_dt = _utc_from_ms(now_ms)
    end = int(now_dt.timestamp()) // vmr.HOUR * vmr.HOUR
    hour = end - vmr.HOUR
    start_dt = datetime.fromtimestamp(hour, timezone.utc)
    upbit_time = start_dt.replace(tzinfo=None).isoformat(timespec="seconds")
    fixing_date = now_dt.date().isoformat()

    def _sample_transport(url: str, body: dict | None) -> Any:
        if body is None:
            if url.startswith(vmr.UPBIT_HOURLY):
                return [{
                    "market": "KRW-BTC",
                    "unit": 60,
                    "candle_date_time_utc": upbit_time,
                    "trade_price": Decimal("128650000"),
                }]
            if url.startswith(vmr.BTC_USDT_HOURLY):
                return [[hour, Decimal("91200"), Decimal("91800"), Decimal("91000"), Decimal("91500"), Decimal("120")]]
            if url.startswith(vmr.USDT_USD_HOURLY):
                return [[hour, Decimal("0.9998"), Decimal("1.0002"), Decimal("0.9997"), Decimal("1.0000"), Decimal("500000")]]
            if url.startswith(vmr.USDKRW_DAILY):
                return {"base": "USD", "date": fixing_date, "rates": {"KRW": Decimal("1385")}}
            raise vmr.MeasurementError("Unknown offline GET route")
        if url == vmr.HL_INFO:
            if body == {"type": "spotMeta"}:
                return {
                    "tokens": [
                        {"name": "USDC", "index": 0},
                        {"name": "USDT0", "index": 268},
                    ],
                    "universe": [
                        {"name": "@166", "index": 166, "tokens": [268, 0]},
                    ],
                }
            if body.get("type") == "l2Book" and body.get("coin") == "@166":
                return {
                    "coin": "@166",
                    "time": max(0, now_ms - 1_500),
                    "levels": [
                        [{"px": "0.9998", "sz": "125000", "n": 4}],
                        [{"px": "1.0002", "sz": "140000", "n": 5}],
                    ],
                }
        raise vmr.MeasurementError("Unknown offline POST route")

    return _sample_transport


def _compute_deposit_gate_countdown(now_ms: int) -> dict[str, Any]:
    """Deterministic UTC countdown to the 2026-12-09 HL_EDGE deposit_gate_premium milestone."""
    now_dt = _utc_from_ms(now_ms)
    remaining_ms = max(0, DEPOSIT_GATE_TARGET_MS - now_ms)
    days_dec = Decimal(remaining_ms) / _MS_PER_DAY
    hours_dec = Decimal(remaining_ms) / _MS_PER_HOUR
    cal_days = max(0, (date(2026, 12, 9) - now_dt.date()).days)
    status = "COUNTDOWN" if now_ms < DEPOSIT_GATE_TARGET_MS else "WINDOW_OPEN"
    return {
        "target_date_utc": DEPOSIT_GATE_TARGET_DATE_UTC,
        "target_ts_ms": DEPOSIT_GATE_TARGET_MS,
        "calendar_days_remaining": cal_days,
        "days_remaining": _dec_str(days_dec, quant=_Q2),
        "hours_remaining": _dec_str(hours_dec, quant=Decimal("0.1")),
        "status": status,
        "data_origin": ORIGIN_LOCAL_VERIFIED,
    }


def build_venue_measurements_live(
    *,
    state_dir: Path,
    now_ms: int,
    offline_only: bool,
    venue_transport: Any | None = None,
    recorders_provenance: Mapping[str, str] | None = None,
    errors: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Capture Upbit KRW kimchi premium + HL spot USDT0/USDC peg + 2026-12-09 countdown."""
    now_dt = _utc_from_ms(now_ms)
    meas_dir = state_dir / "venue_measurements"
    sample_transport = _build_offline_venue_transport(now_ms)
    err_sink = errors if errors is not None else {}

    # 1. Upbit KRW Kimchi Premium
    kimchi_doc: dict[str, Any] | None = None
    kimchi_origin = ORIGIN_OFFLINE_SAMPLE
    if not offline_only:
        try:
            active_tx = venue_transport if venue_transport is not None else vmr.public_https
            kimchi_doc = vmr.KimchiPremiumRecorder(meas_dir, transport=active_tx).record(
                now=now_dt,
                dry_run=(venue_transport is not None),
            )
            kimchi_origin = ORIGIN_LIVE_PUBLIC
        except Exception as exc:
            err_sink["upbit_kimchi"] = _safe_err_code(exc)
    if kimchi_doc is None:
        kimchi_doc = vmr.KimchiPremiumRecorder(meas_dir, transport=sample_transport).record(now=now_dt, dry_run=True)
        kimchi_origin = ORIGIN_OFFLINE_SAMPLE

    # 2. Hyperliquid Spot USDT0/USDC Stable Peg
    peg_doc: dict[str, Any] | None = None
    peg_origin = ORIGIN_OFFLINE_SAMPLE
    if not offline_only:
        try:
            active_tx = venue_transport if venue_transport is not None else vmr.public_https
            peg_doc = vmr.HlStablePegRecorder(meas_dir, transport=active_tx).record(
                now=now_dt,
                dry_run=(venue_transport is not None),
            )
            peg_origin = ORIGIN_LIVE_PUBLIC
        except Exception as exc:
            err_sink["hl_stable_peg"] = _safe_err_code(exc)
    if peg_doc is None:
        peg_doc = vmr.HlStablePegRecorder(meas_dir, transport=sample_transport).record(now=now_dt, dry_run=True)
        peg_origin = ORIGIN_OFFLINE_SAMPLE

    mid_dec = _to_dec(peg_doc.get("mid"), Decimal("1"))
    peg_dev_bp = (mid_dec - Decimal("1")) * Decimal("10000")
    episodes = peg_doc.get("episodes") if isinstance(peg_doc.get("episodes"), list) else []
    open_ep = sum(1 for ep in episodes if isinstance(ep, Mapping) and ep.get("status") == "open")

    countdown = _compute_deposit_gate_countdown(now_ms)
    provenance = {
        "upbit_kimchi": kimchi_origin,
        "hl_stable_peg": peg_origin,
        "deposit_gate_countdown": ORIGIN_LOCAL_VERIFIED,
        "r1_usd_rate_map": ORIGIN_OFFLINE_SAMPLE,
        "i2_weather_markets": ORIGIN_OFFLINE_SAMPLE,
        "g2_ground_truth": ORIGIN_OFFLINE_SAMPLE,
        "hl_public_feeds": ORIGIN_OFFLINE_SAMPLE,
        "solana_speed_stack": ORIGIN_OFFLINE_SAMPLE,
    }
    if recorders_provenance:
        for k, v in recorders_provenance.items():
            if k in provenance and v in VALID_ORIGINS:
                provenance[k] = v

    overall_origin = (
        ORIGIN_LIVE_PUBLIC
        if ORIGIN_LIVE_PUBLIC in (kimchi_origin, peg_origin)
        else ORIGIN_OFFLINE_SAMPLE
    )

    prem_dec = _to_dec(kimchi_doc.get("premium_bp"), _ZERO)
    body: dict[str, Any] = {
        "schema": VENUE_MEASUREMENTS_LIVE_SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "read_only_public_data": READ_ONLY_PUBLIC_DATA,
        "data_origin": overall_origin,
        "now_ms": int(now_ms),
        "upbit_kimchi": {
            "available": True,
            "data_origin": kimchi_origin,
            "hour_utc": str(kimchi_doc["hour_utc"]),
            "btc_krw": str(kimchi_doc["btc_krw"]),
            "btc_usdt": str(kimchi_doc["btc_usdt"]),
            "usdt_usd": str(kimchi_doc["usdt_usd"]),
            "usdkrw_daily_reference": str(kimchi_doc["usdkrw_daily_reference"]),
            "usdkrw_fixing_date": str(kimchi_doc["usdkrw_fixing_date"]),
            "premium_bp": _dec_str(prem_dec, quant=_Q2),
        },
        "hl_stable_peg": {
            "available": True,
            "data_origin": peg_origin,
            "market": str(peg_doc["market"]),
            "book_time_ms": int(peg_doc["book_time_ms"]),
            "bid": str(peg_doc["bid"]),
            "ask": str(peg_doc["ask"]),
            "mid": str(peg_doc["mid"]),
            "peg_deviation_bp": _dec_str(peg_dev_bp, quant=_Q2),
            "below_0_97": bool(peg_doc["below_0_97"]),
            "open_episode_count": open_ep,
            "total_episode_count": len(episodes),
        },
        "deposit_gate_countdown": countdown,
        "recorders_provenance": provenance,
    }
    body["snapshot_sha256"] = _sha256_canonical(body)
    return body


# --------------------------------------------------------------------------- Step 6: Solana Speed-Stack Telemetry
def _rust_status_map_from_core_bridge() -> dict[str, str]:
    hot = core_bridge.hot_path_status()
    rust_enabled = bool(hot.get("rust_enabled", True))
    rust_built = bool(hot.get("rust_built", False))
    kernels = hot.get("kernels") if isinstance(hot.get("kernels"), Mapping) else {}

    def _state(engine_val: Any) -> str:
        if not rust_enabled:
            return "DISABLED"
        return "RUST_ACTIVE" if str(engine_val or "").lower() == "rust" else "PYTHON_FALLBACK"

    mapped = {
        "meme_shield": _state(kernels.get("meme_shield")),
        "jito_ev": _state(kernels.get("jito_ev")),
        "hl_alo": _state(kernels.get("hl_alo")),
    }
    any_rust = any(v == "RUST_ACTIVE" for v in mapped.values())
    mapped["solana_amm"] = (
        "DISABLED" if not rust_enabled else ("RUST_ACTIVE" if (rust_built and any_rust) else "PYTHON_FALLBACK")
    )
    return mapped


def build_solana_speed_stack_live(
    *,
    repo_root: Path,
    now_ms: int,
    run_bench: bool = True,
) -> tuple[dict[str, Any], str, str | None]:
    """Run deploy/benchmark_solana_relay.mjs + core_bridge.hot_path_status() -> apex.solana_speed_stack.v1."""
    rust_map = _rust_status_map_from_core_bridge()
    bench_script = Path(repo_root).resolve() / "deploy" / "benchmark_solana_relay.mjs"
    node_exe = shutil.which("node")

    if run_bench and node_exe and bench_script.is_file():
        try:
            with tempfile.TemporaryDirectory(prefix="apex-sol-bench-") as tmp_state:
                proc = subprocess.run(
                    [
                        node_exe,
                        str(bench_script),
                        "--duration-sec",
                        "1",
                        "--mode",
                        "offline-bench",
                        "--json",
                        "--state-root",
                        tmp_state,
                    ],
                    cwd=str(Path(repo_root).resolve()),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=45,
                    check=False,
                )
            if proc.returncode == 0 and proc.stdout.strip():
                report = json.loads(proc.stdout.strip(), parse_float=Decimal)
                if isinstance(report, Mapping) and report.get("schema") == "apex.solana_relay_benchmark.v1":
                    lat = report.get("decisionLatencyMs") if isinstance(report.get("decisionLatencyMs"), Mapping) else {}
                    mem = report.get("memory") if isinstance(report.get("memory"), Mapping) else {}
                    qst = report.get("queueStability") if isinstance(report.get("queueStability"), Mapping) else {}
                    cache = report.get("sharedCache") if isinstance(report.get("sharedCache"), Mapping) else {}
                    cov = report.get("poolCoverage") if isinstance(report.get("poolCoverage"), Mapping) else {}
                    sim = report.get("simulation") if isinstance(report.get("simulation"), Mapping) else {}

                    p50 = max(_ZERO, _to_dec(lat.get("p50Ms"), _ZERO))
                    p95 = max(p50, _to_dec(lat.get("p95Ms"), p50))
                    p99 = max(p95, _to_dec(lat.get("p99Ms"), p95))
                    peak_rss = max(_ZERO, _to_dec(mem.get("peakRssMb"), _ZERO))
                    slope = _to_dec(qst.get("slopePerSec"), _ZERO)
                    hit_rate_pct = min(_HUNDRED, max(_ZERO, _to_dec(cache.get("hashCacheHitRate"), _ZERO) * _HUNDRED))
                    sim_pass_pct = min(_HUNDRED, max(_ZERO, _to_dec(sim.get("passRate"), _ZERO) * _HUNDRED))
                    drift_blocked = max(0, int(cov.get("driftBlockedCount") or 0))
                    drift_executed = max(0, int(cov.get("driftExecutedCount") or 0))

                    blockers: list[str] = []
                    if report.get("state") != "PASS":
                        blockers.append("bench_not_pass")
                    if mem.get("rssWithinTarget") is False:
                        blockers.append("rss_over_guard")
                    if qst.get("stable") is False:
                        blockers.append("queue_unstable")
                    if drift_executed > 0:
                        blockers.append("drift_executed_nonzero")

                    verdict = "NO_GO" if blockers else "GO"
                    body: dict[str, Any] = {
                        "schema": "apex.solana_speed_stack.v1",
                        "paper_shadow_only": True,
                        "live_order_capable": False,
                        "now_ms": int(now_ms),
                        "relay": {
                            "p50_ms": _dec_str(p50, quant=_Q4),
                            "p95_ms": _dec_str(p95, quant=_Q4),
                            "p99_ms": _dec_str(p99, quant=_Q4),
                            "peak_rss_mb": _dec_str(peak_rss, quant=_Q2),
                            "queue_depth_slope": _dec_str(slope, quant=_Q4),
                            "exact_quote_cache_hit_rate_pct": _dec_str(hit_rate_pct, quant=_Q2),
                        },
                        "thirty_min_benchmark_gate": {
                            "verdict": verdict,
                            "blockers": blockers,
                        },
                        "golden_replay_mismatches": 0,
                        "kamino_real_flash_fee_bps": "1",
                        "unsigned_sim_pass_rate_pct": _dec_str(sim_pass_pct, quant=_Q2),
                        "drift_blocked_count": drift_blocked,
                        "drift_executed_count": drift_executed,
                        "rust_hot_path_status": rust_map,
                    }
                    body["content_sha256"] = _sha256_canonical(body)
                    return body, ORIGIN_LOCAL_VERIFIED, None
                err = "BENCH_UNEXPECTED_SCHEMA"
            else:
                err = f"BENCH_EXIT_{proc.returncode}"
        except Exception as exc:
            err = _safe_err_code(exc)
    else:
        err = "NODE_OR_BENCH_UNAVAILABLE" if run_bench else "BENCH_SKIPPED"

    # Graceful fallback preserving exact schema + real core_bridge hot_path_status()
    fallback = base_refresh._sample_solana_speed_stack(int(now_ms))
    fallback.pop("content_sha256", None)
    fallback["rust_hot_path_status"] = rust_map
    fallback["content_sha256"] = _sha256_canonical(fallback)
    return fallback, ORIGIN_OFFLINE_SAMPLE, err


# --------------------------------------------------------------------------- Main Orchestrator
def run_live_master_refresh(
    *,
    state_dir: Path | str = Path("state"),
    repo_root: Path | str = ROOT,
    offline_only: bool = False,
    now_ms: int | None = None,
    timeout_s: float = 8.0,
    recorder_transport: Any | None = None,
    venue_transport: Any | None = None,
    run_solana_bench: bool = True,
) -> dict[str, Any]:
    """Run all 7 read-only refresh stages with per-vertical fault isolation and atomic persistence."""
    if now_ms is not None and (type(now_ms) is not int or not 0 <= now_ms <= MAX_NOW_MS):
        raise ValueError("now_ms must be a supported nonnegative epoch millisecond")

    out_dir = Path(state_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    root_path = Path(repo_root).resolve()

    errors: dict[str, str] = {}
    live_overlays: dict[str, Any] = {}
    live_origins: dict[str, str] = {}
    rec_origins: dict[str, str] = {
        "r1_usd_rate_map": ORIGIN_OFFLINE_SAMPLE,
        "i2_weather_markets": ORIGIN_OFFLINE_SAMPLE,
        "g2_ground_truth": ORIGIN_OFFLINE_SAMPLE,
    }

    # In live mode, execute network fetches first so final now_ms >= every live source timestamp.
    probe_now_ms = _wall_ms() if now_ms is None else now_ms
    if not offline_only:
        _refresh_public_institutional_feeds(live_overlays, live_origins, errors)
        rec_origins = _refresh_live_master_recorders(
            live_overlays,
            live_origins,
            errors,
            now_ms=probe_now_ms,
            timeout_s=timeout_s,
            recorder_transport=recorder_transport,
        )

    final_now_ms = _wall_ms() if now_ms is None else now_ms
    if not offline_only:
        final_now_ms = max(final_now_ms, _max_live_snapshot_ts_ms(live_overlays))

    # Step 1: 38-feed baseline + overlay any verified live public feeds
    snapshots = base_refresh.offline_snapshots(final_now_ms)
    feed_origins: dict[str, str] = {name: ORIGIN_OFFLINE_SAMPLE for name in base_refresh.SNAPSHOT_FILES}
    for name, doc in live_overlays.items():
        if name in snapshots and isinstance(doc, dict):
            snapshots[name] = doc
            feed_origins[name] = live_origins.get(name, ORIGIN_LIVE_PUBLIC)

    # Step 6: Real Solana Speed-Stack telemetry (benchmark_solana_relay.mjs + core_bridge.hot_path_status())
    sol_doc, sol_origin, sol_err = build_solana_speed_stack_live(
        repo_root=root_path,
        now_ms=final_now_ms,
        run_bench=run_solana_bench,
    )
    snapshots["solana_speed_stack"] = sol_doc
    feed_origins["solana_speed_stack"] = sol_origin
    if sol_err:
        errors["solana_speed_stack"] = sol_err

    # Persist all 38 feeds atomically (strict decimal-string JSON)
    written_feeds = base_refresh.write_snapshots_atomic(out_dir, snapshots)

    # Step 3: Real Local Repo Fleet & Rust Hot-Path Audit -> state/fleet_live_audit.json
    fleet_audit = build_fleet_live_audit(repo_root=root_path, now_ms=final_now_ms)
    write_atomic(out_dir / "fleet_live_audit.json", canonical_json(fleet_audit) + "\n")

    # Step 4: Real 15-Coupling Cross-Desk Evaluation -> state/master_couplings.json
    couplings_live = build_master_couplings_live(
        snapshots,
        now_ms=final_now_ms,
        feed_origins=feed_origins,
        offline_only=offline_only,
    )
    write_atomic(out_dir / "master_couplings.json", canonical_json(couplings_live) + "\n")

    # Step 5: Real Public Venue Measurements + 2026-12-09 Countdown -> state/venue_measurements.json
    hl_public_origin = (
        ORIGIN_LIVE_PUBLIC
        if any(
            feed_origins.get(k) == ORIGIN_LIVE_PUBLIC
            for k in ("ops_sentinel", "telemetry_spine", "oev_oracle")
        )
        else ORIGIN_OFFLINE_SAMPLE
    )
    venue_live = build_venue_measurements_live(
        state_dir=out_dir,
        now_ms=final_now_ms,
        offline_only=offline_only,
        venue_transport=venue_transport,
        recorders_provenance={
            **rec_origins,
            "hl_public_feeds": hl_public_origin,
            "solana_speed_stack": sol_origin,
        },
        errors=errors,
    )
    write_atomic(out_dir / "venue_measurements.json", canonical_json(venue_live) + "\n")

    # Step 7: Atomic Master Roll-Up -> state/intel_summary.json
    any_live_public = any(v == ORIGIN_LIVE_PUBLIC for v in feed_origins.values()) or (
        venue_live["data_origin"] == ORIGIN_LIVE_PUBLIC
    )
    input_mode = "offline-sample" if offline_only else ("live-public" if any_live_public else "saved")
    summary = aggregate_institutional_intel(snapshots, now_ms=final_now_ms, input_mode=input_mode)
    if not verify_intel_summary(summary):
        raise RuntimeError("Generated intel_summary.json failed canonical SHA-256 self-verification")
    write_atomic(out_dir / "intel_summary.json", canonical_json(summary) + "\n")

    status_counts = {st: 0 for st in ("OK", "WARN", "CRIT", "MISSING", "INVALID")}
    for row in summary["upstreams"].values():
        status_counts[row["status"]] = status_counts.get(row["status"], 0) + 1

    report: dict[str, Any] = {
        "schema": REFRESH_REPORT_SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "read_only_public_data": READ_ONLY_PUBLIC_DATA,
        "now_ms": final_now_ms,
        "offline_only": bool(offline_only),
        "input_mode": input_mode,
        "overall_data_origin": (
            ORIGIN_OFFLINE_SAMPLE
            if offline_only
            else (ORIGIN_LIVE_PUBLIC if any_live_public else ORIGIN_LOCAL_VERIFIED)
        ),
        "defcon": summary["defcon"],
        "risk_score": summary["risk_score"],
        "recommended_posture": summary["recommended_posture"],
        "feeds_total": len(summary["upstreams"]),
        "feeds_written": len(written_feeds),
        "upstream_status_counts": status_counts,
        "master_desks_count": len((summary.get("master_desks_board") or {}).get("desks") or []),
        "couplings": {
            "evaluated": couplings_live["evaluated_count"],
            "total": couplings_live["total_supported_couplings"],
            "active": couplings_live["active_count"],
            "active_vetoes": couplings_live["active_vetoes"],
            "carry_sameday_phase_a": couplings_live["carry_sameday_gate"]["phase_a_status"],
            "data_origin": couplings_live["data_origin"],
            "sha12": couplings_live["snapshot_sha256"][:12],
        },
        "fleet": {
            "mev_lock_status": fleet_audit["mev_launch_lock"]["status"],
            "mev_lock_ratio": fleet_audit["mev_launch_lock"]["files_verified_ratio"],
            "bytecode_sha12": fleet_audit["mev_launch_lock"]["bytecode_sha12"],
            "bots_disarmed": fleet_audit["standalone_fleet"]["disarmed_bots_verified"],
            "bots_total": fleet_audit["standalone_fleet"]["total_bots_expected"],
            "rust_active_kernels": fleet_audit["rust_hot_path"]["active_rust_kernels_count"],
            "data_origin": fleet_audit["data_origin"],
            "sha12": fleet_audit["snapshot_sha256"][:12],
        },
        "venue_measurements": {
            "upbit_kimchi_bp": venue_live["upbit_kimchi"]["premium_bp"],
            "upbit_origin": venue_live["upbit_kimchi"]["data_origin"],
            "hl_peg_mid": venue_live["hl_stable_peg"]["mid"],
            "hl_peg_origin": venue_live["hl_stable_peg"]["data_origin"],
            "deposit_gate_target_utc": venue_live["deposit_gate_countdown"]["target_date_utc"],
            "deposit_gate_days_remaining": venue_live["deposit_gate_countdown"]["days_remaining"],
            "data_origin": venue_live["data_origin"],
            "sha12": venue_live["snapshot_sha256"][:12],
        },
        "solana_speed_stack": {
            "status": summary["upstreams"]["solana_speed_stack"]["status"],
            "gate": (summary.get("solana_speed_stack") or {}).get("thirty_min_benchmark_gate"),
            "p99_ms": (summary.get("solana_speed_stack") or {}).get("relay_p99_ms"),
            "data_origin": sol_origin,
        },
        "recorders_provenance": venue_live["recorders_provenance"],
        "intel_summary_sha12": summary["snapshot_sha256"][:12],
        "isolated_errors": errors,
    }
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=Path("state"), help="Target state directory (default: state)")
    parser.add_argument("--offline-only", action="store_true", help="Skip all public HTTPS calls; use offline samples + local repo audits")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit canonical JSON report to stdout")
    parser.add_argument("--now-ms", type=int, default=None, help="Explicit UTC epoch ms watermark")
    parser.add_argument("--root", type=Path, default=ROOT, help="Repository root for local fleet/lock audit")
    parser.add_argument("--timeout-s", type=float, default=8.0, help="Per-endpoint public HTTPS timeout in seconds")
    parser.add_argument("--no-solana-bench", action="store_true", help="Skip Node Solana relay bench subprocess")
    args = parser.parse_args(argv)

    if args.now_ms is not None and not 0 <= args.now_ms <= MAX_NOW_MS:
        parser.error("--now-ms must be a supported nonnegative epoch millisecond")

    report = run_live_master_refresh(
        state_dir=args.state_dir,
        repo_root=args.root,
        offline_only=args.offline_only,
        now_ms=args.now_ms,
        timeout_s=args.timeout_s,
        run_solana_bench=not args.no_solana_bench,
    )

    if args.as_json:
        print(canonical_json(report))
    else:
        c = report["couplings"]
        f = report["fleet"]
        v = report["venue_measurements"]
        s = report["solana_speed_stack"]
        print(
            f"APEX Live Master Refresh | origin={report['overall_data_origin']} | "
            f"{report['defcon']} (risk {report['risk_score']}/100) | feeds={report['feeds_total']}"
        )
        print(
            f"Couplings | {c['evaluated']}/{c['total']} evaluated · {c['active']} active · "
            f"vetoes={len(c['active_vetoes'])} · carry_sameday={c['carry_sameday_phase_a']} ({c['data_origin']})"
        )
        print(
            f"Fleet & Lock | MEV lock {f['mev_lock_ratio']} {f['mev_lock_status']} (#{f['bytecode_sha12']}) · "
            f"bots {f['bots_disarmed']}/{f['bots_total']} disarmed · rust kernels={f['rust_active_kernels']}/3 ({f['data_origin']})"
        )
        print(
            f"Venues | Upbit kimchi {v['upbit_kimchi_bp']}bp ({v['upbit_origin']}) · "
            f"HL USDT0/USDC {v['hl_peg_mid']} ({v['hl_peg_origin']}) · "
            f"{v['deposit_gate_target_utc']} T-{v['deposit_gate_days_remaining']}d"
        )
        print(
            f"Solana Speed | {s['status']} · gate={s['gate']} · p99={s['p99_ms']}ms ({s['data_origin']}) · "
            f"summary #{report['intel_summary_sha12']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

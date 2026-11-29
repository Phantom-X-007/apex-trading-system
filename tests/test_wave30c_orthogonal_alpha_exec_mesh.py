"""Comprehensive tests for Wave 30-C: Orthogonal Alpha x Meta-Labeling x Regime x Execution-Alpha Mesh (Pure Lane A)."""
from __future__ import annotations

import ast
import copy
import hashlib
import json
from dataclasses import replace
from decimal import Decimal as D, localcontext
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import alpha_combiner_engine as combiner
from apex import execution_alpha_optimizer as exec_opt
from apex import orthogonal_alpha_exec_mesh as mesh
from apex import regime_detector_engine as reg_eng
from apex.replay_harness import prove_causality
from apex.strategies import meta_labeling_filter as mlf
from apex.strategies import orthogonal_factors as orth_fac

NOW_MS = mesh.SAMPLE_NOW_MS
EVM_ADDR = "0xAbCdEf0123456789aBcDeF0123456789AbCdEf01"


def _sample(**overrides):
    data = mesh.build_offline_sample_mesh_inputs(now_ms=NOW_MS)
    data.update(overrides)
    return data


def _rehash(doc: dict) -> dict:
    body = {k: v for k, v in doc.items() if k != "snapshot_sha256"}
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return {**body, "snapshot_sha256": hashlib.sha256(raw.encode("ascii")).hexdigest()}


def _has_any_float(obj: object) -> bool:
    if type(obj) is float:
        return True
    if isinstance(obj, dict):
        return any(_has_any_float(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_any_float(v) for v in obj)
    return False


# ---------------------------------------------------------------------------
# 1. Constitutional Lane-A safety, zero live imports & precision isolation
# ---------------------------------------------------------------------------


def test_constitutional_flags_and_ast_zero_live_network_or_clock_imports() -> None:
    assert mesh.PAPER_SHADOW_ONLY is True
    assert mesh.LIVE_ORDER_CAPABLE is False
    assert mesh.THREE_PLANE_ISOLATED is True
    assert mesh.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert mesh.SCHEMA == "apex.orthogonal_alpha_exec_mesh.v1"

    src = Path(mesh.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)

    banned_roots = {
        "socket", "ssl", "urllib", "http", "requests", "httpx", "aiohttp",
        "websocket", "websockets", "ccxt", "hyperliquid", "eth_account",
        "web3", "solana", "solders", "subprocess", "time", "datetime",
    }
    assert not {m for m in imported if m.split(".")[0] in banned_roots}
    assert not any(m == "apex.live" or m.startswith("apex.live.") for m in imported)
    for token in ("time.time", "datetime.now", "utcnow", "os.environ", "getenv"):
        assert token not in src


def test_decimal_precision_isolation_and_determinism() -> None:
    sample = _sample()
    snap1 = mesh.build_orthogonal_alpha_exec_mesh_snapshot(**sample)
    with localcontext() as ambient:
        ambient.prec = 4
        snap2 = mesh.build_orthogonal_alpha_exec_mesh_snapshot(**sample)
    assert snap1 == snap2
    assert snap1["snapshot_sha256"] == snap2["snapshot_sha256"]
    assert mesh.verify_orthogonal_alpha_exec_mesh_snapshot(snap1) is True


# ---------------------------------------------------------------------------
# 2. All 5 Pipeline Stages End-to-End Verification
# ---------------------------------------------------------------------------


def test_stage1_orthogonal_factor_decomposition_removes_collinearity_and_runs_ledoit_wolf() -> None:
    res = mesh.evaluate_alpha_exec_pipeline(**_sample())
    s1 = res["stage_1_orthogonal_factors"]

    assert s1["status"] == "OK"
    assert s1["ledoit_wolf_enabled"] is True
    assert D("0") <= s1["ledoit_wolf_shrinkage_intensity"] <= D("1")
    assert s1["condition_number_after"] <= s1["condition_number_before"] + D("0.0001")
    assert s1["effective_rank"] > D("1")
    # Collinear duplicate sleeve (`trend_momentum_dup = 2 * funding_carry`) is collapsed to exact 0!
    assert "trend_momentum_dup" in s1["eliminated_collinear_signals"]
    assert s1["max_abs_corr_before"] == D("1.00000000")
    assert s1["max_abs_corr_after"] == D("0.00000000")
    # Closed family rejected cleanly before orthogonalization.
    assert "retired_meme_beta" in s1["rejected_closed_families"]
    assert "retired_meme_beta" not in s1["priority_order"]

    # Opt-in derived factor sleeves injection works causally too.
    cfg_derived = mesh.AlphaExecMeshConfig(include_derived_factor_sleeves=True)
    res_derived = mesh.evaluate_alpha_exec_pipeline(**_sample(cfg=cfg_derived))
    assert "orth_residual_mom" in res_derived["stage_1_orthogonal_factors"]["priority_order"]
    assert "orth_idio_low_vol" in res_derived["stage_1_orthogonal_factors"]["priority_order"]
    assert res_derived["stage_1_orthogonal_factors"]["max_abs_corr_after"] == D("0.00000000")


def test_stage2_regime_conditioning_and_box_stress_scaling() -> None:
    calm = mesh.evaluate_alpha_exec_pipeline(
        **mesh.build_offline_sample_mesh_inputs(
            now_ms=NOW_MS,
            scenario=reg_eng.REGIME_TRENDING_CALM,
            box_stress_bp=D("20"),
        )
    )
    crisis = mesh.evaluate_alpha_exec_pipeline(
        **mesh.build_offline_sample_mesh_inputs(
            now_ms=NOW_MS,
            scenario=reg_eng.REGIME_LIQUIDITY_CRUNCH,
            box_stress_bp=D("20"),
        )
    )
    box_stress = mesh.evaluate_alpha_exec_pipeline(
        **mesh.build_offline_sample_mesh_inputs(
            now_ms=NOW_MS,
            scenario=reg_eng.REGIME_TRENDING_CALM,
            box_stress_bp=D("160"),
        )
    )

    s2_calm = calm["stage_2_regime_conditioning"]
    s2_crisis = crisis["stage_2_regime_conditioning"]
    s2_box = box_stress["stage_2_regime_conditioning"]

    assert s2_calm["regime_fail_closed"] is False
    assert s2_calm["box_stress_state"] == "NORMAL"
    assert s2_calm["box_stress_multiplier"] == D("1.0000")

    # Liquidity crunch / crisis cuts alpha multiplier and gross cap tightly.
    assert s2_crisis["regime"] in (reg_eng.REGIME_LIQUIDITY_CRUNCH, reg_eng.REGIME_CORRELATION_CRISIS)
    assert s2_crisis["regime_alpha_multiplier"] < s2_calm["regime_alpha_multiplier"]
    assert s2_crisis["effective_gross_cap_multiplier"] < s2_calm["effective_gross_cap_multiplier"]

    # Box stress >= 100 bp smoothly cuts leverage and upgrades DEFCON.
    assert s2_box["box_stress_state"] == "STRESS"
    assert s2_box["box_stress_multiplier"] < D("1.0000")
    assert s2_box["regime_alpha_multiplier"] < s2_calm["regime_alpha_multiplier"]
    assert s2_box["effective_defcon"] in ("DEFCON_3_ELEVATED", "DEFCON_2_SEVERE")


def test_stage3_meta_labeling_purges_future_events_and_cuts_low_conviction_noise() -> None:
    sample = _sample()
    # Inject unresolved / future-embargoed meta records: MUST be purged strictly!
    future_recs = list(sample["meta_calibration_history"]) + [
        mesh.MetaCalibrationRecord(
            entry_ts_ms=NOW_MS - 3_600_000,
            resolved_ts_ms=NOW_MS + 60_000,  # future resolution -> purged!
            raw_probability=D("0.90"),
            realized_label=1,
        ),
        mesh.MetaCalibrationRecord(
            entry_ts_ms=NOW_MS - 3_600_000,
            resolved_ts_ms=NOW_MS - 1_000,  # within embargo when meta_embargo_ms = 60_000 -> purged!
            raw_probability=D("0.85"),
            realized_label=1,
        ),
    ]
    cfg = mesh.AlphaExecMeshConfig(meta_embargo_ms=60_000)
    res = mesh.evaluate_alpha_exec_pipeline(**_sample(meta_calibration_history=future_recs, cfg=cfg))
    s3 = res["stage_3_meta_labeling"]

    assert s3["n_purged_train_events"] == len(sample["meta_calibration_history"])
    assert s3["n_excluded_events"] == 2
    assert s3["calibration_method"] == "platt_l2_logistic"
    # ARB has candidate_meta_prob = 0.40 -> calibrated below 0.52 -> cut cleanly to 0!
    assert "ARB" in s3["low_conviction_filtered_assets"]
    assert s3["meta_sizes"]["ARB"] == D("0.000000")
    assert s3["meta_conditioned_scores"]["ARB"] == D("0.00000000")
    # High-conviction BTC passes with substantial size.
    assert s3["meta_sizes"]["BTC"] > D("0.500000")
    assert s3["calibrated_probs"]["BTC"] > s3["calibrated_probs"]["ARB"]


def test_stage4_alpha_combiner_ic_weights_closed_family_rejection_and_caps() -> None:
    sample = _sample()
    # Add a negative-IC family to signal_history & observations and verify min_ic_floor gates it.
    sig_ts = NOW_MS - 30_000
    obs = list(sample["signal_observations"]) + [
        combiner.SignalObservation("bad_ic_family", a, D(v), D("0.9"), sig_ts)
        for a, v in (("BTC", "-2.0"), ("ETH", "1.5"), ("SOL", "2.1"), ("HYPE", "-1.8"), ("ARB", "0.9"), ("DOGE", "1.6"))
    ]
    t0 = NOW_MS - 3 * 3_600_000
    t1 = NOW_MS - 2 * 3_600_000
    t2 = NOW_MS - 1 * 3_600_000
    sig_hist = [
        {
            "ts_ms": t0,
            "signals": {
                **sample["signal_history"][0]["signals"],
                "bad_ic_family": {"BTC": D("-2"), "ETH": D("-1"), "SOL": D("2"), "HYPE": D("-2"), "DOGE": D("2")},
            },
        },
        {
            "ts_ms": t1,
            "signals": {
                **sample["signal_history"][1]["signals"],
                "bad_ic_family": {"BTC": D("-2"), "ETH": D("-1"), "SOL": D("2"), "HYPE": D("-2"), "DOGE": D("2")},
            },
        },
    ]
    res = mesh.evaluate_alpha_exec_pipeline(**_sample(signal_observations=obs, signal_history=sig_hist))
    s4 = res["stage_4_alpha_combiner"]

    assert "retired_meme_beta" in s4["rejected_closed_families"]
    assert "bad_ic_family" in s4["ic_gated_families"]
    assert s4["effective_signal_weights"]["bad_ic_family"] == D("0.00000000")
    assert s4["ic_attribution"]["pairs_considered"] == 2
    assert s4["ic_attribution"]["by_signal"]["bad_ic_family"]["mean_spearman_ic"] < D("0")
    assert s4["effective_signal_weights"]["funding_carry"] > D("0")
    # Exact Decimal risk caps hold.
    pm = s4["portfolio_metrics"]
    assert pm["gross_leverage"] <= pm["effective_max_gross"]
    assert abs(pm["net_exposure"]) <= pm["effective_max_abs_net"]
    for w in s4["pre_gate_target_weights"].values():
        assert abs(w) <= pm["effective_max_asset_weight"]


# ---------------------------------------------------------------------------
# 3. Stage 5: Negative-Net-of-Cost Trade Filtering & Alpha Half-Life Decay
# ---------------------------------------------------------------------------


def test_stage5_execution_alpha_cost_gate_rejects_negative_net_of_cost_trades_and_approves_positive() -> None:
    sample = _sample(
        current_weights={},  # fresh opening book so every active signal is an entry trade
        expected_alpha_bps_override={
            "BTC": D("40"),    # strong positive alpha -> clears tight BTC spread easily
            "ETH": D("35"),    # strong positive alpha -> approved
            "SOL": D("3"),     # tiny alpha < round-trip execution cost -> REJECTED!
            "HYPE": D("-5"),   # negative expected alpha -> REJECTED!
            "DOGE": D("15"),   # wide 14 bps spread + thin $3k book -> shortfall > 15 bps -> REJECTED!
        },
    )
    res = mesh.evaluate_alpha_exec_pipeline(**sample)
    s5 = res["stage_5_execution_alpha_gate"]
    by_asset = {d["asset"]: d for d in s5["order_decisions"]}

    assert by_asset["BTC"]["approved"] is True
    assert by_asset["BTC"]["net_alpha_bps"] > D("0")
    assert by_asset["BTC"]["selected_style"] == exec_opt.STYLE_POST_ONLY_MAKER_CHASE
    assert by_asset["BTC"]["savings_vs_ioc_bps"] > D("0")
    assert res["final_target_weights"]["BTC"] != D("0")

    # SOL (3 bps edge vs higher cost), HYPE (-5 bps), and DOGE (high shortfall) rejected before bleeding fees!
    for rej_asset in ("SOL", "HYPE", "DOGE"):
        if rej_asset in by_asset:
            assert by_asset[rej_asset]["approved"] is False
            assert res["final_target_weights"][rej_asset] == D("0")
            assert by_asset[rej_asset]["fee_bleed_avoided_usd"] > D("0")

    assert s5["approved_order_count"] >= 2
    assert s5["rejected_cost_gate_count"] >= 2
    assert s5["total_fee_bleed_avoided_usd"] > D("0")


def test_stage5_short_alpha_half_life_decay_rejects_slow_passive_chase() -> None:
    # Marginal 12 bps alpha: approved with long 3600s half-life, rejected with fast 15s half-life!
    long_hl_prof = mesh.AssetExecutionProfile(
        "BTC", D("2.0"), D("400000"), D("5.0"), D("0.00"), D("0.4"), D("45"), NOW_MS - 1_000, alpha_half_life_s=D("3600")
    )
    short_hl_prof = replace(long_hl_prof, alpha_half_life_s=D("15"))

    base = _sample(current_weights={}, expected_alpha_bps_override={"BTC": D("12")})
    profs_long = dict(base["execution_profiles"], BTC=long_hl_prof)
    profs_short = dict(base["execution_profiles"], BTC=short_hl_prof)

    r_long = mesh.evaluate_alpha_exec_pipeline(**{**base, "execution_profiles": profs_long})
    r_short = mesh.evaluate_alpha_exec_pipeline(**{**base, "execution_profiles": profs_short})

    d_long = next(d for d in r_long["stage_5_execution_alpha_gate"]["order_decisions"] if d["asset"] == "BTC")
    d_short = next(d for d in r_short["stage_5_execution_alpha_gate"]["order_decisions"] if d["asset"] == "BTC")

    assert d_long["approved"] is True
    assert d_short["half_life_decay_bps"] > d_long["half_life_decay_bps"]
    assert d_short["net_alpha_bps"] < d_long["net_alpha_bps"]
    assert d_short["approved"] is False
    assert r_short["final_target_weights"]["BTC"] == D("0")


# ---------------------------------------------------------------------------
# 4. Hard Safety Invariant: reduce_only / HALT / FLATTEN Immunity
# ---------------------------------------------------------------------------


def test_flatten_never_blocked_even_under_crisis_negative_alpha_low_conviction_and_stale_telemetry() -> None:
    open_positions = {
        "BTC": D("0.040000"),
        "ETH": D("-0.030000"),
        "SOL": D("0.025000"),
    }
    # Deliberately corrupt regime bars (stale!), box stress (NaN!), meta probs (0.05!),
    # expected alpha (-100 bps!), and execution profiles (missing + stale!).
    sample = _sample(
        current_weights=open_positions,
        return_frames=[{"close_ts_ms": NOW_MS - 10 * 3_600_000, "returns": {"BTC": D("0.01"), "ETH": D("0.01"), "SOL": D("0.01")}}],
        box_stress_bp=D("NaN"),
        candidate_meta_probs={"BTC": D("0.05"), "ETH": D("0.05"), "SOL": D("0.05")},
        expected_alpha_bps_override={"BTC": D("-100"), "ETH": D("-100"), "SOL": D("-100")},
        execution_profiles={
            # BTC stale, ETH valid with huge spread, SOL missing completely!
            "BTC": mesh.AssetExecutionProfile("BTC", D("20"), D("1000"), D("50"), D("0.8"), D("20"), D("30"), NOW_MS - 999_999),
            "ETH": mesh.AssetExecutionProfile("ETH", D("40"), D("1000"), D("50"), D("-0.8"), D("20"), D("30"), NOW_MS - 1_000),
        },
        action_mode="FLATTEN",
    )
    res = mesh.evaluate_alpha_exec_pipeline(**sample)

    assert res["action_mode"] == "FLATTEN"
    assert res["reduce_only_exempt"] is True
    assert res["stage_4_alpha_combiner"]["effective_defcon"] == "DEFCON_1_EMERGENCY"
    for asset in open_positions:
        assert res["final_target_weights"][asset] == D("0.000000")
        assert res["final_delta_weights"][asset] == -open_positions[asset]

    decs = {d["asset"]: d for d in res["stage_5_execution_alpha_gate"]["order_decisions"]}
    for asset in open_positions:
        assert decs[asset]["approved"] is True
        assert decs[asset]["reduce_only_exempt"] is True
        assert decs[asset]["safety_override"] is True
        assert decs[asset]["selected_style"] == exec_opt.STYLE_IOC_IMMEDIATE_ESCALATE
        assert decs[asset]["recommended_clip_count"] == 1
        assert decs[asset]["recommended_chase_timeout_s"] == D("0")


@pytest.mark.parametrize("mode", ["HALT", "REDUCE_ONLY"])
def test_halt_and_reduce_only_block_new_risk_while_never_blocking_risk_reductions(mode: str) -> None:
    # BTC is currently long +0.04; SOL is flat (0.0); DOGE is long +0.03 with strong negative signal (wants to reduce/exit).
    curr = {"BTC": D("0.040000"), "DOGE": D("0.030000")}
    sample = _sample(
        current_weights=curr,
        candidate_meta_probs={"BTC": D("0.10"), "ETH": D("0.90"), "SOL": D("0.90"), "HYPE": D("0.90"), "ARB": D("0.90"), "DOGE": D("0.10")},
        expected_alpha_bps_override={"BTC": D("-50"), "ETH": D("80"), "SOL": D("80"), "HYPE": D("80"), "DOGE": D("-50")},
        action_mode=mode,
    )
    res = mesh.evaluate_alpha_exec_pipeline(**sample)

    # Zero new openings or expansions!
    for flat_asset in ("ETH", "SOL", "HYPE", "ARB"):
        assert res["final_target_weights"][flat_asset] == D("0.000000")

    # Open positions strictly reduce or hold (never increase |w|, never flip sign).
    for asset, cur_w in curr.items():
        new_w = res["final_target_weights"][asset]
        assert abs(new_w) <= abs(cur_w)
        assert new_w * cur_w >= D("0")

    # DOGE had strong negative alpha against long +0.03 -> reduces cleanly and is NOT blocked by -50 bps cost gate or 0.10 meta prob!
    assert abs(res["final_target_weights"]["DOGE"]) < abs(curr["DOGE"])
    doge_dec = next(d for d in res["stage_5_execution_alpha_gate"]["order_decisions"] if d["asset"] == "DOGE")
    assert doge_dec["approved"] is True
    assert doge_dec["reduce_only_exempt"] is True


def test_per_asset_reduce_only_flag_blocks_expansion_and_exempts_reduction() -> None:
    # BTC is currently long +0.02 with positive signal (wants expansion) -> clamped!
    # DOGE is currently long +0.03 with negative signal (wants reduction) -> exempt from low meta prob & negative alpha!
    curr = {"BTC": D("0.020000"), "DOGE": D("0.030000")}
    sample = _sample(
        current_weights=curr,
        reduce_only_assets=("BTC", "DOGE"),
        candidate_meta_probs={"BTC": D("0.90"), "ETH": D("0.80"), "SOL": D("0.80"), "HYPE": D("0.80"), "ARB": D("0.80"), "DOGE": D("0.05")},
        expected_alpha_bps_override={"BTC": D("60"), "ETH": D("40"), "DOGE": D("-40")},
        action_mode="NORMAL",
    )
    res = mesh.evaluate_alpha_exec_pipeline(**sample)
    # BTC cannot expand past +0.02 (and stays <= +0.02, same sign or 0).
    assert D("0") <= res["final_target_weights"]["BTC"] <= curr["BTC"]
    # DOGE reduces cleanly and bypasses cost gate despite -40 bps alpha & 0.05 meta prob.
    assert D("0") <= res["final_target_weights"]["DOGE"] < curr["DOGE"]
    doge_dec = next(d for d in res["stage_5_execution_alpha_gate"]["order_decisions"] if d["asset"] == "DOGE")
    assert doge_dec["approved"] is True
    assert doge_dec["reduce_only_exempt"] is True


# ---------------------------------------------------------------------------
# 5. Fail-Closed NaN / Inf / Stale / Future / Missing Telemetry Rejection
# ---------------------------------------------------------------------------


def test_fail_closed_on_nan_stale_future_and_missing_telemetry() -> None:
    # 5a. Stale regime bars -> fail_closed = True, 0 new risk!
    stale_frames = reg_eng.synthetic_return_frames(
        reg_eng.REGIME_TRENDING_CALM,
        assets=("BTC", "ETH", "SOL", "HYPE", "ARB", "DOGE"),
        n_bars=25,
        end_close_ms=NOW_MS - 3 * 3_600_000,  # 3h stale > 1h max_bar_age_ms
        bar_interval_ms=3_600_000,
    )
    res_stale_reg = mesh.evaluate_alpha_exec_pipeline(**_sample(current_weights={}, return_frames=stale_frames))
    assert res_stale_reg["fail_closed"] is True
    assert res_stale_reg["stage_2_regime_conditioning"]["regime"] == reg_eng.REGIME_UNDETERMINED
    assert all(w == D("0") for w in res_stale_reg["final_target_weights"].values())

    # 5b. NaN in return_frames -> fail_closed = True, 0 new risk!
    nan_frames = copy.deepcopy(_sample()["return_frames"])
    nan_frames[-2]["returns"]["BTC"] = D("NaN")
    res_nan_ret = mesh.evaluate_alpha_exec_pipeline(**_sample(current_weights={}, return_frames=nan_frames))
    assert res_nan_ret["fail_closed"] is True
    assert all(w == D("0") for w in res_nan_ret["final_target_weights"].values())

    # 5c. NaN / stale / future / raw-float signal observations rejected cleanly!
    bad_obs = [
        combiner.SignalObservation("funding_carry", "BTC", D("NaN"), D("0.9"), NOW_MS - 1_000),
        combiner.SignalObservation("funding_carry", "ETH", D("1.5"), D("0.9"), NOW_MS + 60_000),   # future
        combiner.SignalObservation("funding_carry", "SOL", D("1.5"), D("0.9"), NOW_MS - 9_999_999),  # stale
        combiner.SignalObservation("funding_carry", "HYPE", 1.25, D("0.9"), NOW_MS - 1_000),       # raw float
    ]
    res_bad_sig = mesh.evaluate_alpha_exec_pipeline(**_sample(current_weights={}, signal_observations=bad_obs))
    reasons = {r["reason"] for r in res_bad_sig["rejections"]}
    assert "non_finite_number" in reasons
    assert "future_signal" in reasons
    assert "stale_signal" in reasons
    assert "raw_float_rejected_exact_decimal_required" in reasons
    assert all(w == D("0") for w in res_bad_sig["final_target_weights"].values())

    # 5d. NaN vol_by_asset & NaN candidate_meta_probs fail closed for affected assets!
    bad_vols = dict(_sample()["vol_by_asset"], BTC=D("NaN"), ETH=D("0"))
    bad_meta = dict(_sample()["candidate_meta_probs"], HYPE=D("NaN"))
    res_bad_vm = mesh.evaluate_alpha_exec_pipeline(
        **_sample(current_weights={}, vol_by_asset=bad_vols, candidate_meta_probs=bad_meta)
    )
    assert res_bad_vm["final_target_weights"]["BTC"] == D("0")
    assert res_bad_vm["final_target_weights"]["ETH"] == D("0")
    assert res_bad_vm["final_target_weights"]["HYPE"] == D("0")

    # 5e. Stale / NaN / missing execution profile rejects new risk fail-closed!
    base_profs = dict(_sample()["execution_profiles"])
    base_profs["BTC"] = replace(base_profs["BTC"], timestamp_ms=NOW_MS - 500_000)  # stale > 60s
    base_profs["ETH"] = replace(base_profs["ETH"], spread_bps=D("NaN"))           # NaN
    base_profs.pop("HYPE", None)                                                  # missing
    res_bad_exec = mesh.evaluate_alpha_exec_pipeline(
        **_sample(current_weights={}, execution_profiles=base_profs, expected_alpha_bps_override={"BTC": D("50"), "ETH": D("50"), "HYPE": D("50")})
    )
    assert res_bad_exec["final_target_weights"]["BTC"] == D("0")
    assert res_bad_exec["final_target_weights"]["ETH"] == D("0")
    assert res_bad_exec["final_target_weights"]["HYPE"] == D("0")
    assert res_bad_exec["stage_5_execution_alpha_gate"]["rejected_telemetry_count"] >= 3

    # 5f. Invalid structural inputs raise MeshValidationError!
    with pytest.raises(mesh.MeshValidationError):
        mesh.evaluate_alpha_exec_pipeline(**_sample(now_ms=True))  # type: ignore[arg-type]
    with pytest.raises(mesh.MeshValidationError):
        mesh.evaluate_alpha_exec_pipeline(**_sample(action_mode="YOLO"))


# ---------------------------------------------------------------------------
# 6. `prefix_sha256` Causality Proof + Leaky Negative Control + Replay Harness
# ---------------------------------------------------------------------------


def test_prefix_sha256_causality_and_leaky_negative_control() -> None:
    proof = mesh.prove_alpha_exec_causality(seed=7, include_negative_control=True)
    assert proof["passed"] is True
    assert proof["causal_passed"] is True
    assert proof["offending_index"] is None
    assert proof["cuts_checked"] == 4
    assert len(proof["prefix_sha256"]) == 4
    assert all(len(h) == 64 for h in proof["prefix_sha256"].values())
    # Built-in leaky negative control MUST catch future lookahead!
    assert proof["negative_control_checked"] is True
    assert proof["negative_control_caught_leak"] is True
    assert proof["negative_control_offending_index"] is not None

    # Direct custom leaky function fails immediately.
    timeline = mesh.build_offline_sample_mesh_timeline(n_steps=4)

    def leaky_fn(seq):
        base = mesh.alpha_exec_mesh_digest_series(seq)
        tail_sum = sum(base)
        return [d ^ (tail_sum & 0xFFFF) for d in base]

    leaky_proof = mesh.prove_alpha_exec_causality(frames=timeline, fn=leaky_fn, include_negative_control=False)
    assert leaky_proof["passed"] is False
    assert leaky_proof["offending_index"] == 0

    # Also prove directly via APEX's canonical `apex.replay_harness.prove_causality`!
    replay_res = prove_causality(mesh.alpha_exec_mesh_digest_series, timeline, cuts=[1, 2, 3], seed=3)
    assert replay_res["passed"] is True
    assert replay_res["offending_index"] is None


# ---------------------------------------------------------------------------
# 7. Viewer Safety, 0x Address Masking, Three-Plane Isolation & Tamper Proof
# ---------------------------------------------------------------------------


def test_viewer_safe_snapshot_zero_floats_masking_isolation_and_tamper_detection() -> None:
    snap = mesh.build_orthogonal_alpha_exec_mesh_snapshot(
        **_sample(),
        metadata={"note": f"wallet {EVM_ADDR} paper check"},
    )
    assert mesh.verify_orthogonal_alpha_exec_mesh_snapshot(snap) is True
    assert snap["schema"] == "apex.orthogonal_alpha_exec_mesh.v1"
    assert snap["paper_shadow_only"] is True
    assert snap["live_order_capable"] is False

    # Strict RFC-8259 JSON round-trip with ZERO Python floats and ZERO raw 0x addresses!
    encoded = json.dumps(snap, sort_keys=True, allow_nan=False)
    assert EVM_ADDR not in encoded
    assert "0xAbCd...Ef01" in encoded
    decoded = json.loads(encoded)
    assert not _has_any_float(decoded)
    assert mesh.verify_orthogonal_alpha_exec_mesh_snapshot(decoded) is True

    # Tamper detection: single-field mutation fails verification.
    tampered = copy.deepcopy(decoded)
    tampered["action_mode"] = "FLATTEN"
    assert mesh.verify_orthogonal_alpha_exec_mesh_snapshot(tampered) is False

    # Tampered safety flag fails EVEN when rehashed!
    bad_flag = copy.deepcopy(decoded)
    bad_flag["live_order_capable"] = True
    assert mesh.verify_orthogonal_alpha_exec_mesh_snapshot(_rehash(bad_flag)) is False

    # Injected raw 0x address fails EVEN when rehashed!
    bad_addr = copy.deepcopy(decoded)
    bad_addr["metadata"] = {"note": EVM_ADDR}
    assert mesh.verify_orthogonal_alpha_exec_mesh_snapshot(_rehash(bad_addr)) is False

    # Injected Python float fails EVEN when rehashed!
    bad_float = copy.deepcopy(decoded)
    bad_float["metadata"] = {"bad": 1.23}
    assert mesh.verify_orthogonal_alpha_exec_mesh_snapshot(_rehash(bad_float)) is False

    # Forbidden secret/PII/customer keys & embedded 64-hex secret literal refused fail-closed!
    for bad_key in ("api_key", "private_key", "customer_id", "client_order_id", "email", "mnemonic"):
        with pytest.raises(mesh.MeshIsolationError):
            mesh.build_orthogonal_alpha_exec_mesh_snapshot(**_sample(), metadata={bad_key: "redacted"})

    with pytest.raises(mesh.MeshIsolationError):
        mesh.build_orthogonal_alpha_exec_mesh_snapshot(
            **_sample(),
            metadata={"note": "0x" + "ab" * 32},
        )


# ---------------------------------------------------------------------------
# 8. Direct Unit Tests for All 5 Opt-In Engine Hooks
# ---------------------------------------------------------------------------


def test_hook_1_orthogonal_factors_ledoit_wolf_and_mesh_weight_conditioner() -> None:
    rng = np.random.default_rng(42)
    idx = pd.date_range("2026-09-01", periods=50, freq="D")
    btc = rng.normal(0.001, 0.02, size=50)
    eth = 0.8 * btc + rng.normal(0.0, 0.01, size=50)
    df = pd.DataFrame({
        "BTC": btc,
        "ETH": eth,
        "SOL": 1.1 * btc + rng.normal(0.002, 0.015, size=50),
        "HYPE": 0.9 * eth + rng.normal(0.003, 0.012, size=50),
        "ARB": 1.0 * btc + rng.normal(-0.002, 0.018, size=50),
    }, index=idx)

    lw = orth_fac.estimate_ledoit_wolf_covariance(df.to_numpy())
    assert 0.0 <= lw["shrinkage_intensity"] <= 1.0
    assert lw["condition_number_after"] <= lw["condition_number_before"] + 1e-9
    assert lw["effective_rank"] > 1.0

    sig_out = orth_fac.extract_orthogonal_factor_signals(df, ledoit_wolf_shrinkage=True)
    assert sig_out["causal_bars_used"] == 50
    assert sig_out["factor_cols_present"] == ["BTC", "ETH"]
    assert set(sig_out["composite_scores"].keys()) == set(df.columns)

    w_df = pd.DataFrame({"BTC": [0.04, 0.04], "SOL": [-0.03, -0.02]}, index=idx[:2])
    cur_df = pd.DataFrame({"BTC": [0.02, 0.02], "SOL": [-0.04, -0.04]}, index=idx[:2])
    flat = orth_fac.condition_orthogonal_weights_with_mesh(w_df, action_mode="FLATTEN")
    assert (flat == 0.0).all().all()
    ro = orth_fac.condition_orthogonal_weights_with_mesh(w_df, current_weights=cur_df, action_mode="REDUCE_ONLY")
    # BTC tried to expand 0.02 -> 0.04 (clamped to 0.02); SOL reduced -0.04 -> -0.03/-0.02 (allowed!).
    assert (ro["BTC"] == 0.02).all()
    assert ro["SOL"].iloc[0] == pytest.approx(-0.03)
    assert ro["SOL"].iloc[1] == pytest.approx(-0.02)


def test_hook_2_regime_detector_box_stress_defcon_and_alpha_conditioning() -> None:
    b_norm = reg_eng.compute_box_stress_multiplier(D("50"))
    b_stress = reg_eng.compute_box_stress_multiplier(D("140"))
    b_crisis = reg_eng.compute_box_stress_multiplier(D("220"))
    assert b_norm["box_stress_state"] == "NORMAL" and b_norm["box_stress_multiplier"] == D("1.0000")
    assert b_stress["box_stress_state"] == "STRESS" and D("0.2000") < b_stress["box_stress_multiplier"] < D("1.0000")
    assert b_crisis["box_stress_state"] == "CRISIS" and b_crisis["box_stress_multiplier"] == D("0.2000")

    assert reg_eng.regime_to_defcon_level(reg_eng.REGIME_TRENDING_CALM) == "DEFCON_5_CALM"
    assert reg_eng.regime_to_defcon_level(reg_eng.REGIME_VOL_EXPANSION) == "DEFCON_4_GUARDED"
    assert reg_eng.regime_to_defcon_level(reg_eng.REGIME_CORRELATION_CRISIS) == "DEFCON_3_ELEVATED"
    assert reg_eng.regime_to_defcon_level(reg_eng.REGIME_LIQUIDITY_CRUNCH) == "DEFCON_2_SEVERE"
    assert reg_eng.regime_to_defcon_level(reg_eng.REGIME_TRENDING_CALM, fail_closed=True) == "DEFCON_2_SEVERE"

    scores = {"BTC": D("1.5"), "ETH": D("-1.0")}
    c_trend = reg_eng.condition_alpha_for_regime(
        scores, regime=reg_eng.REGIME_TRENDING_CALM, sleeve_archetype="trend"
    )
    c_crisis = reg_eng.condition_alpha_for_regime(
        scores, regime=reg_eng.REGIME_LIQUIDITY_CRUNCH, box_stress_bp=D("150")
    )
    c_halt = reg_eng.condition_alpha_for_regime(
        scores,
        regime=reg_eng.REGIME_TRENDING_CALM,
        action_mode="HALT",
        current_weights={"BTC": D("0.03"), "ETH": D("0.02")},
    )
    assert c_trend["regime_alpha_multiplier"] > D("1.000000")
    assert c_crisis["regime_alpha_multiplier"] < D("0.300000")
    # In HALT: BTC (+1.5 with long +0.03 -> risk addition) zeroed; ETH (-1.0 with long +0.02 -> risk reduction!) preserved!
    assert c_halt["conditioned_scores"]["BTC"] == D("0.00000000")
    assert c_halt["conditioned_scores"]["ETH"] < D("0")


def test_hook_3_meta_labeling_oos_calibration_and_cross_section_sizing() -> None:
    hist_p = [0.75, 0.30, 0.80, 0.25, 0.72, 0.35, 0.78, 0.28, 0.82, 0.32, 0.76, 0.29]
    hist_y = [1, 0, 1, 0, 1, 0, 1, 0, 1, 0, 1, 0]
    cal = mlf.calibrate_meta_probabilities_oos(
        hist_p, hist_y, candidate_probs_by_asset={"BTC": 0.80, "ARB": 0.35}, min_events=10
    )
    assert cal["calibration_method"] == "platt_l2_logistic"
    assert cal["calibrated_probs"]["BTC"] > 0.70
    assert cal["calibrated_probs"]["ARB"] < 0.45
    assert cal["meta_sizes"]["BTC"] > 0.5
    assert cal["meta_sizes"]["ARB"] == 0.0
    assert "ARB" in cal["filtered_assets"]

    # Warm-up with 0 history shrinks conservatively to 0.50 -> cuts low/uncalibrated noise!
    warm = mlf.calibrate_meta_probabilities_oos(
        [], [], candidate_probs_by_asset={"BTC": 0.90}, min_events=10
    )
    assert warm["calibration_method"] == "conservative_prior_shrinkage"
    assert warm["meta_sizes"]["BTC"] == 0.0

    # Risk-reduction immunity in cross-section sizing.
    sized = mlf.apply_meta_sizing_to_cross_section(
        {"BTC": -1.5, "ETH": 1.5},
        {"BTC": 0.10, "ETH": 0.10},  # terrible conviction for both
        current_weights_by_asset={"BTC": 0.03, "ETH": 0.0},
    )
    assert sized["sized_alpha"]["BTC"] == pytest.approx(-1.5)  # risk-reducing -> NOT suppressed!
    assert sized["sized_alpha"]["ETH"] == 0.0                  # new entry with p=0.10 -> cut!
    assert "BTC" in sized["exempt_assets"]


def test_hook_4_alpha_combiner_closed_family_and_ic_turnover_gate() -> None:
    ts = NOW_MS - 1_000
    obs = [
        combiner.SignalObservation("good_fam", "BTC", D("2.0"), D("1"), ts),
        combiner.SignalObservation("good_fam", "ETH", D("0.5"), D("1"), ts),
        combiner.SignalObservation("good_fam", "SOL", D("-2.0"), D("1"), ts),
        combiner.SignalObservation("slow_ic_fam", "BTC", D("-0.5"), D("1"), ts),
        combiner.SignalObservation("slow_ic_fam", "ETH", D("2.0"), D("1"), ts),
        combiner.SignalObservation("slow_ic_fam", "SOL", D("-1.0"), D("1"), ts),
        combiner.SignalObservation("closed_fam", "BTC", D("-9.0"), D("1"), ts),
        combiner.SignalObservation("closed_fam", "ETH", D("9.0"), D("1"), ts),
        combiner.SignalObservation("closed_fam", "SOL", D("0.0"), D("1"), ts),
    ]
    out = combiner.combine_ic_weighted_alpha_with_family_gate(
        obs,
        NOW_MS,
        closed_families=("closed_fam",),
        ic_attribution={"good_fam": D("0.20"), "slow_ic_fam": D("-0.05")},
        min_ic_floor=D("0"),
        turnover_penalty_by_family={"good_fam": D("10")},
    )
    assert out["rejected_closed_families"] == ["closed_fam"]
    assert out["ic_gated_families"] == ["slow_ic_fam"]
    assert out["orthogonality"]["effective_signal_weights"]["good_fam"] == D("1.00000000")
    assert out["orthogonality"]["effective_signal_weights"]["slow_ic_fam"] == D("0.00000000")
    assert "closed_fam" not in out["orthogonality"]["priority_order"]


def test_hook_5_execution_alpha_cost_gate_direct() -> None:
    order = exec_opt.OrderExecutionContext(
        symbol="BTC",
        side="BUY",
        notional_usd=D("3000"),
        urgency=exec_opt.URGENCY_ALPHA_ENTRY,
        spread_bps=D("4.0"),
        l2_depth_10bps_usd=D("200000"),
        volatility_1m_bps=D("6.0"),
        book_imbalance=D("0"),
        alpha_decay_bps_per_min=D("0.5"),
        max_chase_window_s=D("45"),
        timestamp_ms=NOW_MS - 1_000,
    )
    g_pass = exec_opt.evaluate_alpha_cost_gate(
        order, now_ms=NOW_MS, expected_alpha_bps=D("25"), alpha_half_life_s=D("1800")
    )
    assert g_pass["approved"] is True
    assert g_pass["net_alpha_bps"] > D("0")
    assert g_pass["fee_bleed_avoided_usd"] == D("0")

    g_fail = exec_opt.evaluate_alpha_cost_gate(
        order, now_ms=NOW_MS, expected_alpha_bps=D("1"), alpha_half_life_s=D("1800")
    )
    assert g_fail["approved"] is False
    assert g_fail["fee_bleed_avoided_usd"] > D("0")

    # reduce_only bypasses negative alpha!
    g_ro = exec_opt.evaluate_alpha_cost_gate(
        order, now_ms=NOW_MS, expected_alpha_bps=D("-30"), reduce_only=True
    )
    assert g_ro["approved"] is True
    assert g_ro["reduce_only_exempt"] is True
    assert g_ro["gate_status"] == "BYPASSED_RISK_REDUCTION"

    # FLATTEN forces IOC_IMMEDIATE_ESCALATE!
    g_flat = exec_opt.evaluate_alpha_cost_gate(
        order, now_ms=NOW_MS, expected_alpha_bps=D("-30"), action_mode="FLATTEN"
    )
    assert g_flat["approved"] is True
    assert g_flat["safety_override"] is True
    assert g_flat["selected_style"] == exec_opt.STYLE_IOC_IMMEDIATE_ESCALATE


# ---------------------------------------------------------------------------
# 9. CLI Offline Sample Smoke Check
# ---------------------------------------------------------------------------


def test_cli_offline_sample_emits_verified_canonical_json(capsys: pytest.CaptureFixture[str]) -> None:
    rc = mesh.main(["--offline-sample"])
    assert rc == 0
    captured = capsys.readouterr()
    doc = json.loads(captured.out)
    assert mesh.verify_orthogonal_alpha_exec_mesh_snapshot(doc) is True
    assert not _has_any_float(doc)

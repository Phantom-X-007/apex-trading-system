"""Offline unit, causality, risk-limit and CLI tests for apex.alpha_combiner_engine."""
from __future__ import annotations

import copy
import json
import subprocess
import sys
from decimal import Decimal as D, localcontext
from pathlib import Path

import pytest

import apex.alpha_combiner_engine as engine
from apex.alpha_combiner_engine import (
    AlphaCombinerConfig,
    DEFCON_GROSS_MULTIPLIERS,
    SignalObservation,
    allocate_target_weights,
    build_alpha_combiner_snapshot,
    combine_alpha_signals,
    combiner_digest_series,
    compute_causal_ic,
    offline_sample_snapshot,
    orthogonalize_signals,
    verify_alpha_combiner_snapshot,
)
from apex.replay_harness import prove_causality

NOW = 1_795_737_600_000
TS = NOW - 30_000
ROOT = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------- safety & purity


def test_module_constants_and_zero_live_or_network_imports():
    assert engine.PAPER_SHADOW_ONLY is True
    assert engine.LIVE_ORDER_CAPABLE is False
    assert engine.SCHEMA == "apex.alpha_combiner.v1"
    source = Path(engine.__file__).read_text(encoding="utf-8")
    for banned in ("apex.live", "import socket", "urllib", "requests", "httpx", "time.time", "datetime.now"):
        assert banned not in source


# --------------------------------------------------------------------------- component 1: normalization & Gram-Schmidt


def test_gram_schmidt_eliminates_collinear_duplicate_and_prevents_double_counting():
    assets = ("BTC", "ETH", "SOL", "HYPE", "ARB", "AVAX")
    base_raw = {"BTC": D("2.5"), "ETH": D("1.0"), "SOL": D("-0.5"), "HYPE": D("1.8"), "ARB": D("-2.0"), "AVAX": D("-1.2")}
    orth_raw = {"BTC": D("-0.7"), "ETH": D("1.9"), "SOL": D("1.4"), "HYPE": D("-1.6"), "ARB": D("0.3"), "AVAX": D("-1.3")}

    obs_without_dup = [
        SignalObservation("funding_carry", a, base_raw[a], D("1"), TS) for a in assets
    ] + [
        SignalObservation("vol_vrp", a, orth_raw[a], D("1"), TS) for a in assets
    ]
    # Add an exact positive affine duplicate (3x + 7) AND a negative affine duplicate (-2x + 5)
    obs_with_dups = obs_without_dup + [
        SignalObservation("smart_money_flow", a, base_raw[a] * D("3") + D("7"), D("1"), TS) for a in assets
    ] + [
        SignalObservation("trend_momentum", a, base_raw[a] * D("-2") + D("5"), D("1"), TS) for a in assets
    ]

    priority = ("funding_carry", "vol_vrp", "smart_money_flow", "trend_momentum")
    weights = {"funding_carry": D("0.5"), "vol_vrp": D("0.5"), "smart_money_flow": D("0.5"), "trend_momentum": D("0.5")}

    clean_res = combine_alpha_signals(obs_without_dup, NOW, signal_weights={"funding_carry": D("0.5"), "vol_vrp": D("0.5")}, priority_order=priority)
    dup_res = combine_alpha_signals(obs_with_dups, NOW, signal_weights=weights, priority_order=priority)

    ortho = dup_res["orthogonality"]
    assert ortho["max_abs_corr_before"] == D("1")
    assert ortho["max_abs_corr_after"] == D("0")
    assert ortho["variance_retained"]["smart_money_flow"] == D("0")
    assert ortho["variance_retained"]["trend_momentum"] == D("0")
    assert set(ortho["eliminated_signals"]) == {"smart_money_flow", "trend_momentum"}
    assert ortho["effective_signal_weights"]["smart_money_flow"] == D("0")
    assert ortho["effective_signal_weights"]["trend_momentum"] == D("0")
    # Adding collinear duplicates must leave composite alpha scores completely invariant!
    assert dup_res["combined_scores"] == clean_res["combined_scores"]


def test_gram_schmidt_eliminates_multi_factor_linear_combination_and_removes_partial_corr():
    assets = ("A", "B", "C", "D", "E", "F")
    s1 = {"A": D("2"), "B": D("1"), "C": D("0"), "D": D("-1"), "E": D("-2"), "F": D("0")}
    s2 = {"A": D("1"), "B": D("-2"), "C": D("3"), "D": D("-1"), "E": D("0"), "F": D("-1")}
    # s3 is an exact linear combination 0.6*s1 + 0.4*s2
    s3 = {a: D("0.6") * s1[a] + D("0.4") * s2[a] for a in assets}
    # s4 is partially correlated with s1 + independent component
    s4 = {"A": D("2.5"), "B": D("0.2"), "C": D("-0.5"), "D": D("0.8"), "E": D("-2.1"), "F": D("-0.9")}

    res = orthogonalize_signals(
        {"sig1": s1, "sig2": s2, "sig3": s3, "sig4": s4},
        priority_order=("sig1", "sig2", "sig3", "sig4"),
    )
    assert res["max_abs_corr_before"] > D("0.5")
    assert res["max_abs_corr_after"] == D("0")
    assert res["eliminated_signals"] == ["sig3"]
    assert res["variance_retained"]["sig3"] == D("0")
    assert D("0") < res["variance_retained"]["sig4"] < D("1")


def test_flat_zero_std_and_single_asset_signals_do_not_divide_by_zero():
    obs = [
        SignalObservation("funding_carry", "BTC", D("4.2"), D("1"), TS),
        SignalObservation("funding_carry", "ETH", D("4.2"), D("1"), TS),
        SignalObservation("funding_carry", "SOL", D("4.2"), D("1"), TS),
        SignalObservation("vol_vrp", "BTC", D("10.0"), D("1"), TS),
    ]
    res = combine_alpha_signals(obs, NOW)
    assert all(v == D("0") for v in res["combined_scores"].values())
    assert set(res["orthogonality"]["eliminated_signals"]) == {"funding_carry", "vol_vrp"}
    assert res["orthogonality"]["max_abs_corr_after"] == D("0")


def test_winsorization_caps_extreme_cross_sectional_outlier():
    # 19 assets near 0 and 1 extreme outlier -> raw z = sqrt(19) ~ 4.3589, winsorized cleanly at +-3.0
    obs = [SignalObservation("funding_carry", f"COIN{i:02d}", D("0"), D("1"), TS) for i in range(19)]
    obs.append(SignalObservation("funding_carry", "OUTLIER", D("10000"), D("1"), TS))
    res = combine_alpha_signals(obs, NOW, cfg=AlphaCombinerConfig(winsor_z=D("3.0")))
    assert res["normalized_signals"]["funding_carry"]["OUTLIER"] == D("3")
    # Post-centering remains strictly far below un-winsorized sqrt(19) ~ 4.3589 and zero-mean cross-sectionally
    assert res["combined_scores"]["OUTLIER"] < D("3.2")
    assert abs(sum(res["combined_scores"].values(), D("0"))) <= D("0.000001")


def test_observation_order_independence_and_ambient_decimal_context_invariance():
    sample = engine.offline_sample_inputs()
    snap1 = build_alpha_combiner_snapshot(
        sample["signals"], sample["vol_by_asset"], sample["current_weights"], sample["defcon_level"], sample["now_ms"],
    )
    snap2 = build_alpha_combiner_snapshot(
        list(reversed(sample["signals"])), sample["vol_by_asset"], sample["current_weights"], sample["defcon_level"], sample["now_ms"],
    )
    assert snap1 == snap2
    with localcontext() as ctx:
        ctx.prec = 4
        snap3 = build_alpha_combiner_snapshot(
            sample["signals"], sample["vol_by_asset"], sample["current_weights"], sample["defcon_level"], sample["now_ms"],
        )
    assert snap3 == snap1


# --------------------------------------------------------------------------- component 2: portfolio caps, net band, deadband & DEFCON ladder


def test_exact_decimal_caps_5pct_coin_2x_gross_and_net_band_enforced():
    # 60 assets heavily skewed long (50 positive, 10 negative) -> tests all 3 hard constraints simultaneously!
    scores = {}
    vols = {}
    for i in range(50):
        a = f"L{i:02d}"
        scores[a] = D("2.5") if i < 5 else D("1.0")
        vols[a] = D("0.40") if i % 2 == 0 else D("0.70")
    for i in range(10):
        a = f"S{i:02d}"
        scores[a] = D("-1.5")
        vols[a] = D("0.50")

    cfg = AlphaCombinerConfig(
        max_asset_weight=D("0.05"),
        max_gross_leverage=D("2.0"),
        max_abs_net_weight=D("0.25"),
        turnover_penalty_bp=D("0"),
        min_rebalance_delta=D("0"),
    )
    res = allocate_target_weights(scores, vols, {}, "DEFCON_5_CALM", cfg=cfg)
    tw = res["target_weights"]
    pm = res["portfolio_metrics"]

    assert all(w.copy_abs() <= D("0.05") for w in tw.values())
    assert sum((w.copy_abs() for w in tw.values()), D("0")) == pm["gross_leverage"]
    assert pm["gross_leverage"] <= D("2.0")
    assert sum(tw.values(), D("0")) == pm["net_exposure"]
    assert pm["net_exposure"].copy_abs() <= D("0.25")
    assert pm["active_asset_count"] == 60

    # Also test a balanced 60-asset book where 2.0x gross cap binds directly
    bal_scores = {f"A{i:02d}": (D("1.0") if i < 30 else D("-1.0")) for i in range(60)}
    bal_vols = {f"A{i:02d}": D("0.50") for i in range(60)}
    bal = allocate_target_weights(bal_scores, bal_vols, {}, "DEFCON_5_CALM", cfg=cfg)
    assert all(w.copy_abs() <= D("0.05") for w in bal["target_weights"].values())
    assert bal["portfolio_metrics"]["gross_leverage"] <= D("2.0")
    assert bal["portfolio_metrics"]["gross_leverage"] >= D("1.9999")
    assert bal["portfolio_metrics"]["net_exposure"] == D("0")


def test_defcon_throttle_ladder_and_defcon1_flatten_bypasses_deadband():
    # 40 balanced assets held at +-0.04 (current gross = 1.60), plus 1 tiny leg inside deadband (0.001 < 0.0025)
    scores = {f"C{i:02d}": (D("1.0") if i % 2 == 0 else D("-1.0")) for i in range(40)}
    scores["TINY"] = D("0.01")
    vols = {k: D("0.50") for k in scores}
    current = {f"C{i:02d}": (D("0.04") if i % 2 == 0 else D("-0.04")) for i in range(40)}
    current["TINY"] = D("0.001")  # strictly inside min_rebalance_delta = 0.0025

    cfg = AlphaCombinerConfig(
        max_asset_weight=D("0.05"),
        max_gross_leverage=D("2.0"),
        max_abs_net_weight=D("0.25"),
        turnover_penalty_bp=D("5"),
        min_rebalance_delta=D("0.0025"),
    )

    gross_by_level = {}
    for level in ("DEFCON_5_CALM", "DEFCON_4_GUARDED", "DEFCON_3_ELEVATED", "DEFCON_2_SEVERE", "DEFCON_1_EMERGENCY"):
        res = allocate_target_weights(scores, vols, current, level, cfg=cfg)
        pm = res["portfolio_metrics"]
        tw = res["target_weights"]
        gross_by_level[level] = pm["gross_leverage"]
        assert pm["defcon_multiplier"] == DEFCON_GROSS_MULTIPLIERS[level]
        assert pm["gross_leverage"] <= D("2.0") * DEFCON_GROSS_MULTIPLIERS[level]
        assert all(w.copy_abs() <= D("0.05") * DEFCON_GROSS_MULTIPLIERS[level] for w in tw.values())
        assert pm["net_exposure"].copy_abs() <= D("0.25") * DEFCON_GROSS_MULTIPLIERS[level]

    assert gross_by_level["DEFCON_5_CALM"] > gross_by_level["DEFCON_4_GUARDED"]
    assert gross_by_level["DEFCON_4_GUARDED"] > gross_by_level["DEFCON_3_ELEVATED"]
    assert gross_by_level["DEFCON_3_ELEVATED"] > gross_by_level["DEFCON_2_SEVERE"]
    assert gross_by_level["DEFCON_2_SEVERE"] > D("0")
    assert gross_by_level["DEFCON_1_EMERGENCY"] == D("0")

    # DEFCON_1_EMERGENCY MUST flatten EVERY asset to 0, including TINY inside deadband!
    d1 = allocate_target_weights(scores, vols, current, "DEFCON_1_EMERGENCY", cfg=cfg)
    assert all(w == D("0") for w in d1["target_weights"].values())
    assert d1["delta_weights"]["TINY"] == D("-0.001")
    assert d1["portfolio_metrics"]["flatten_enforced"] is True
    assert d1["portfolio_metrics"]["active_asset_count"] == 0


def test_defcon2_severe_is_strictly_risk_reducing_no_new_gross_or_flips():
    scores = {"BTC": D("2.0"), "ETH": D("-2.0"), "SOL": D("2.0"), "HYPE": D("-2.0")}
    vols = {k: D("0.50") for k in scores}
    cfg = AlphaCombinerConfig(turnover_penalty_bp=D("0"), min_rebalance_delta=D("0"))

    # Starting flat: DEFCON_2_SEVERE must NOT open any new exposure!
    flat_res = allocate_target_weights(scores, vols, {}, "DEFCON_2_SEVERE", cfg=cfg)
    assert flat_res["portfolio_metrics"]["gross_leverage"] == D("0")
    assert flat_res["portfolio_metrics"]["reduce_only_enforced"] is True

    # Starting with positions: BTC long (aligned), ETH long (alpha flipped negative!), SOL flat, HYPE short (aligned)
    current = {"BTC": D("0.04"), "ETH": D("0.04"), "SOL": D("0"), "HYPE": D("-0.008")}
    res = allocate_target_weights(scores, vols, current, "DEFCON_2_SEVERE", cfg=cfg)
    tw = res["target_weights"]
    assert tw["SOL"] == D("0")                    # flat asset cannot open
    assert tw["ETH"] == D("0")                    # opposite alpha trims to 0, never flips short
    assert D("0") <= tw["BTC"] <= D("0.0125")     # capped at 0.25x of 5% = 1.25%
    assert D("-0.008") <= tw["HYPE"] <= D("0")    # never expands beyond existing |-0.008|
    for a, w in tw.items():
        assert w.copy_abs() <= current[a].copy_abs()
        assert w * current[a] >= D("0")


def test_deadband_suppresses_tiny_churn_and_turnover_penalty_reduces_trading():
    scores = {"BTC": D("1.0"), "ETH": D("-1.0")}
    vols = {"BTC": D("0.5"), "ETH": D("0.5")}
    # Target weights are +0.05 and -0.05; current weights differ by 0.001 < 0.0025 deadband
    current = {"BTC": D("0.049"), "ETH": D("-0.049")}
    cfg_deadband = AlphaCombinerConfig(turnover_penalty_bp=D("0"), min_rebalance_delta=D("0.0025"))
    res = allocate_target_weights(scores, vols, current, "DEFCON_5_CALM", cfg=cfg_deadband)
    assert res["target_weights"] == current
    assert res["delta_weights"] == {"BTC": D("0"), "ETH": D("0")}
    assert res["portfolio_metrics"]["one_way_turnover"] == D("0")
    assert res["portfolio_metrics"]["deadband_suppressed_count"] == 2

    # If current weight exceeds 5% cap by 0.001 (< deadband), risk reduction MUST NOT be blocked!
    over_cap = {"BTC": D("0.051"), "ETH": D("-0.051")}
    res_over = allocate_target_weights(scores, vols, over_cap, "DEFCON_5_CALM", cfg=cfg_deadband)
    assert res_over["target_weights"] == {"BTC": D("0.05"), "ETH": D("-0.05")}
    assert res_over["portfolio_metrics"]["deadband_suppressed_count"] == 0

    # Higher turnover_penalty_bp strictly reduces turnover toward target
    start = {"BTC": D("0.01"), "ETH": D("-0.01")}
    low_pen = allocate_target_weights(
        scores, vols, start, "DEFCON_5_CALM",
        cfg=AlphaCombinerConfig(turnover_penalty_bp=D("0"), min_rebalance_delta=D("0")),
    )
    high_pen = allocate_target_weights(
        scores, vols, start, "DEFCON_5_CALM",
        cfg=AlphaCombinerConfig(turnover_penalty_bp=D("100"), min_rebalance_delta=D("0")),
    )
    assert high_pen["portfolio_metrics"]["one_way_turnover"] < low_pen["portfolio_metrics"]["one_way_turnover"]
    assert high_pen["portfolio_metrics"]["estimated_turnover_cost_bp"] == (
        high_pen["portfolio_metrics"]["two_way_turnover"] * D("100")
    )


# --------------------------------------------------------------------------- component 3: causal IC attribution


def test_causal_ic_computes_exact_pearson_and_spearman_and_blocks_future_returns():
    t0, t1, t2, t3 = NOW - 300_000, NOW - 200_000, NOW - 100_000, NOW + 100_000
    sig_hist = [
        {
            "ts_ms": t0,
            "signals": {
                "funding_carry": {"A": D("1"), "B": D("2"), "C": D("3"), "D": D("4")},
                "anti_sig": {"A": D("4"), "B": D("3"), "C": D("2"), "D": D("1")},
            },
        },
        {
            "ts_ms": t1,
            "signals": {
                "funding_carry": {"A": D("1"), "B": D("2"), "C": D("2"), "D": D("4")},  # tied ranks
                "anti_sig": {"A": D("4"), "B": D("3"), "C": D("2"), "D": D("1")},
            },
        },
        {
            "ts_ms": t2,
            "signals": {
                "funding_carry": {"A": D("4"), "B": D("3"), "C": D("2"), "D": D("1")},
                "anti_sig": {"A": D("1"), "B": D("2"), "C": D("3"), "D": D("4")},
            },
        },
    ]
    ret_hist = [
        # Valid realized pair (t0 -> t1): perfectly monotonic with funding_carry
        {"signal_ts_ms": t0, "realized_ts_ms": t1, "returns": {"A": D("-0.01"), "B": D("0.01"), "C": D("0.02"), "D": D("0.05")}},
        # Valid realized pair (t1 -> t2): perfectly aligned with funding_carry
        {"signal_ts_ms": t1, "realized_ts_ms": t2, "returns": {"A": D("-0.02"), "B": D("0.01"), "C": D("0.01"), "D": D("0.04")}},
        # Same-bar non-causal pair (t2 -> t2): MUST BE REJECTED!
        {"signal_ts_ms": t2, "realized_ts_ms": t2, "returns": {"A": D("-1"), "B": D("-1"), "C": D("1"), "D": D("1")}},
        # Future unrealized pair (t2 -> t3 > NOW): MUST BE EXCLUDED!
        {"signal_ts_ms": t2, "realized_ts_ms": t3, "returns": {"A": D("-1"), "B": D("0"), "C": D("0"), "D": D("1")}},
    ]
    ic = compute_causal_ic(sig_hist, ret_hist, now_ms=NOW)
    assert ic["pairs_considered"] == 2
    fc = ic["by_signal"]["funding_carry"]
    anti = ic["by_signal"]["anti_sig"]
    assert fc["periods_evaluated"] == 2
    assert fc["latest_realized_ts_ms"] == t2
    assert fc["mean_spearman_ic"] == D("1")
    assert fc["mean_pearson_ic"] > D("0.95")
    assert fc["hit_rate"] == D("1")
    assert anti["mean_spearman_ic"] < D("-0.9")
    assert ic["suggested_signal_weights"] == {"anti_sig": D("0"), "funding_carry": D("1")}
    reasons = {r["reason"] for r in ic["rejections"]}
    assert {"non_causal_return_pair", "unrealized_future_return"} <= reasons


def test_causal_ic_implicit_closed_bar_pairing_never_peeks_same_bar():
    t0, t1, t2 = NOW - 200_000, NOW - 100_000, NOW
    sig_hist = [
        {"ts_ms": t0, "signals": {"sig": {"A": D("1"), "B": D("2"), "C": D("3")}}},
        {"ts_ms": t1, "signals": {"sig": {"A": D("3"), "B": D("2"), "C": D("1")}}},
    ]
    ret_hist = [
        {"ts_ms": t0, "returns": {"A": D("10"), "B": D("0"), "C": D("-10")}},   # no prior signal bar -> skipped
        {"ts_ms": t1, "returns": {"A": D("0.01"), "B": D("0.02"), "C": D("0.03")}},  # pairs with t0 (+1 IC)
        {"ts_ms": t2, "returns": {"A": D("0.03"), "B": D("0.02"), "C": D("0.01")}},  # pairs with t1 (+1 IC)
    ]
    ic = compute_causal_ic(sig_hist, ret_hist, now_ms=NOW)
    assert ic["pairs_considered"] == 2
    assert ic["by_signal"]["sig"]["mean_spearman_ic"] == D("1")


# --------------------------------------------------------------------------- fail-closed validation


@pytest.mark.parametrize("bad_score", [
    D("NaN"), D("sNaN"), D("Infinity"), D("-Infinity"),
    float("nan"), float("inf"), float("-inf"),
    "NaN", "Inf", True, False, None, "1e500",
])
def test_bad_signal_scores_fail_closed(bad_score):
    obs = [
        SignalObservation("funding_carry", "BTC", bad_score, D("1"), TS),
        SignalObservation("funding_carry", "ETH", D("1.0"), D("1"), TS),
        SignalObservation("funding_carry", "SOL", D("-1.0"), D("1"), TS),
    ]
    res = combine_alpha_signals(obs, NOW)
    assert "BTC" not in res["combined_scores"]
    assert any(r.get("asset") == "BTC" for r in res["rejections"])


def test_stale_future_bad_confidence_and_conflicting_duplicates_rejected():
    obs = [
        SignalObservation("funding_carry", "FUTURE", D("1"), D("1"), NOW + 1),
        SignalObservation("funding_carry", "STALE", D("1"), D("1"), NOW - 3_600_001),
        SignalObservation("funding_carry", "BADCONF", D("1"), D("1.5"), TS),
        SignalObservation("funding_carry", "NEGCONF", D("1"), D("-0.1"), TS),
        SignalObservation("funding_carry", "BOOLTS", D("1"), D("1"), True),  # type: ignore[arg-type]
        SignalObservation("funding_carry", "DUP", D("1"), D("1"), TS),
        SignalObservation("funding_carry", "DUP", D("2"), D("1"), TS),
        SignalObservation("funding_carry", "GOOD1", D("2"), D("1"), TS),
        SignalObservation("funding_carry", "GOOD2", D("-2"), D("1"), TS),
    ]
    res = combine_alpha_signals(obs, NOW)
    assert set(res["combined_scores"]) == {"GOOD1", "GOOD2"}
    reasons = {(r.get("asset"), r["reason"]) for r in res["rejections"]}
    assert ("FUTURE", "future_signal") in reasons
    assert ("STALE", "stale_signal") in reasons
    assert ("BADCONF", "confidence_out_of_range") in reasons
    assert ("NEGCONF", "negative_value") in reasons
    assert ("BOOLTS", "invalid_timestamp") in reasons
    assert ("DUP", "duplicate_conflicting_signal") in reasons


@pytest.mark.parametrize("bad_vol", [D("0"), D("-0.5"), D("NaN"), D("Infinity"), float("nan"), True, False, None])
def test_zero_negative_or_nonfinite_volatility_fails_closed_to_zero_weight(bad_vol):
    scores = {"BTC": D("2.0"), "ETH": D("1.0"), "SOL": D("-1.0")}
    vols = {"BTC": bad_vol, "ETH": D("0.6"), "SOL": D("0.8")}
    current = {"BTC": D("0.04"), "ETH": D("0"), "SOL": D("0")}
    res = allocate_target_weights(scores, vols, current, "DEFCON_5_CALM")
    assert res["target_weights"]["BTC"] == D("0")
    assert res["delta_weights"]["BTC"] == D("-0.04")
    assert any(r.get("asset") == "BTC" and r.get("field") == "vol_ann" for r in res["rejections"])


@pytest.mark.parametrize("kwargs", [
    {"max_asset_weight": D("-0.01")},
    {"max_gross_leverage": D("-1.0")},
    {"max_abs_net_weight": D("-0.1")},
    {"turnover_penalty_bp": D("-5")},
    {"min_rebalance_delta": D("-0.001")},
    {"max_asset_weight": D("NaN")},
    {"max_gross_leverage": D("Infinity")},
    {"max_asset_weight": True},
    {"max_signal_age_ms": -1},
    {"max_signal_age_ms": True},
])
def test_negative_or_invalid_config_caps_raise_fail_closed(kwargs):
    with pytest.raises(ValueError):
        AlphaCombinerConfig(**kwargs)


def test_invalid_defcon_and_forbidden_secret_keys_rejected():
    with pytest.raises(ValueError, match="defcon"):
        allocate_target_weights({"BTC": D("1")}, {"BTC": D("0.5")}, {}, "DEFCON_9_INVALID")
    bad_obs = [{"signal_name": "funding_carry", "asset": "BTC", "raw_score": "1", "confidence": "1",
                "ts_ms": TS, "private_key": "super_secret_value"}]
    res = combine_alpha_signals(bad_obs, NOW)
    assert res["combined_scores"] == {}
    assert any(r["reason"] == "forbidden_key" for r in res["rejections"])
    assert "super_secret_value" not in json.dumps(res["rejections"])
    snap = build_alpha_combiner_snapshot(bad_obs, {"BTC": D("0.5")}, {}, "DEFCON_5_CALM", NOW)
    assert "super_secret_value" not in json.dumps(snap)
    assert verify_alpha_combiner_snapshot(snap) is True


# --------------------------------------------------------------------------- snapshot integrity & tamper check


def test_snapshot_verification_and_tamper_detection():
    snap = offline_sample_snapshot()
    assert verify_alpha_combiner_snapshot(snap) is True
    roundtripped = json.loads(json.dumps(snap))
    assert roundtripped == snap
    assert verify_alpha_combiner_snapshot(roundtripped) is True
    assert D(snap["orthogonality"]["max_abs_corr_before"]) > D("0.9")
    assert D(snap["orthogonality"]["max_abs_corr_after"]) == D("0")
    assert snap["ic_attribution"] is not None

    # Mutating any single field must fail verification
    for mutate in (
        lambda d: d["target_weights"].__setitem__("BTC", "0.990000"),
        lambda d: d["portfolio_metrics"].__setitem__("gross_leverage", "9.999999"),
        lambda d: d.__setitem__("defcon_level", "DEFCON_1_EMERGENCY"),
        lambda d: d.__setitem__("live_order_capable", True),
        lambda d: d.__setitem__("snapshot_sha256", "0" * 64),
    ):
        tampered = copy.deepcopy(snap)
        mutate(tampered)
        assert verify_alpha_combiner_snapshot(tampered) is False


# --------------------------------------------------------------------------- prove_causality & leaky control


def _build_replay_frames() -> list[dict]:
    assets = ("BTC", "ETH", "SOL", "HYPE", "ARB", "AVAX")
    vols = {"BTC": D("0.50"), "ETH": D("0.60"), "SOL": D("0.80"), "HYPE": D("0.90"), "ARB": D("0.85"), "AVAX": D("0.75")}
    raw_by_bar = [
        {"BTC": D("1.5"), "ETH": D("0.8"), "SOL": D("-0.4"), "HYPE": D("1.2"), "ARB": D("-1.1"), "AVAX": D("-0.9")},
        {"BTC": D("0.9"), "ETH": D("1.4"), "SOL": D("-0.8"), "HYPE": D("0.7"), "ARB": D("-1.5"), "AVAX": D("-0.2")},
        {"BTC": D("-0.5"), "ETH": D("0.6"), "SOL": D("1.8"), "HYPE": D("0.4"), "ARB": D("-1.2"), "AVAX": D("-1.0")},
        {"BTC": D("-1.3"), "ETH": D("-0.4"), "SOL": D("1.5"), "HYPE": D("1.1"), "ARB": D("0.2"), "AVAX": D("-0.8")},
        {"BTC": D("1.1"), "ETH": D("-0.9"), "SOL": D("0.3"), "HYPE": D("1.9"), "ARB": D("-0.7"), "AVAX": D("-1.4")},
    ]
    defcons = ("DEFCON_5_CALM", "DEFCON_5_CALM", "DEFCON_4_GUARDED", "DEFCON_3_ELEVATED", "DEFCON_2_SEVERE")
    frames = []
    for i, (scores, defcon) in enumerate(zip(raw_by_bar, defcons)):
        now = NOW + i * 3_600_000
        sigs = [
            {"signal_name": "funding_carry", "asset": a, "raw_score": scores[a], "confidence": D("0.9"), "ts_ms": now - 60_000}
            for a in assets
        ] + [
            {"signal_name": "vol_vrp", "asset": a, "raw_score": scores[a] * D("0.5") + D(idx - 2), "confidence": D("0.8"), "ts_ms": now - 60_000}
            for idx, a in enumerate(assets)
        ]
        frame: dict = {
            "now_ms": now,
            "signals": sigs,
            "vol_by_asset": vols,
            "defcon_level": defcon,
        }
        if i > 0:
            frame["realized_returns"] = {a: raw_by_bar[i - 1][a] * D("0.01") for a in assets}
        frames.append(frame)
    return frames


def test_combiner_passes_prove_causality_and_leaky_global_zscore_fails():
    frames = _build_replay_frames()
    cfg = AlphaCombinerConfig(use_causal_ic_weights=True)

    proof = prove_causality(lambda rows: combiner_digest_series(rows, cfg=cfg), frames, seed=42)
    assert proof["passed"] is True
    assert proof["offending_index"] is None
    assert len(proof["prefix_sha256"]) == len(frames) - 1

    # Deliberately leaky control: computes global z-score across ALL frames [0..n-1] (future peek!)
    def leaky_global_zscore_series(rows):
        all_scores = []
        for frame in rows:
            for obs in frame.get("signals", ()):
                val = obs.raw_score if isinstance(obs, SignalObservation) else obs["raw_score"]
                if not isinstance(val, bool):
                    all_scores.append(D(str(val)))
        global_mean = sum(all_scores, D("0")) / D(len(all_scores)) if all_scores else D("0")
        out = []
        for frame in rows:
            vals = [
                (obs.raw_score if isinstance(obs, SignalObservation) else obs["raw_score"])
                for obs in frame.get("signals", ())
            ]
            # Leaks future global_mean into every earlier frame!
            bar_score = sum((D(str(v)) - global_mean for v in vals), D("0"))
            out.append(bar_score.quantize(D("0.000001")))
        return out

    leaky_proof = prove_causality(leaky_global_zscore_series, frames, seed=42)
    assert leaky_proof["passed"] is False
    assert leaky_proof["offending_index"] == 0


# --------------------------------------------------------------------------- CLI atomic write


def test_cli_offline_sample_writes_atomic_verifiable_snapshot(tmp_path):
    out_file = tmp_path / "nested" / "alpha_combiner.json"
    proc = subprocess.run(
        [
            sys.executable, "-X", "specialize=0", "-m", "apex.alpha_combiner_engine",
            "--offline-sample", "--out", str(out_file),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert out_file.is_file()
    # No stray temp files left beside target
    assert [p.name for p in out_file.parent.iterdir()] == ["alpha_combiner.json"]
    doc = json.loads(out_file.read_text(encoding="utf-8"))
    stdout_doc = json.loads(proc.stdout)
    assert doc == stdout_doc
    assert verify_alpha_combiner_snapshot(doc) is True
    assert doc["schema"] == "apex.alpha_combiner.v1"
    assert doc["paper_shadow_only"] is True
    assert doc["live_order_capable"] is False
    assert D(doc["orthogonality"]["max_abs_corr_after"]) == D("0")
    assert all(D(w).copy_abs() <= D("0.05") for w in doc["target_weights"].values())
    assert D(doc["portfolio_metrics"]["gross_leverage"]) <= D("2.0")
    assert D(doc["portfolio_metrics"]["net_exposure"]).copy_abs() <= D("0.25")

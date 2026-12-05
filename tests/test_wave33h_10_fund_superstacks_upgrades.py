"""Wave 33-H (Pure Lane A) - native Wave 28-32 interoperability overlays on 10 legacy ``apex/fund/*`` modules.

Covers all ten opt-in ``apply_wave33_fund_overlay(...)`` helpers and their ``WAVE33_FUND_UPGRADED = True`` flags:

  1. apex_grand_combined_main_stack      STANDALONE / STACKED_FEDERATED pod contract, Center Book savings, honest A/B
  2. apex_prime_superstack               BOCPD/Conformal regime throttle, 4x ATR(20) stop envelope, R2 box-stress cut
  3. independent_multi_stack_netter      exact Hamilton crossing conservation + Netting Fragility effective-rank check
  4. multi_exec_orchestrator             Garleanu-Pedersen urgency routing, HL cancel-priority ALO, reduce_only bypass
  5. dynamic_rebalance_qp                Adaptive-Conformal turnover penalty + orthogonal factor neutralizer
  6. benchmark_certifier                 7-Killer pre-mortem survival gate, closed families, prefix_sha256 causality
  7. master_all_stacks_executor          6-preset STANDALONE / STACKED_FEDERATED / Mixed-Mode dispatch, hard vetoes
  8. multi_venue_router                  15-venue matrix scoring, CoreWriter delay buffer, Drift / MT5-live blocks
  9. omni_market_unified_stack           +602 bp/yr Collateral Stacking RoMC weighting + event-entropy gate
 10. strategy_stack_orchestrator         Universal Strategy Infrastructure Adapter 9-upgrade verification + O4 freeze

Several legacy modules are AST-whitelisted to stdlib (or even to math/numpy only), so they cannot import the Wave
31/32 engines; for those the engines are re-implemented natively and THIS suite proves parity against the real
engines (fills, residuals, effective rank, alert level, pre-mortem scores, preset tables, venue specs, RoMC).
"""
from __future__ import annotations

import ast
import copy
import hashlib
import importlib
import json
import random
from decimal import Decimal
from pathlib import Path

import pytest

from apex import alpha_genesis_meta_engine as ag
from apex import bocpd_conformal_engine as bc
from apex import center_book_netter_engine as cb
from apex import collateral_stacking_engine as cs
from apex import composable_pod_stack_runtime as pods_rt
from apex import cross_exchange_edge_loophole_matrix as mx

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_795_996_800_000  # 2026-11-30T00:00:00Z (UTC hour boundary)
TS = NOW - 1_000

MODULE_NAMES = (
    "apex_grand_combined_main_stack",
    "apex_prime_superstack",
    "independent_multi_stack_netter",
    "multi_exec_orchestrator",
    "dynamic_rebalance_qp",
    "benchmark_certifier",
    "master_all_stacks_executor",
    "multi_venue_router",
    "omni_market_unified_stack",
    "strategy_stack_orchestrator",
)
MODS = {n: importlib.import_module(f"apex.fund.{n}") for n in MODULE_NAMES}
M1, M2, M3, M4, M5, M6, M7, M8, M9, M10 = (MODS[n] for n in MODULE_NAMES)
D = Decimal


# --------------------------------------------------------------------------------------------- fixtures
def desire(pod, qty, *, asset="BTC", mid="60000", ts=TS, **kw):
    rec = {"pod_id": pod, "asset": asset, "delta_qty": qty, "mid_price": mid, "ts_ms": ts}
    rec.update(kw)
    return rec


def killers(score="85", severity="PASS", fatal=None, severe=()):
    return [
        {
            "killer_id": k,
            "survival_score": str(score),
            "severity": "FATAL" if k == fatal else ("SEVERE" if k in severe else severity),
        }
        for k in ag.PREMORTEM_KILLERS
    ]


GOOD_CAUSALITY = {"prefix_sha256": "a" * 64, "causal_invariant_holds": True, "prefix_identical": True}
FULL_UPGRADES = {u: True for u in M10.WAVE33_UNIVERSAL_ADAPTER_UPGRADES}


def unit(uid, *, model="MARGIN_SLEEVE", pnl="30000", denom="100000", vol="0.10", dd="0.08", conf="0.8",
         cap="0.4", capacity="500000", venues=("hyperliquid",), **extra):
    rec = {
        "unit_id": uid, "display_name": uid.replace("_", " ").title(), "unit_type": "APEX_DESK", "capital_model": model,
        "expected_annual_net_pnl_usd": pnl, "scarce_capital_denominator_usd": denom, "ann_volatility": vol,
        "stress_max_drawdown": dd, "evidence_confidence": conf, "max_risk_cap_frac": cap,
        "max_capacity_usd": capacity, "venues": list(venues),
    }
    rec.update(extra)
    return rec


def valid_kwargs(name: str, ts: int = TS) -> dict:
    """A minimal valid call for each module; ``ts`` drives that module's principal timestamp."""
    if name == "apex_grand_combined_main_stack":
        return dict(pod_mode="STACKED_FEDERATED", desires=[desire("a", "1", ts=ts), desire("b", "-0.4", ts=ts)], now_ms=NOW)
    if name == "apex_prime_superstack":
        return dict(
            sleeves=[{"sleeve_id": "trend", "weight": "0.4", "side": "long", "entry_price": "60000", "atr20": "900"}],
            regime={"ts_ms": ts, "state": "STABLE", "recommended_size_multiplier": "1"},
            box_stress_bp="10", now_ms=NOW,
        )
    if name == "independent_multi_stack_netter":
        return dict(stack_desires=[desire("s1", "1", ts=ts), desire("s2", "-0.4", ts=ts)], now_ms=NOW)
    if name == "multi_exec_orchestrator":
        return dict(orders=[{"pod_id": "p", "asset": "BTC", "signed_qty": "1", "mid_price": "60000", "ts_ms": ts}], now_ms=NOW)
    if name == "dynamic_rebalance_qp":
        return dict(current_weights={"BTC": "0.1"}, target_weights={"BTC": "0.3"}, conformal_halfwidths={"BTC": "0.2"},
                    snapshot_ts_ms=ts, now_ms=NOW, factor_neutral=False)
    if name == "benchmark_certifier":
        return dict(candidate={"strategy_id": "clean_carry_v2", "family": "carry_sameday", "ts_ms": ts,
                               "causality": GOOD_CAUSALITY, "premortem": {"killers": killers()}}, now_ms=NOW)
    if name == "master_all_stacks_executor":
        return dict(preset_id="CARRY_FADE_CORE", pods=[{"pod_id": "carry_sameday"}, {"pod_id": "weekend_fade_unfiltered"}],
                    desires=[desire("carry_sameday", "1", ts=ts), desire("weekend_fade_unfiltered", "-0.4", ts=ts)], now_ms=NOW)
    if name == "multi_venue_router":
        return dict(tickets=[{"venue": "hyperliquid", "symbol": "BTC", "notional_usd": "12000.00"}], plan_ts_ms=ts, now_ms=NOW)
    if name == "omni_market_unified_stack":
        return dict(units=[unit("carry"), unit("trend", pnl="20000", vol="0.15", dd="0.12", conf="0.7")],
                    base_weights={"carry": "0.5", "trend": "0.5"}, total_equity_usd="250000", regime="CALM_RISK_ON",
                    event_distributions=[{"event_id": "fomc", "kind": "macro", "ts_ms": ts, "probs": ["0.7", "0.2", "0.1"]}],
                    now_ms=NOW)
    if name == "strategy_stack_orchestrator":
        return dict(adapters=[{"strategy_id": "a_full", "ts_ms": ts, "upgrades": dict(FULL_UPGRADES)}], now_ms=NOW)
    raise AssertionError(name)


def run(mod, **kw):
    return mod.apply_wave33_fund_overlay(**kw)


def codes(out):
    return sorted({v["code"] for v in out["vetoes"]})


def dq(text, quant="0.0001"):
    return D(text).quantize(D(quant))


# =============================================================================================== A. generic
@pytest.mark.parametrize("name", MODULE_NAMES)
def test_flag_schema_seal_determinism_and_strict_json(name):
    mod = MODS[name]
    assert mod.WAVE33_FUND_UPGRADED is True
    assert callable(mod.apply_wave33_fund_overlay)
    out = run(mod, **valid_kwargs(name))
    assert out["schema"] == f"apex.wave33h.{name}.v1"
    assert out["module"] == name
    assert out["wave33_fund_upgraded"] is True
    assert out["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert out["live_order_capable"] is False
    assert out["as_of_ms"] == NOW
    assert out["status"] in {"OK", "PARTIAL", "VETOED"}
    json.dumps(out, allow_nan=False)  # strict RFC-8259
    assert mod.verify_wave33_overlay_seal(out) is True
    body = {k: v for k, v in out.items() if k != "overlay_sha256"}
    assert hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest() == out["overlay_sha256"]
    assert run(mod, **valid_kwargs(name)) == out  # deterministic
    tampered = copy.deepcopy(out)
    tampered["status"] = "TAMPERED"
    assert mod.verify_wave33_overlay_seal(tampered) is False
    assert mod.verify_wave33_overlay_seal({"overlay_sha256": "0" * 64}) is False
    assert mod.verify_wave33_overlay_seal("not a mapping") is False


@pytest.mark.parametrize("name", MODULE_NAMES)
def test_inputs_are_never_mutated(name):
    kw = valid_kwargs(name)
    before = copy.deepcopy(kw)
    run(MODS[name], **kw)
    assert kw == before


@pytest.mark.parametrize("name", MODULE_NAMES)
@pytest.mark.parametrize("bad_now", [True, False, 0, -5, 1.5, "1795996800000", None])
def test_clock_is_fail_closed(name, bad_now):
    kw = valid_kwargs(name)
    kw["now_ms"] = bad_now
    with pytest.raises(MODS[name].Wave33FundOverlayError):
        run(MODS[name], **kw)


@pytest.mark.parametrize("name", MODULE_NAMES)
@pytest.mark.parametrize("bad_age", [True, 0, -1, 1.5, 86_400_001])
def test_max_age_is_fail_closed(name, bad_age):
    kw = valid_kwargs(name)
    kw["max_age_ms"] = bad_age
    with pytest.raises(MODS[name].Wave33FundOverlayError):
        run(MODS[name], **kw)


@pytest.mark.parametrize("name", MODULE_NAMES)
def test_stale_and_future_telemetry_rejected(name):
    mod = MODS[name]
    with pytest.raises(mod.Wave33FundOverlayError) as stale:
        run(mod, **valid_kwargs(name, ts=NOW - 400_000))
    assert stale.value.code == "STALE_TELEMETRY"
    with pytest.raises(mod.Wave33FundOverlayError) as future:
        run(mod, **valid_kwargs(name, ts=NOW + 1))
    assert future.value.code == "FUTURE_TIMESTAMP"
    for bad_ts in (True, 1.5, "1795996799000", -1, None):
        with pytest.raises(mod.Wave33FundOverlayError):
            run(mod, **valid_kwargs(name, ts=bad_ts))
    run(mod, **valid_kwargs(name, ts=NOW))  # exactly-now is fine
    kw = valid_kwargs(name, ts=NOW - 400_000)
    kw["max_age_ms"] = 500_000  # a wider caller-chosen window accepts the same age
    run(mod, **kw)


@pytest.mark.parametrize("name", MODULE_NAMES)
def test_overlay_module_ast_zero_live_zero_ledger_and_paper_flags(name):
    path = ROOT / "apex" / "fund" / f"{name}.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                assert not a.name.startswith("apex.live"), (name, a.name)
                assert a.name not in {"apex.fund.ledger", "apex.fund.ledger_verify"}
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith("apex.live"), (name, mod)
            assert mod not in {"apex.fund.ledger", "apex.fund.ledger_verify"}
            assert not (mod == "apex" and any(a.name == "live" for a in node.names))
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id.lower() == "live_order_capable":
                    assert not (isinstance(node.value, ast.Constant) and node.value.value is True)
    mod = MODS[name]
    assert getattr(mod, "LIVE_ORDER_CAPABLE", False) is False
    assert getattr(mod, "EXECUTION_MODE", "PAPER_SHADOW_ONLY") == "PAPER_SHADOW_ONLY"
    assert "WAVE33_FUND_UPGRADED" in getattr(mod, "__all__", ["WAVE33_FUND_UPGRADED"])
    src = path.read_text(encoding="utf-8")
    assert src.count("WAVE33_FUND_UPGRADED: bool = True") == 1


@pytest.mark.parametrize("name", [n for n in MODULE_NAMES if n != "dynamic_rebalance_qp"])
def test_policy_helpers_drift_kamino_mt5_tables_match_runtime_constants(name):
    mod = MODS[name]
    assert mod._W33_DRIFT_PROGRAM_ID == pods_rt.DRIFT_PROGRAM_ID == mx.DRIFT_PROGRAM_ID == cs.DRIFT_PROGRAM_ID
    assert mod._W33_KAMINO_MARKET == pods_rt.KAMINO_MAIN_MARKET
    assert mod._W33_O4_MAX_ALERT_AGE_MS == 30_000
    for token in mod._W33_DRIFT_TOKENS:
        assert mx.is_hard_blocked_venue(token)
        assert cs.is_drift_blocked(token) or token == "driftperps"  # matrix-only alias
    for token in pods_rt.DRIFT_BLOCKED_TOKENS:
        assert mod._w33_is_drift(token)
    for bad in ("drift", "drift_v2", "Drift-V2", "driftprotocol", pods_rt.DRIFT_PROGRAM_ID, "gap_drift_book"):
        assert mod._w33_is_drift(bad) is True
    for ok in ("hyperliquid", "binance", "driven", "drifting", "kamino"):
        assert mod._w33_is_drift(ok) is False
    for bad in ("kamino", "klend", pods_rt.KAMINO_MAIN_MARKET):
        assert mod._w33_is_kamino(bad) is True
    assert mod._w33_is_mt5("icmarkets_mt5_demo") is True and mod._w33_is_mt5("hyperliquid") is False


@pytest.mark.parametrize("name", [n for n in MODULE_NAMES if n != "dynamic_rebalance_qp"])
def test_numeric_parser_rejects_bool_none_nan_inf_garbage_and_huge(name):
    mod = MODS[name]
    for bad in (True, False, None, float("nan"), float("inf"), -float("inf"), "NaN", "Infinity", "-inf", "", " ", "abc",
                "1e999", "12,5", [1], {"a": 1}, Decimal("NaN"), Decimal("Infinity"), "1" * 90):
        with pytest.raises(mod.Wave33FundOverlayError):
            mod._w33_dec(bad, "x")
    assert mod._w33_dec("1.25", "x") == D("1.25")
    assert mod._w33_dec(3, "x") == D(3)
    assert mod._w33_dec(0.5, "x") == D("0.5")
    assert mod._w33_dec(D("-0"), "x") == 0
    with pytest.raises(mod.Wave33FundOverlayError):
        mod._w33_dec("5", "x", hi=4)
    with pytest.raises(mod.Wave33FundOverlayError):
        mod._w33_dec("-1", "x", lo=0)


def test_o4_gate_semantics_identical_across_modules():
    for name in MODULE_NAMES:
        mod = MODS[name]
        assert mod._w33_o4_gate(None, NOW)["status"] == "ABSENT"
        clear = mod._w33_o4_gate({"now_ms": NOW - 1000, "o4_vetoed_tokens": []}, NOW)
        assert clear["status"] == "CLEAR" and clear["freeze_openings"] is False
        frozen = mod._w33_o4_gate({"now_ms": NOW - 1000, "o4_global_freeze": True}, NOW)
        assert frozen["freeze_openings"] is True and frozen["status"] == "ACTIVE"
        tok = mod._w33_o4_gate({"now_ms": NOW - 1000, "o4_vetoed_tokens": ["pepe"]}, NOW)
        assert tok["vetoed_tokens"] == frozenset({"PEPE"}) and tok["freeze_openings"] is False
        nohold = mod._w33_o4_gate({"now_ms": NOW - 1, "self_defence": {"verdict": "APEX_SELF_DEFENCE_NO_HOLD"}}, NOW)
        assert nohold["freeze_openings"] is True
        for bad in (
            {"now_ms": NOW - 31_000},            # stale (> 30 s)
            {"now_ms": NOW + 61_000},            # too far in the future
            {"now_ms": True},                    # bool timestamp
            {"now_ms": NOW, "o4_global_freeze": 1},
            {"now_ms": NOW, "o4_vetoed_tokens": [" x"]},
            {"now_ms": NOW, "o4_vetoed_tokens": "PEPE"},
            {"now_ms": NOW, "self_defence": {"verdict": "WHATEVER"}},
            [],
            "alert",
        ):
            gate = mod._w33_o4_gate(bad, NOW)
            assert gate["status"] == "INVALID_FAIL_CLOSED" and gate["freeze_openings"] is True, (name, bad)
    # parity with the live gate's age rule (read-only import of the constant is NOT done: AST says no apex.live)
    src = (ROOT / "apex" / "live" / "order_gate.py").read_text(encoding="utf-8")
    assert "O4_MAX_ALERT_AGE_MS = 30_000" in src and "O4_MAX_FUTURE_SKEW_MS = 60_000" in src


# =============================================================================================== 1. grand stack
def _engine_savings(descs):
    eng = cb.CenterBookCrossEngine()
    objs = [cb.PodOrderDesire(**{**{"desk": "paper_book", "venue": "hyperliquid"}, **d}) for d in descs]
    return eng.net_and_cross(objs, now_ms=NOW, max_age_ms=300_000)


def test_m1_standalone_vs_stacked_federated_savings_attribution_matches_engine():
    ds = [desire("a", "1"), desire("b", "-0.6"), desire("c", "-0.2", reduce_only=True, current_qty="0.5")]
    engine = _engine_savings([{k: v for k, v in d.items() if k != "ts_ms"} | {"ts_ms": TS} for d in ds])
    stacked = run(M1, pod_mode="STACKED_FEDERATED", desires=ds, now_ms=NOW)
    alone = run(M1, pod_mode="STANDALONE", desires=ds, now_ms=NOW)
    exp = engine.savings_total_usd.quantize(D("0.0001"))
    assert D(stacked["crossing_attribution"]["realized_savings_usd"]) == exp > 0
    assert D(stacked["crossing_attribution"]["counterfactual_savings_usd"]) == 0
    assert D(alone["crossing_attribution"]["realized_savings_usd"]) == 0
    assert D(alone["crossing_attribution"]["counterfactual_savings_usd"]) == exp
    assert stacked["crossing"]["signed_qty_conservation_exact"] is True
    assert D(stacked["crossing"]["qty_conservation_max_error"]) == 0
    assert D(stacked["crossing"]["gross_desired_notional_usd"]) == engine.gross_desired_notional_usd
    assert stacked["crossing_attribution"]["savings_are_cost_side_not_alpha"] is True
    assert stacked["status"] == "OK" and stacked["orders_emitted"] is True


def test_m1_modes_pause_shadow_and_invalid():
    ds = [desire("a", "1"), desire("b", "-0.6"), desire("c", "-0.2", reduce_only=True, current_qty="0.5")]
    paused = run(M1, pod_mode="PAUSED", desires=ds, now_ms=NOW)
    assert paused["orders_emitted"] is False
    assert codes(paused) == ["POD_PAUSED_OPENING_BLOCKED"]
    assert {v["subject"] for v in paused["vetoes"]} == {"a:BTC", "b:BTC"}
    assert paused["reduction_immunity"]["reductions_accepted"] == 1
    assert paused["crossing"]["desires_accepted"] == 1
    shadow = run(M1, pod_mode="SHADOW_OBSERVE", desires=ds, now_ms=NOW)
    assert shadow["orders_emitted"] is False and shadow["status"] == "OK"
    assert D(shadow["crossing_attribution"]["realized_savings_usd"]) == 0
    for bad in ("stacked_federated", "LIVE", "", None, 1):
        with pytest.raises(M1.Wave33FundOverlayError):
            run(M1, pod_mode=bad, desires=ds, now_ms=NOW)


def test_m1_drift_mt5_o4_vetoes_and_reduction_immunity():
    ds = [
        desire("a", "1"),
        desire("d", "1", venue="drift_v2"),                                   # Drift opening
        desire("e", "-1", venue="Drift", reduce_only=True),                   # Drift reduction: still banned
        desire("m", "1", venue="mt5", account_mode="LIVE"),                   # MT5 non-demo
        desire("n", "1", venue="mt5", account_mode="DEMO", asset="XAUUSD", mid="2400"),
        desire("r", "-0.5", reduce_only=True, current_qty="1"),
    ]
    out = run(M1, pod_mode="STACKED_FEDERATED", desires=ds, now_ms=NOW)
    assert {(v["code"], v["subject"]) for v in out["vetoes"]} == {
        ("DRIFT_HARD_BLOCKED", "d:BTC"), ("DRIFT_HARD_BLOCKED", "e:BTC"), ("MT5_LIVE_FORBIDDEN", "m:BTC"),
    }
    assert out["status"] == "PARTIAL" and out["crossing"]["desires_accepted"] == 3
    assert out["reduction_immunity"]["reductions_withheld_by_non_compliance_gates"] == 0

    frozen = {"now_ms": NOW - 5_000, "o4_global_freeze": True}
    out = run(M1, pod_mode="STACKED_FEDERATED", desires=[desire("a", "1"), desire("r", "-0.5", reduce_only=True, current_qty="1"),
                                                            desire("h", "-1", urgency_override="HALT")], now_ms=NOW, o4_alert=frozen)
    assert [v["subject"] for v in out["vetoes"]] == ["a:BTC"] and codes(out) == ["O4_SELF_DEFENCE_OPENING_BLOCKED"]
    assert out["reduction_immunity"]["reductions_accepted"] == 2 and out["o4"]["freeze_openings"] is True
    tok = run(M1, pod_mode="STACKED_FEDERATED", desires=[desire("a", "1", asset="PEPE", mid="0.00001"), desire("b", "1")],
              now_ms=NOW, o4_alert={"now_ms": NOW - 1, "o4_vetoed_tokens": ["pepe"]})
    assert [v["subject"] for v in tok["vetoes"]] == ["a:PEPE"] and tok["crossing"]["desires_accepted"] == 1
    stale = run(M1, pod_mode="STACKED_FEDERATED", desires=[desire("a", "1")], now_ms=NOW, o4_alert={"now_ms": NOW - 90_000})
    assert stale["o4"] == {"status": "INVALID_FAIL_CLOSED", "freeze_openings": True} and stale["status"] == "VETOED"
    allv = run(M1, pod_mode="STACKED_FEDERATED", desires=[desire("d", "1", venue="drift")], now_ms=NOW)
    assert allv["status"] == "VETOED" and allv["crossing"]["desires_accepted"] == 0


def test_m1_unsafe_desires_fail_closed():
    for bad in (
        desire("a", True), desire("a", float("nan")), desire("a", "Infinity"), desire("a", None),
        desire("a", "1", mid="0"), desire("a", "1", mid=float("inf")), desire("a", "1", ts=None),
        desire("bad id!", "1"), desire("a", "1", reduce_only="yes"), desire("a", "1", urgency_override="BOGUS"),
    ):
        with pytest.raises(M1.Wave33FundOverlayError):
            run(M1, pod_mode="STACKED_FEDERATED", desires=[bad], now_ms=NOW)
    with pytest.raises(M1.Wave33FundOverlayError):
        run(M1, pod_mode="STACKED_FEDERATED", desires="oops", now_ms=NOW)
    # a failing numeric in a SECOND desire must not be silently dropped
    with pytest.raises(M1.Wave33FundOverlayError):
        run(M1, pod_mode="STACKED_FEDERATED", desires=[desire("a", "1"), desire("b", True)], now_ms=NOW)
    empty = run(M1, pod_mode="STANDALONE", desires=[], now_ms=NOW)
    assert empty["status"] == "OK" and empty["crossing"]["desires_accepted"] == 0


AB_OK = {"legacy_sharpe": "1.0", "upgraded_sharpe": "2.61", "t_stat": "2.36", "pbo": "0.1173", "n_obs": 400,
         "real_data": True, "data_sha256": "b" * 64}


@pytest.mark.parametrize(
    "patch,label,claimable",
    [
        ({}, "REAL_DATA_ATTRIBUTED", True),
        ({"real_data": False, "data_sha256": None}, "SYNTHETIC_NOT_ATTRIBUTABLE", False),
        ({"n_obs": 119}, "REAL_DATA_INSUFFICIENT_SAMPLE", False),
        ({"pbo": "0.51"}, "REAL_DATA_OVERFIT_PBO", False),
        ({"t_stat": "1.99"}, "REAL_DATA_NOT_SIGNIFICANT", False),
        ({"upgraded_sharpe": "0.9"}, "REAL_DATA_NO_IMPROVEMENT", False),
    ],
)
def test_m1_master_fund_ab_honest_attribution(patch, label, claimable):
    ab = {**AB_OK, **patch}
    out = run(M1, pod_mode="STANDALONE", desires=[], now_ms=NOW, master_fund_ab=ab)["master_fund_ab"]
    assert out["label"] == label and out["claimable"] is claimable
    assert out["crossing_savings_excluded_from_alpha"] is True
    if claimable:
        assert D(out["attributed_delta_sharpe"]) == D("1.6100")
        assert D(out["pbo_haircut_delta_sharpe"]) == dq(str(D("1.61") * (1 - D("0.1173"))))
    else:
        assert D(out["attributed_delta_sharpe"]) == 0 and D(out["pbo_haircut_delta_sharpe"]) == 0


def test_m1_master_fund_ab_rejects_unsafe_evidence():
    for patch in ({"real_data": 1}, {"real_data": "yes"}, {"t_stat": float("nan")}, {"pbo": "1.5"}, {"pbo": True},
                  {"n_obs": 0}, {"n_obs": 12.5}, {"legacy_sharpe": None}, {"data_sha256": "short"}, {"data_sha256": None}):
        with pytest.raises(M1.Wave33FundOverlayError):
            run(M1, pod_mode="STANDALONE", desires=[], now_ms=NOW, master_fund_ab={**AB_OK, **patch})
    with pytest.raises(M1.Wave33FundOverlayError):
        run(M1, pod_mode="STANDALONE", desires=[], now_ms=NOW, master_fund_ab="not-a-mapping")


# =============================================================================================== 2. prime
def test_m2_constants_have_parity_with_bocpd_and_runtime():
    assert set(M2.WAVE33_REGIME_STATE_CAPS) == set(bc.ALL_SNAPSHOT_STATES)
    assert M2.WAVE33_MIN_SIZE_MULTIPLIER == bc.MIN_SIZE_MULTIPLIER
    assert M2.WAVE33_MAX_STOP_WIDTH_MULTIPLIER == bc.MAX_STOP_WIDTH_MULTIPLIER
    assert (M2.WAVE33_BOX_ELEVATED_BP, M2.WAVE33_BOX_THRESHOLD_BP, M2.WAVE33_BOX_CRISIS_BP) == (
        pods_rt.BOX_STRESS_ELEVATED_BP, pods_rt.BOX_STRESS_THRESHOLD_BP, pods_rt.BOX_STRESS_CRISIS_BP)
    assert all(D("0") < c <= D("1") for c in M2.WAVE33_REGIME_STATE_CAPS.values())
    assert M2.WAVE33_STOP_ATR_MULTIPLE == D("4")


@pytest.mark.parametrize(
    "bp,expected",
    [("-50", "1"), ("0", "1"), ("59.99", "1"), ("60", "1"), ("80", "0.75"), ("100", "0.25"), ("129.99", "0.25"), ("130", "0"), ("500", "0")],
)
def test_m2_box_stress_cut_exact(bp, expected):
    assert M2.wave33_box_stress_multiplier(bp) == D(expected)


def test_m2_box_stress_rejects_unsafe():
    for bad in (True, None, float("nan"), "inf", "x", 1e9):
        with pytest.raises(M2.Wave33FundOverlayError):
            M2.wave33_box_stress_multiplier(bad)


def _prime(state="STABLE", size="1", stop="1", box="10", sleeves=None, **kw):
    sl = sleeves or [{"sleeve_id": "trend", "weight": "0.4", "side": "long", "entry_price": "60000", "atr20": "900"}]
    return run(M2, sleeves=sl, regime={"ts_ms": TS, "state": state, "recommended_size_multiplier": size, "stop_width_multiplier": stop},
               box_stress_bp=box, now_ms=NOW, **kw)


@pytest.mark.parametrize("state", sorted(bc.ALL_SNAPSHOT_STATES))
def test_m2_regime_throttle_caps_every_bocpd_state(state):
    out = _prime(state=state, size="1")
    cap = M2.WAVE33_REGIME_STATE_CAPS[state]
    assert D(out["regime"]["size_multiplier"]) == min(cap, D("0.15") if state == "UNDETERMINED" else cap)
    assert D(out["sleeves"][0]["weight_out"]) == (D("0.4") * D(out["new_risk_multiplier"])).quantize(D("0.000001"))
    # a model that recommends LESS than the cap keeps its smaller number
    assert D(_prime(state=state, size="0.2")["regime"]["size_multiplier"]) == min(D("0.2"), cap, D("0.15") if state == "UNDETERMINED" else D("1"))


def test_m2_stop_envelope_is_exactly_4x_atr_times_width_and_cash_is_conserved():
    out = _prime(state="CHANGEPOINT_TRIGGER", size="0.5", stop="1.8", box="80", sleeves=[
        {"sleeve_id": "long_s", "weight": "0.4", "side": "long", "entry_price": "60000", "atr20": "900"},
        {"sleeve_id": "short_s", "weight": "0.3", "side": "short", "entry_price": "3000", "atr20": "60"},
    ])
    long_row, short_row = out["sleeves"]
    assert D(long_row["stop_distance"]) == D("4") * D("900") * D("1.8") == D("6480")
    assert D(long_row["stop_price"]) == D("60000") - D("6480")
    assert D(short_row["stop_price"]) == D("3000") + D("4") * D("60") * D("1.8")
    assert D(out["new_risk_multiplier"]) == D("0.35") * D("0.75")
    assert D(out["weights_out_total"]) + D(out["cash_released"]) == D(out["weights_in_total"])
    assert out["weight_never_increased"] is True and out["stop_atr_multiple"] == "4"
    assert D(out["regime"]["stop_width_multiplier"]) == D("1.8")


def test_m2_reductions_are_immune_and_crisis_blocks_only_new_risk():
    sleeves = [
        {"sleeve_id": "new_risk", "weight": "0.4", "side": "long", "entry_price": "100", "atr20": "2"},
        {"sleeve_id": "exit", "weight": "0.2", "side": "long", "entry_price": "100", "atr20": "30", "reduce_only": True},
        {"sleeve_id": "halted", "weight": "0.1", "side": "short", "entry_price": "100", "atr20": "2", "urgency_override": "HALT"},
        {"sleeve_id": "flat", "weight": "0.1", "side": "short", "entry_price": "100", "atr20": "2", "urgency_override": "FLATTEN"},
    ]
    out = _prime(state="UNDETERMINED", size="0.15", box="130", sleeves=sleeves, o4_alert={"now_ms": NOW - 1, "o4_global_freeze": True})
    rows = {r["sleeve_id"]: r for r in out["sleeves"]}
    assert D(rows["new_risk"]["weight_out"]) == 0 and D(rows["new_risk"]["multiplier_applied"]) == 0
    for sid, w in (("exit", "0.2"), ("halted", "0.1"), ("flat", "0.1")):
        assert D(rows[sid]["weight_out"]) == D(w) and D(rows[sid]["multiplier_applied"]) == 1 and rows[sid]["reduction"]
    assert {v["code"] for v in out["vetoes"]} == {"R2_BOX_STRESS_CRISIS_NEW_RISK_BLOCKED", "O4_SELF_DEFENCE_OPENING_BLOCKED"}
    assert {v["subject"] for v in out["vetoes"]} == {"new_risk"}
    # a reduction whose stop would be non-positive still passes (informational only)
    assert rows["exit"]["stop_price"] is None


def test_m2_drift_mt5_kamino_vetoes_and_unsafe_inputs():
    sleeves = [
        {"sleeve_id": "ok", "weight": "0.2", "side": "long", "entry_price": "100", "atr20": "1"},
        {"sleeve_id": "dr", "weight": "0.2", "side": "long", "entry_price": "100", "atr20": "1", "venue": "drift_v2", "reduce_only": True},
        {"sleeve_id": "mt", "weight": "0.2", "side": "long", "entry_price": "100", "atr20": "1", "venue": "mt5", "account_mode": "REAL"},
    ]
    out = _prime(sleeves=sleeves)
    assert {(v["code"], v["subject"]) for v in out["vetoes"]} == {("DRIFT_HARD_BLOCKED", "dr"), ("MT5_LIVE_FORBIDDEN", "mt")}
    assert D({r["sleeve_id"]: r for r in out["sleeves"]}["dr"]["weight_out"]) == 0
    base = {"sleeve_id": "x", "weight": "0.2", "side": "long", "entry_price": "100", "atr20": "1"}
    for patch in ({"weight": True}, {"weight": "1.5"}, {"weight": float("nan")}, {"side": "LONG"}, {"entry_price": "0"},
                  {"atr20": "-1"}, {"atr20": None}, {"sleeve_id": "bad id"}, {"reduce_only": "no"}, {"urgency_override": "NUKE"}):
        with pytest.raises(M2.Wave33FundOverlayError):
            _prime(sleeves=[{**base, **patch}])
    with pytest.raises(M2.Wave33FundOverlayError):
        _prime(sleeves=[base, base])  # duplicate id
    with pytest.raises(M2.Wave33FundOverlayError):
        _prime(state="PANIC")
    with pytest.raises(M2.Wave33FundOverlayError):
        _prime(size="1.5")
    with pytest.raises(M2.Wave33FundOverlayError):
        _prime(stop="3")
    with pytest.raises(M2.Wave33FundOverlayError):
        _prime(box=True)
    nonpos = _prime(sleeves=[{"sleeve_id": "n", "weight": "0.2", "side": "long", "entry_price": "10", "atr20": "5"}])
    assert codes(nonpos) == ["STOP_ENVELOPE_NONPOSITIVE"] and D(nonpos["sleeves"][0]["weight_out"]) == 0


# =============================================================================================== 3. netter
def _engine_cross(descs):
    objs = [cb.PodOrderDesire(**{"desk": "paper_book", "venue": "hyperliquid", **d}) for d in descs]
    return cb.CenterBookCrossEngine().net_and_cross(objs, now_ms=NOW, max_age_ms=300_000)


def _fills(out):
    return {(r["pod_id"], r["venue"], r["asset"]): (D(r["internal_filled_qty"]), D(r["external_residual_qty"]))
            for r in out["crossing"]["pod_fills"]}


def test_m3_hamilton_fills_match_center_book_engine_including_reduction_first_and_remainders():
    descs = [
        {"pod_id": "p1", "asset": "BTC", "delta_qty": "0.00000003", "mid_price": "60000", "ts_ms": TS},
        {"pod_id": "p2", "asset": "BTC", "delta_qty": "0.00000003", "mid_price": "60000", "ts_ms": TS},
        {"pod_id": "p3", "asset": "BTC", "delta_qty": "0.00000003", "mid_price": "60000", "ts_ms": TS},
        {"pod_id": "q1", "asset": "BTC", "delta_qty": "-0.00000004", "mid_price": "60000", "ts_ms": TS},
        {"pod_id": "q2", "asset": "BTC", "delta_qty": "-0.00000002", "mid_price": "60000", "ts_ms": TS, "reduce_only": True},
        {"pod_id": "r1", "asset": "ETH", "delta_qty": "2", "mid_price": "3000", "ts_ms": TS, "reduce_only": True},
        {"pod_id": "r2", "asset": "ETH", "delta_qty": "3", "mid_price": "3000", "ts_ms": TS},
        {"pod_id": "r3", "asset": "ETH", "delta_qty": "-4", "mid_price": "3000", "ts_ms": TS},
        {"pod_id": "r4", "asset": "SOL", "delta_qty": "10", "mid_price": "150", "ts_ms": TS, "current_qty": "-30"},  # position-reducing
        {"pod_id": "r5", "asset": "SOL", "delta_qty": "-4", "mid_price": "150", "ts_ms": TS},
    ]
    out = run(M3, stack_desires=descs, now_ms=NOW)
    eng = _engine_cross(descs)
    assert out["hamilton_exact_conservation"] is True
    eng_fills = {(a.pod_id, a.venue, a.asset): (abs(a.internal_filled_qty), a.external_residual_qty) for a in eng.pod_attributions}
    mine = _fills(out)
    assert set(mine) == set(eng_fills)
    for key, (internal, external) in mine.items():
        assert abs(internal) == eng_fills[key][0], key
        assert external == eng_fills[key][1], key
    # reductions fill first: q2 (reduce_only) is fully crossed before q1
    assert abs(mine[("q2", "hyperliquid", "BTC")][0]) == D("0.00000002")
    eng_ext = {(s.venue, s.asset): s.net_external_signed_qty for s in eng.asset_summaries}
    for (venue, asset), signed in eng_ext.items():
        total = sum(v[1] for k, v in mine.items() if k[1:] == (venue, asset))
        assert total == signed


def test_m3_conservation_holds_on_random_books_and_matches_engine():
    rng = random.Random(33)
    for _ in range(25):
        descs = []
        for i in range(rng.randint(2, 7)):
            q = D(rng.randint(1, 9999)) / D(10 ** rng.randint(0, 4))
            descs.append({"pod_id": f"pod{i}", "asset": rng.choice(["BTC", "ETH"]), "delta_qty": q * rng.choice([1, -1]),
                          "mid_price": "100", "ts_ms": TS, "reduce_only": rng.random() < 0.2})
        out = run(M3, stack_desires=descs, now_ms=NOW)
        assert out["hamilton_exact_conservation"] is True
        eng = _engine_cross(descs)
        eng_fills = {(a.pod_id, a.venue, a.asset): (abs(a.internal_filled_qty), a.external_residual_qty) for a in eng.pod_attributions}
        for key, (internal, external) in _fills(out).items():
            assert (abs(internal), external) == eng_fills[key]
        total_in = sum((D(str(d["delta_qty"])) for d in descs), D(0))
        total_ext = sum((v[1] for v in _fills(out).values()), D(0))
        internal_net = sum((v[0] for v in _fills(out).values()), D(0))
        assert total_ext + internal_net == total_in  # internal fills net to exactly zero across the book


EXPOSURE_FIXTURES = {
    "orthogonal": {"a": {"BTC": "1000"}, "b": {"ETH": "1000"}, "c": {"SOL": "1000"}},
    "same_direction": {"a": {"BTC": "1000", "ETH": "20"}, "b": {"BTC": "900", "ETH": "30"}, "c": {"BTC": "1100", "ETH": "10"}},
    "partially_crowded": {"a": {"BTC": "1000", "ETH": "300"}, "b": {"BTC": "800", "ETH": "-100"}, "c": {"SOL": "500", "BTC": "100"}},
    "hedged_gross_heavy": {"a": {"BTC": "5000", "ETH": "-4900"}, "b": {"BTC": "-4900", "ETH": "5000"}, "c": {"BTC": "10", "ETH": "5"}},
    "single_pod": {"a": {"BTC": "1000"}},
}


@pytest.mark.parametrize("fixture", sorted(EXPOSURE_FIXTURES))
def test_m3_effective_rank_and_alert_level_match_netting_fragility_monitor(fixture):
    exposures = {p: {a: D(v) for a, v in row.items()} for p, row in EXPOSURE_FIXTURES[fixture].items()}
    ours = M3.wave33_netting_fragility(exposures)
    ref = cb.NettingFragilityMonitor().evaluate(pod_exposures=exposures)
    assert ours["alert_level"] == ref.alert_level
    assert abs(ours["effective_rank"] - ref.effective_rank) < D("1e-20")
    assert abs(ours["normalized_effective_rank"] - ref.normalized_effective_rank) < D("1e-20")
    assert abs(ours["top_factor_variance_share"] - ref.top_factor_variance_share) < D("1e-20")
    assert ours["max_possible_rank"] == ref.max_possible_rank
    assert M3.WAVE33_FRAGILITY_THRESHOLDS["alert_norm_erank"] == cb.NettingFragilityConfig().alert_norm_erank_threshold
    assert M3.WAVE33_FRAGILITY_THRESHOLDS["elevated_g2n"] == cb.NettingFragilityConfig().elevated_g2n_ratio


def test_m3_crowding_levels_scale_openings_but_never_reductions():
    assert set(M3.WAVE33_CROWDING_SIZE_MULTIPLIERS) == set(cb.VALID_ALERT_LEVELS)
    crowded = {"a": {"BTC": "1000", "ETH": "5"}, "b": {"BTC": "990", "ETH": "6"}, "c": {"BTC": "1010", "ETH": "4"}}
    descs = [
        desire("a", "1"), desire("b", "0.9"), desire("c", "1.1"),
        desire("x", "-0.2", reduce_only=True, current_qty="0.2", asset="ETH", mid="3000"),
    ]
    out = run(M3, stack_desires=descs, pod_exposures=crowded, now_ms=NOW)
    assert out["fragility"]["alert_level"] == "NETTING_FRAGILITY_ALERT"
    by = {(r["venue"], r["asset"]): r for r in out["external_orders_after_crowding"]}
    assert by[("hyperliquid", "BTC")]["withheld_by_crowding"] is True and D(by[("hyperliquid", "BTC")]["signed_qty_out"]) == 0
    assert D(by[("hyperliquid", "ETH")]["signed_qty_out"]) == D("-0.2")  # the reduction passes untouched
    assert ("NETTING_FRAGILITY_OPENING_BLOCKED", "hyperliquid:BTC") in {(v["code"], v["subject"]) for v in out["vetoes"]}
    assert out["status"] == "PARTIAL"
    mild = run(M3, stack_desires=[desire("a", "1"), desire("b", "-0.4")], pod_exposures={"a": {"BTC": "1000", "ETH": "300"},
               "b": {"BTC": "800", "ETH": "-100"}, "c": {"SOL": "500", "BTC": "100"}}, now_ms=NOW)
    assert mild["fragility"]["alert_level"] == "ELEVATED_CROWDING"
    only = mild["external_orders_after_crowding"][0]
    assert D(only["signed_qty_out"]) == D(only["signed_qty_in"]) * D("0.5")
    healthy = run(M3, stack_desires=[desire("a", "1"), desire("b", "1", asset="ETH", mid="3000"), desire("c", "1", asset="SOL", mid="150")], now_ms=NOW)
    assert healthy["fragility"]["alert_level"] == "GREEN" and healthy["status"] == "OK"


def test_m3_vetoes_o4_and_unsafe_inputs():
    descs = [desire("a", "1"), desire("d", "-1", venue="drift_v2", reduce_only=True), desire("m", "1", venue="mt5", account_mode="LIVE"),
             desire("r", "-0.1", reduce_only=True, current_qty="0.1")]
    out = run(M3, stack_desires=descs, now_ms=NOW, o4_alert={"now_ms": NOW - 1, "o4_global_freeze": True})
    assert {(v["code"], v["subject"]) for v in out["vetoes"]} == {
        ("DRIFT_HARD_BLOCKED", "d:BTC"), ("MT5_LIVE_FORBIDDEN", "m:BTC"), ("O4_SELF_DEFENCE_OPENING_BLOCKED", "a:BTC"),
        ("O4_SELF_DEFENCE_OPENING_BLOCKED", "m:BTC")}  # an item can carry several veto codes
    assert out["reduction_immunity"] == {"reductions_total": 2, "reductions_accepted": 1}
    for bad in (desire("a", True), desire("a", float("nan")), desire("a", "1", mid="-1"), desire("a", "1", ts=NOW + 5),
                desire("a", "1", reduce_only=1), desire("a", "1", current_qty="x"), desire("a", None)):
        with pytest.raises(M3.Wave33FundOverlayError):
            run(M3, stack_desires=[bad], now_ms=NOW)
    with pytest.raises(M3.Wave33FundOverlayError):
        run(M3, stack_desires=[desire("a", "1")], pod_exposures={"a": {"BTC": float("nan")}}, now_ms=NOW)


# =============================================================================================== 4. multi-exec
def _order(pod="p", asset="ETH", qty="1", mid="3000", hl="300", alpha="95", **kw):
    rec = {"pod_id": pod, "asset": asset, "signed_qty": qty, "mid_price": mid, "half_life_s": hl, "expected_alpha_bps": alpha, "ts_ms": TS}
    rec.update(kw)
    return rec


def test_m4_cancel_priority_alo_promotion_and_demotion_with_measured_rtt():
    assert M4.WAVE33_CANCEL_PRIORITY_MAX_RTT_MS == mx.MAX_CANCEL_PRIORITY_RTT_MS
    assert M4.WAVE33_CANCEL_PRIORITY_ALO_ADVERSE_FACTOR == ag.CANCEL_PRIORITY_ALO_ADVERSE_FACTOR
    no_credit = run(M4, orders=[_order()], now_ms=NOW)["routed_orders"][0]
    credit = run(M4, orders=[_order()], now_ms=NOW, cancel_rtt_ms="25")["routed_orders"][0]
    assert no_credit["scheduler_route"] == "IMMEDIATE_IOC" and no_credit["route"] == "IMMEDIATE_IOC"
    assert credit["scheduler_route"] == "IMMEDIATE_IOC" and credit["route"] == "PASSIVE_ALO_POST_ONLY"
    assert credit["cancel_priority_promoted"] is True and credit["priority_rank"] == 3
    assert D(credit["cancel_priority_alo_net_bps"]) == dq(str(D(credit["alo_gain_bps"]) - D(credit["decay_loss_alo_bps"]) * D("0.6")))
    slow = run(M4, orders=[_order()], now_ms=NOW, cancel_rtt_ms="41")["routed_orders"][0]  # > 40 ms: no credit
    assert slow["route"] == "IMMEDIATE_IOC" and slow["cancel_priority_promoted"] is False
    demote = run(M4, orders=[_order(asset="BTC", mid="60000", alpha="58")], now_ms=NOW)["routed_orders"][0]
    keep = run(M4, orders=[_order(asset="BTC", mid="60000", alpha="58")], now_ms=NOW, cancel_rtt_ms="25")["routed_orders"][0]
    assert demote["scheduler_route"] == "PASSIVE_ALO_POST_ONLY" and demote["route"] == "IMMEDIATE_IOC" and demote["cancel_priority_demoted"] is True
    assert keep["route"] == "PASSIVE_ALO_POST_ONLY" and keep["cancel_priority_demoted"] is False
    off_hl = run(M4, orders=[_order(venue="binance")], now_ms=NOW, cancel_rtt_ms="25")["routed_orders"][0]
    assert off_hl["route"] == off_hl["scheduler_route"] and off_hl["cancel_priority_promoted"] is False  # HL-only rule


def test_m4_routes_match_the_scheduler_and_reductions_always_ioc_priority_zero():
    sched = cb.AlphaDecayUrgencyScheduler()
    orders = [
        _order("slow", "BTC", "1", "60000", hl="90000", alpha="5"),
        _order("fast", "ETH", "-5", "3000", hl="30"),
        _order("big", "SOL", "50000", "150", hl="1800", alpha="30"),
        _order("exit", "SOL", "-100", "150", reduce_only=True, hl="90000"),
        _order("halt", "HYPE", "10", "30", urgency_override="HALT", hl="90000"),
        _order("ro2", "BTC", "-1", "60000", urgency_override="REDUCE_ONLY", hl="90000"),
        _order("stop", "ETH", "-1", "3000", urgency_override="STOP_EXIT", hl="90000"),
    ]
    out = run(M4, orders=orders, now_ms=NOW)
    by = {r["pod_id"]: r for r in out["routed_orders"]}
    for o in orders:
        ref = sched.schedule_order(asset=o["asset"], signed_qty=D(o["signed_qty"]), mid_price=D(o["mid_price"]), pod_id=o["pod_id"],
                                   half_life_s=D(o["half_life_s"]), expected_alpha_bps=D(o["expected_alpha_bps"]),
                                   reduce_only=bool(o.get("reduce_only") or o.get("urgency_override") == "REDUCE_ONLY"),
                                   urgency_override=o["urgency_override"] if o.get("urgency_override") in {"HALT", "FLATTEN", "STOP_EXIT"} else None)
        assert by[o["pod_id"]]["scheduler_route"] == ref.route
        assert by[o["pod_id"]]["priority_rank"] == ref.priority_rank
    for pid in ("exit", "halt", "ro2", "stop"):
        assert by[pid]["route"] == "IMMEDIATE_IOC" and by[pid]["priority_rank"] == 0 and by[pid]["reduction"] is True
    assert by["slow"]["route"] != "IMMEDIATE_IOC" and by["slow"]["priority_rank"] > 0
    ranks = [r["priority_rank"] for r in out["routed_orders"]]
    assert ranks == sorted(ranks) and ranks[:4] == [0, 0, 0, 0]  # reductions are always routed first
    assert out["reduction_immunity"] == {"reductions_total": 4, "reductions_routed_immediate_ioc_priority0": 4}


def test_m4_reduction_bypass_survives_o4_freeze_cancel_priority_and_o4_blocks_openings_only():
    frozen = {"now_ms": NOW - 1, "o4_global_freeze": True}
    out = run(M4, orders=[_order("open", "ETH"), _order("exit", "ETH", "-1", reduce_only=True)], now_ms=NOW, o4_alert=frozen, cancel_rtt_ms="1")
    assert [r["pod_id"] for r in out["routed_orders"]] == ["exit"] and out["routed_orders"][0]["route"] == "IMMEDIATE_IOC"
    assert codes(out) == ["O4_SELF_DEFENCE_OPENING_BLOCKED"] and out["status"] == "PARTIAL"
    drift = run(M4, orders=[_order("d", venue="drift_v2", reduce_only=True, qty="-1"), _order("m", venue="mt5", account_mode="LIVE"),
                            _order("ok", venue="mt5", account_mode="demo", asset="XAUUSD", mid="2400")], now_ms=NOW)
    assert {(v["code"], v["subject"]) for v in drift["vetoes"]} == {("DRIFT_HARD_BLOCKED", "d:ETH"), ("MT5_LIVE_FORBIDDEN", "m:ETH")}
    assert [r["pod_id"] for r in drift["routed_orders"]] == ["ok"]


def test_m4_unsafe_orders_fail_closed():
    for patch in ({"signed_qty": True}, {"signed_qty": float("nan")}, {"signed_qty": "0"}, {"mid_price": "-3"}, {"mid_price": float("inf")},
                  {"ts_ms": None}, {"reduce_only": "true"}, {"urgency_override": "NUKE"}, {"half_life_s": True},
                  {"expected_alpha_bps": float("nan")}, {"pod_id": "bad id"}):
        with pytest.raises(M4.Wave33FundOverlayError):
            run(M4, orders=[_order(**patch)], now_ms=NOW)
    for bad_rtt in (True, "-1", float("nan"), "abc"):
        with pytest.raises(M4.Wave33FundOverlayError):
            run(M4, orders=[_order()], now_ms=NOW, cancel_rtt_ms=bad_rtt)
    with pytest.raises(M4.Wave33FundOverlayError):
        run(M4, orders="oops", now_ms=NOW)


# =============================================================================================== 5. dynamic QP
def _qp(cur, tgt, widths, **kw):
    return run(M5, current_weights=cur, target_weights=tgt, conformal_halfwidths=widths, snapshot_ts_ms=TS, now_ms=NOW,
               factor_neutral=kw.pop("factor_neutral", False), **kw)


def test_m5_turnover_penalty_is_exact_and_uncertainty_monotone():
    out = _qp({"BTC": "0.3"}, {"BTC": "0.5"}, {"BTC": "0.2"})
    row = out["assets"][0]
    lam = D("1") * (1 + D("4") * D("0.2"))
    shrink = 1 / (1 + lam)
    assert D(row["turnover_penalty_lambda"]) == dq(str(lam), "0.000001")
    assert D(row["adding_shrink"]) == dq(str(shrink), "0.000001")
    assert D(row["executed_trade"]) == dq(str(D("0.2") * shrink), "0.00000001")
    assert D(row["weight_out"]) == dq(str(D("0.3") + D("0.2") * shrink), "0.00000001")
    prev = D("1")
    for w in ("0", "0.1", "0.5", "1", "3", "4.99"):
        s = D(_qp({"BTC": "0"}, {"BTC": "0.5"}, {"BTC": w})["assets"][0]["adding_shrink"])
        assert s < prev or w == "0"
        prev = s
    capped = D(_qp({"BTC": "0"}, {"BTC": "0.5"}, {"BTC": "5"})["assets"][0]["adding_shrink"])
    assert capped == D(_qp({"BTC": "0"}, {"BTC": "0.5"}, {"BTC": "500"})["assets"][0]["adding_shrink"])  # width capped at 5
    zero_pen = _qp({"BTC": "0.3"}, {"BTC": "0.5"}, {"BTC": "9"}, base_turnover_penalty="0")["assets"][0]
    assert D(zero_pen["executed_trade"]) == D("0.2")  # no penalty configured -> trade passes untouched
    assert out["turnover_saved"] == str(dq(str(D("0.2") - D("0.2") * shrink), "0.00000001"))


def test_m5_reducing_legs_are_never_shrunk_and_sign_flip_splits_exactly():
    out = _qp({"BTC": "0.3", "ETH": "-0.2", "SOL": "0.1"}, {"BTC": "0.1", "ETH": "0.1", "SOL": "0"}, {"BTC": "9", "ETH": "1.5", "SOL": "9"})
    rows = {r["asset"]: r for r in out["assets"]}
    assert D(rows["BTC"]["executed_trade"]) == D("-0.2") and D(rows["BTC"]["adding_part"]) == 0  # pure reduction untouched
    assert D(rows["SOL"]["executed_trade"]) == D("-0.1") and D(rows["SOL"]["weight_out"]) == 0
    eth = rows["ETH"]
    assert D(eth["reducing_part"]) == D("0.2") and D(eth["adding_part"]) == D("0.1")
    lam = D("1") * (1 + D("4") * D("1.5"))
    assert D(eth["executed_trade"]) == dq(str(D("0.2") + D("0.1") / (1 + lam)), "0.00000001")
    assert D(eth["reducing_part"]) + D(eth["adding_part"]) == D(eth["target_weight"]) - D(eth["current_weight"])


def test_m5_o4_and_reduce_only_asset_lock_block_openings_but_never_reductions():
    cur, tgt, w = {"BTC": "0.3", "ETH": "-0.2"}, {"BTC": "0.5", "ETH": "0.1"}, {"BTC": "0.2", "ETH": "0.2"}
    frozen = _qp(cur, tgt, w, o4_alert={"now_ms": NOW - 1, "o4_global_freeze": True})
    rows = {r["asset"]: r for r in frozen["assets"]}
    assert D(rows["BTC"]["executed_trade"]) == 0 and D(rows["BTC"]["adding_shrink"]) == 0
    assert D(rows["ETH"]["executed_trade"]) == D("0.2")  # the flatten leg of the flip still executes in full
    assert codes(frozen) == ["O4_SELF_DEFENCE_OPENING_BLOCKED"] and frozen["status"] == "PARTIAL"
    locked = _qp(cur, tgt, w, reduce_only_assets=["btc"])
    assert codes(locked) == ["REDUCE_ONLY_ASSET_OPENING_BLOCKED"]
    assert D({r["asset"]: r for r in locked["assets"]}["BTC"]["executed_trade"]) == 0
    tok = _qp(cur, tgt, w, o4_alert={"now_ms": NOW - 1, "o4_vetoed_tokens": ["btc"]})
    assert D({r["asset"]: r for r in tok["assets"]}["BTC"]["executed_trade"]) == 0 and D({r["asset"]: r for r in tok["assets"]}["ETH"]["executed_trade"]) > D("0.2")
    stale = _qp(cur, tgt, w, o4_alert={"now_ms": NOW - 31_000})
    assert stale["o4"]["status"] == "INVALID_FAIL_CLOSED"


def test_m5_missing_conformal_width_is_treated_as_maximum_uncertainty_not_zero():
    out = _qp({"BTC": "0"}, {"BTC": "0.5", "SOL": "0.2"}, {"BTC": "0.2"})
    assert out["conformal_width_missing_assets"] == ["SOL"]
    rows = {r["asset"]: r for r in out["assets"]}
    assert D(rows["SOL"]["uncertainty_halfwidth"]) == D("5") and D(rows["SOL"]["adding_shrink"]) < D(rows["BTC"]["adding_shrink"])
    assert _qp({"BTC": "0.2"}, {"BTC": "0.2"}, {})["conformal_width_missing_assets"] == []  # untouched asset is not flagged


def test_m5_fixed_point_parser_is_exact_and_fail_closed():
    p = M5._w33_parse_fx
    S = 10 ** 12
    assert p("0.3", "x") == 3 * S // 10 and p(D("1E-7"), "x") == S // 10 ** 7 and p("1e-7", "x") == S // 10 ** 7
    assert p(1, "x") == S and p(0.5, "x") == S // 2 and p("-2.5", "x") == -5 * S // 2 and p("+.5", "x") == S // 2
    assert p("0.0000000000005", "x") == 0 and p("0.0000000000015", "x") == 2  # round half even on the 13th digit
    for bad in (True, None, float("nan"), float("inf"), "nan", "-Infinity", "", "  ", "1_0", "0x10", "1e999", "--1", "1.2.3", D("NaN"), [1], "e5"):
        with pytest.raises(M5.Wave33FundOverlayError):
            p(bad, "x")
    with pytest.raises(M5.Wave33FundOverlayError):
        p("11", "x", hi=10)
    for bad in ({"BTC": True}, {"BTC": float("nan")}, {"BTC": "11"}, {"BTC": None}, {"bad id": "0.1"}):
        with pytest.raises(M5.Wave33FundOverlayError):
            _qp({"BTC": "0"}, bad, {"BTC": "1"})
    for bad_w in ({"BTC": "-1"}, {"BTC": True}, {"BTC": float("nan")}):
        with pytest.raises(M5.Wave33FundOverlayError):
            _qp({"BTC": "0"}, {"BTC": "0.1"}, bad_w)
    for patch in ({"base_turnover_penalty": True}, {"uncertainty_gain": "-1"}, {"factor_neutral": "yes"}, {"reduce_only_assets": "BTC"}):
        with pytest.raises(M5.Wave33FundOverlayError):
            _qp({"BTC": "0"}, {"BTC": "0.1"}, {"BTC": "1"}, **patch)


def test_m5_pure_python_sha256_and_canonical_json_match_hashlib_and_json():
    rng = random.Random(5)
    for n in list(range(0, 130)) + [255, 256, 1000]:
        data = bytes(rng.randrange(256) for _ in range(n))
        assert M5._w33_sha256_hex(data) == hashlib.sha256(data).hexdigest()
    samples = [
        {"b": 1, "a": [True, False, None, "x"], "n": {"z": "quote\"back\\slash\nline\ttab\rcr\b\f", "u": "café ☃ \U0001f600 \x00\x1f\x7f"}},
        [], {}, {"k": []}, {"": ""}, {"neg": -5, "big": 10 ** 30},
    ]
    for obj in samples:
        assert M5._w33_canon(obj) == json.dumps(obj, sort_keys=True, separators=(",", ":"))
    with pytest.raises(TypeError):
        M5._w33_canon({"f": 1.5})


def test_m5_factor_neutralizer_matches_center_book_orthogonal_hedge_overlay():
    loadings = {"BTC": {"MKT": "1.0", "ALT": "0.1"}, "ETH": {"MKT": "1.1", "ALT": "0.6"}, "SOL": {"MKT": "1.3", "ALT": "1.0"}}
    cur, tgt = {"BTC": "0.30", "ETH": "0.10", "SOL": "0.05"}, {"BTC": "0.35", "ETH": "0.15", "SOL": "0.10"}
    out = _qp(cur, tgt, {"BTC": "0", "ETH": "0", "SOL": "0"}, factor_neutral=True, equity_usd="100000", factor_loadings=loadings,
              base_turnover_penalty="0")
    hedge = out["factor_neutralizer"]
    net = {r["asset"]: D(r["weight_out"]) * 100000 for r in out["assets"]}
    ref = cb.NettingFragilityMonitor().compute_orthogonal_hedge_overlay(net, loadings, hedge_instruments=["BTC", "ETH", "SOL"])
    assert abs(D(hedge["drift_l2_before_usd"]) - ref.drift_l2_before_usd) < D("0.02")
    assert D(hedge["drift_l2_after_usd"]) <= D("0.02") and ref.drift_l2_after_usd < D("1e-9")
    assert all(t["reduce_only"] is True for t in hedge["hedge_tickets"])
    for t in hedge["hedge_tickets"]:
        assert abs(D(t["signed_notional_usd"]) - ref.hedge_notional_by_asset_usd[t["asset"]]) < D("0.05")
    capped = _qp(cur, tgt, {"BTC": "0", "ETH": "0", "SOL": "0"}, factor_neutral=True, equity_usd="100000", factor_loadings=loadings,
                 base_turnover_penalty="0", max_hedge_notional_usd="1000")
    assert all(abs(D(t["signed_notional_usd"])) <= D("1000.01") for t in capped["factor_neutralizer"]["hedge_tickets"])
    assert D(capped["factor_neutralizer"]["drift_l2_after_usd"]) <= D(capped["factor_neutralizer"]["drift_l2_before_usd"])
    assert _qp(cur, tgt, {"BTC": "0"}, factor_neutral=True)["factor_neutralizer_skipped_reason"] == "EQUITY_USD_NOT_SUPPLIED"
    assert _qp(cur, tgt, {"BTC": "0"}, factor_neutral=True, equity_usd="1000")["factor_neutralizer_skipped_reason"] == "FACTOR_LOADINGS_NOT_SUPPLIED"
    with pytest.raises(M5.Wave33FundOverlayError):
        _qp(cur, tgt, {"BTC": "0"}, factor_neutral=True, equity_usd="0", factor_loadings=loadings)


def test_m5_module_stays_inside_its_import_whitelist_without_decimal_hashlib_json():
    tree = ast.parse((ROOT / "apex" / "fund" / "dynamic_rebalance_qp.py").read_text(encoding="utf-8"))
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            roots.add((node.module or "").split(".")[0])
    assert roots <= {"__future__", "dataclasses", "math", "typing", "numpy", "scipy"}


# =============================================================================================== 6. certifier
@pytest.mark.parametrize("family", sorted(M6.WAVE33_CLOSED_FAMILIES))
def test_m6_every_closed_failure_family_is_rejected(family):
    base = valid_kwargs("benchmark_certifier")["candidate"]
    for variant in (family, family.upper(), family.replace("_", "-"), family.replace("_", ".")):
        out = run(M6, candidate={**base, "family": variant}, now_ms=NOW)
        assert out["certification_gate"] == "BLOCKED" and out["closed_family"] is True
        assert "CLOSED_FAMILY_REJECTED" in codes(out) and out["status"] == "VETOED"
    ok = run(M6, candidate={**base, "family": "carry_sameday"}, now_ms=NOW)
    assert ok["certification_gate"] == "ELIGIBLE_FOR_BENCHMARK_CERTIFICATION" and ok["status"] == "OK" and ok["closed_family"] is False
    assert ok["premortem"]["verdict"] == "PROMOTE_TO_REGISTERED_TRIAL" and D(ok["premortem"]["survival_score"]) == D("85.00")


def test_m6_closed_family_list_has_parity_with_the_registered_failures():
    assert M6.WAVE33_CLOSED_FAMILIES == frozenset({
        "roc_reset", "buy_the_breakers", "lead_lag", "hour_season", "round_numbers", "stopgrid", "xyz_mom", "cascade_fade", "futures_delist"})


def test_m6_prefix_sha256_causality_is_required():
    base = valid_kwargs("benchmark_certifier")["candidate"]
    for bad, expect in (
        (None, "CAUSALITY_PROOF_MISSING"),
        ("proof", "CAUSALITY_PROOF_MISSING"),
        ({**GOOD_CAUSALITY, "prefix_sha256": "xyz"}, "CAUSALITY_PREFIX_SHA256_MISSING_OR_MALFORMED"),
        ({**GOOD_CAUSALITY, "prefix_sha256": "A" * 64}, "CAUSALITY_PREFIX_SHA256_MISSING_OR_MALFORMED"),
        ({**GOOD_CAUSALITY, "causal_invariant_holds": False}, "CAUSALITY_INVARIANT_NOT_PROVEN"),
        ({**GOOD_CAUSALITY, "causal_invariant_holds": "yes"}, "CAUSALITY_INVARIANT_NOT_PROVEN"),
        ({**GOOD_CAUSALITY, "prefix_identical": False}, "CAUSALITY_PREFIX_CHANGED_BY_FUTURE"),
    ):
        out = run(M6, candidate={**base, "causality": bad}, now_ms=NOW)
        assert expect in codes(out), (bad, codes(out))
        assert out["certification_gate"] == "BLOCKED" and out["causality_proven"] is False
    # a proof produced by the real Wave 32-B causality harness is accepted
    frames = [(NOW - 3000 + i * 1000, mx.build_default_reference_quotes(NOW - 3000 + i * 1000)) for i in range(4)]
    mutated = copy.deepcopy(frames)
    first_venue = sorted(mutated[-1][1])[0]
    first_field = sorted(mutated[-1][1][first_venue])[0]
    mutated[-1][1][first_venue][first_field] = "123456789"
    proof = mx.prove_causality_prefix_sha256(frames, cutoff_index=1, mutated_future_frames=mutated)
    assert proof["causal_invariant_holds"] is True
    out = run(M6, candidate={**base, "causality": proof}, now_ms=NOW)
    assert out["causality_proven"] is True and out["certification_gate"] == "ELIGIBLE_FOR_BENCHMARK_CERTIFICATION"


def test_m6_premortem_recomputation_matches_the_alpha_genesis_engine_for_every_synthesised_candidate():
    assert M6.WAVE33_PREMORTEM_WEIGHTS == dict(ag.PREMORTEM_KILLER_WEIGHTS)
    assert sum(M6.WAVE33_PREMORTEM_WEIGHTS.values()) == 1
    assert M6.WAVE33_PROMOTE_MIN_SURVIVAL == D("72.00") and M6.WAVE33_PARK_BELOW_SURVIVAL == D("45.00")
    cands = [c for c in ag.synthesize_meta_opportunities() if c.premortem is not None]
    assert len(cands) >= 30
    verdicts = set()
    for c in cands:
        rep = c.premortem.to_dict()
        mine = M6.wave33_survival_from_killers(rep["killers"])
        assert mine["survival_score"] == D(rep["edge_survival_score"]), c.candidate_id
        assert mine["verdict"] == rep["verdict"], c.candidate_id
        assert mine["fatal_killers"] == sorted(rep["fatal_killers"]) and mine["severe_killers"] == sorted(rep["severe_killers"])
        verdicts.add(rep["verdict"])
        out = run(M6, candidate={"strategy_id": "cand_x", "family": "fresh_family", "ts_ms": TS, "causality": GOOD_CAUSALITY, "premortem": rep}, now_ms=NOW)
        assert ("PREMORTEM_SURVIVAL_GATE_NOT_PASSED" in codes(out)) is (rep["verdict"] != "PROMOTE_TO_REGISTERED_TRIAL")
        assert not any(v["code"].endswith("CLAIM_MISMATCH") for v in out["vetoes"])
    assert verdicts == set(ag.VERDICTS)  # the corpus exercises PROMOTE / FIX / COUPLE / PARK


def test_m6_fatal_lookahead_caps_and_claim_tampering_is_refused():
    base = valid_kwargs("benchmark_certifier")["candidate"]
    fatal = run(M6, candidate={**base, "premortem": {"killers": killers("95", fatal="LOOKAHEAD_LEAK")}}, now_ms=NOW)
    assert D(fatal["premortem"]["survival_score"]) == D("25.00") and fatal["premortem"]["verdict"] == "PARK_NO_EDGE"
    assert fatal["premortem"]["fatal_killers"] == ["LOOKAHEAD_LEAK"]
    other = run(M6, candidate={**base, "premortem": {"killers": killers("95", fatal="FEE_TIER_SHOCK")}}, now_ms=NOW)
    assert D(other["premortem"]["survival_score"]) == D("30.00")
    sev = run(M6, candidate={**base, "premortem": {"killers": killers("95", severe=("LATENCY_DECAY",))}}, now_ms=NOW)
    assert D(sev["premortem"]["survival_score"]) < D("71") and sev["premortem"]["verdict"] == "FIX_EXECUTION_FIRST"
    many = run(M6, candidate={**base, "premortem": {"killers": killers("95", severe=("LATENCY_DECAY", "FEE_TIER_SHOCK", "LIQUIDITY_VACUUM_10X"))}}, now_ms=NOW)
    assert D(many["premortem"]["survival_score"]) == D("44.50") and many["premortem"]["verdict"] == "PARK_NO_EDGE"
    lie = run(M6, candidate={**base, "premortem": {"killers": killers("30", severity="WARN"), "edge_survival_score": "99.00", "verdict": "PROMOTE_TO_REGISTERED_TRIAL"}}, now_ms=NOW)
    assert {"PREMORTEM_SCORE_CLAIM_MISMATCH", "PREMORTEM_VERDICT_CLAIM_MISMATCH", "PREMORTEM_SURVIVAL_GATE_NOT_PASSED"} <= set(codes(lie))
    assert lie["certification_gate"] == "BLOCKED"


def test_m6_unsafe_premortem_and_candidate_inputs_fail_closed():
    base = valid_kwargs("benchmark_certifier")["candidate"]
    ks = killers()
    for bad in (ks[:-1], ks + [ks[0]], [{**ks[0], "killer_id": "NOT_A_KILLER"}] + ks[1:], [{**ks[0], "survival_score": True}] + ks[1:],
                [{**ks[0], "survival_score": "101"}] + ks[1:], [{**ks[0], "survival_score": float("nan")}] + ks[1:],
                [{**ks[0], "severity": "OK"}] + ks[1:], "killers", None):
        with pytest.raises(M6.Wave33FundOverlayError):
            run(M6, candidate={**base, "premortem": {"killers": bad}}, now_ms=NOW)
    for patch in ({"strategy_id": "bad id"}, {"family": None}, {"family": "bad family!"}, {"premortem": None}, {"ts_ms": True}):
        with pytest.raises(M6.Wave33FundOverlayError):
            run(M6, candidate={**base, **patch}, now_ms=NOW)
    with pytest.raises(M6.Wave33FundOverlayError):
        run(M6, candidate={**base, "premortem": {"killers": killers(), "edge_survival_score": True}}, now_ms=NOW)
    assert M6.REGISTRY_TRIALS == run(M6, **valid_kwargs("benchmark_certifier"))["registered_trials_floor"]


# =============================================================================================== 7. master executor
def test_m7_six_presets_match_the_composable_runtime_and_each_dispatches():
    assert tuple(sorted(M7.WAVE33_PRESET_IDS)) == tuple(sorted(pods_rt.STACK_PRESETS)) and len(M7.WAVE33_PRESET_IDS) == 6
    for pid, preset in pods_rt.STACK_PRESETS.items():
        members = [{"pod_id": p} for p in preset["pod_ids"]]
        out = run(M7, preset_id=pid, pods=members, desires=[desire(preset["pod_ids"][0], "1")], now_ms=NOW)
        assert out["preset_id"] == pid and out["status"] == "OK"
        assert out["dispatch"] == preset["default_execution_mode"]
        assert all(p["in_preset"] and not p["openings_blocked"] for p in out["pods"])
    with pytest.raises(M7.Wave33FundOverlayError):
        run(M7, preset_id="NOT_A_PRESET", pods=[], desires=[], now_ms=NOW)
    for bad in (None, 5, "solo_pod"):
        with pytest.raises(M7.Wave33FundOverlayError):
            run(M7, preset_id=bad, pods=[], desires=[], now_ms=NOW)


def test_m7_mixed_mode_crosses_only_federated_pods_and_routes_standalone_directly():
    pods = [{"pod_id": "carry_sameday"}, {"pod_id": "bn_carry_atr4x_regime", "mode": "STANDALONE"}, {"pod_id": "weekend_fade_unfiltered"},
            {"pod_id": "r1_box_financing", "mode": "SHADOW_OBSERVE"}]
    ds = [desire("carry_sameday", "1"), desire("weekend_fade_unfiltered", "-0.5"), desire("bn_carry_atr4x_regime", "-0.3"),
          desire("r1_box_financing", "2")]
    out = run(M7, preset_id="CARRY_FADE_CORE", pods=pods, desires=ds, now_ms=NOW)
    assert out["dispatch"] == "MIXED_MODE" and out["status"] == "OK"
    ref = _engine_cross([{k: v for k, v in d.items()} for d in ds[:2]])
    assert D(out["stacked_federated_crossing"]["savings_total_usd"]) == ref.savings_total_usd.quantize(D("0.0001")) > 0
    assert out["stacked_federated_crossing"]["signed_qty_conservation_exact"] is True
    assert out["stacked_federated_crossing"]["desires_accepted"] == 2
    assert [o["pod_id"] for o in out["standalone_external_orders"]] == ["bn_carry_atr4x_regime"]
    assert out["standalone_external_orders"][0]["route"] == "DIRECT_EXTERNAL_NO_CROSSING"  # the standalone SELL never crosses the federated BUY
    assert out["shadow_observe_desires"] == 1 and out["orders_emitted"] == 1 + 1


def test_m7_custom_select_and_membership_rules():
    out = run(M7, preset_id="SOLO_POD", pods=[{"pod_id": "carry_sameday"}, {"pod_id": "some_other_pod"}],
              desires=[desire("some_other_pod", "1"), desire("carry_sameday", "1")], now_ms=NOW)
    assert codes(out) == ["POD_NOT_IN_PRESET", "POD_REFUSED_OPENING_BLOCKED"] and out["status"] == "PARTIAL"
    custom = run(M7, preset_id="CUSTOM_SELECT", pods=[{"pod_id": "anything_goes", "mode": "STANDALONE"}, {"pod_id": "also_ok", "mode": "STACKED_FEDERATED"}],
                 desires=[desire("anything_goes", "1"), desire("also_ok", "-1")], now_ms=NOW)
    assert custom["status"] == "OK" and custom["dispatch"] == "MIXED_MODE"
    undeclared = run(M7, preset_id="CUSTOM_SELECT", pods=[{"pod_id": "a"}], desires=[desire("ghost", "1")], now_ms=NOW)
    assert codes(undeclared) == ["POD_NOT_DECLARED"] and undeclared["status"] == "VETOED"
    for bad in ({"mode": "LIVE"}, {"mode": None}, {"pod_id": "bad id"}):
        with pytest.raises(M7.Wave33FundOverlayError):
            run(M7, preset_id="CUSTOM_SELECT", pods=[{"pod_id": "a", **bad}], desires=[], now_ms=NOW)
    with pytest.raises(M7.Wave33FundOverlayError):
        run(M7, preset_id="CUSTOM_SELECT", pods=[{"pod_id": "a"}, {"pod_id": "a"}], desires=[], now_ms=NOW)


def test_m7_pause_drift_kamino_mt5_and_o4_hard_vetoes_with_reduction_immunity():
    pods = [
        {"pod_id": "p_ok", "mode": "STACKED_FEDERATED"},
        {"pod_id": "p_paused", "mode": "PAUSED"},
        {"pod_id": "p_banned", "mode": "STANDALONE", "venue": "drift_v2"},
        {"pod_id": "p_kam", "mode": "STANDALONE", "flash_provider": "kamino", "flash_fee_bps": "0"},
        {"pod_id": "p_kam_ok", "mode": "STANDALONE", "flash_provider": "kamino", "flash_fee_bps": "0", "kamino_reserve_decoded": True},
        {"pod_id": "p_live_fx", "mode": "STANDALONE", "venue": "mt5", "account_mode": "LIVE"},
        {"pod_id": "p_demo_fx", "mode": "STANDALONE", "venue": "mt5", "account_mode": "DEMO"},
    ]
    ds = [desire("p_ok", "1"), desire("p_paused", "1"), desire("p_paused", "-1", asset="ETH", mid="3000", reduce_only=True),
          desire("p_banned", "1"), desire("p_banned", "-1", asset="ETH", mid="3000", reduce_only=True),
          desire("p_kam", "1"), desire("p_kam", "-1", asset="SOL", mid="150", reduce_only=True),
          desire("p_kam_ok", "1", asset="HYPE", mid="30"), desire("p_live_fx", "1", asset="XAUUSD", mid="2400"),
          desire("p_demo_fx", "1", asset="EURUSD", mid="1.1")]
    out = run(M7, preset_id="CUSTOM_SELECT", pods=pods, desires=ds, now_ms=NOW)
    vs = {(v["code"], v["subject"]) for v in out["vetoes"]}
    assert ("DRIFT_HARD_BLOCKED", "p_banned") in vs and ("POD_ABSOLUTE_REFUSAL_APPLIED", "p_banned:BTC") in vs
    assert ("POD_ABSOLUTE_REFUSAL_APPLIED", "p_banned:ETH") in vs  # even the reduce_only desire: Drift is a legal ban
    assert ("KAMINO_ZERO_FLASH_FEE_UNVERIFIED", "p_kam") in vs and ("POD_REFUSED_OPENING_BLOCKED", "p_kam:BTC") in vs
    assert ("MT5_LIVE_FORBIDDEN", "p_live_fx") in vs and ("POD_ABSOLUTE_REFUSAL_APPLIED", "p_live_fx:XAUUSD") in vs
    assert ("POD_PAUSED_OPENING_BLOCKED", "p_paused:BTC") in vs
    assert not any(s.startswith("p_kam_ok") or s.startswith("p_demo_fx") for _, s in vs)
    routed = {o["pod_id"] + ":" + o["asset"] for o in out["standalone_external_orders"]}
    assert {"p_paused:ETH", "p_kam:SOL", "p_kam_ok:HYPE", "p_demo_fx:EURUSD"} <= routed  # reductions + clean pods pass
    assert not any(r.startswith(("p_banned", "p_live_fx:")) for r in routed)
    frozen = run(M7, preset_id="CUSTOM_SELECT", pods=[{"pod_id": "a", "mode": "STANDALONE"}],
                 desires=[desire("a", "1"), desire("a", "-1", asset="ETH", mid="3000", urgency_override="FLATTEN")], now_ms=NOW,
                 o4_alert={"now_ms": NOW - 1, "o4_global_freeze": True})
    assert [o["asset"] for o in frozen["standalone_external_orders"]] == ["ETH"] and codes(frozen) == ["O4_SELF_DEFENCE_OPENING_BLOCKED"]
    assert frozen["reduction_immunity"]["reductions_accepted"] == 1
    for bad in ({"flash_fee_bps": True}, {"flash_fee_bps": float("nan")}, {"flash_provider": "bad provider!"}, {"kamino_reserve_decoded": "yes", "flash_provider": "kamino", "flash_fee_bps": "0"}):
        with pytest.raises(M7.Wave33FundOverlayError):
            run(M7, preset_id="CUSTOM_SELECT", pods=[{"pod_id": "a", "mode": "STANDALONE", **bad}], desires=[], now_ms=NOW)


def test_m7_kamino_zero_bp_policy_matches_the_wave32_matrix_validator():
    for provider, fee, decoded in (("kamino", "0", False), ("kamino", "0", True), ("kamino", "1", False), ("klend", "0", False), ("marginfi_v2", "0", False)):
        try:
            mx.validate_kamino_flash_fee(provider, fee, kamino_reserve_decoded=decoded, verified_marginfi_v2=False)
            engine_refuses = False
        except mx.EdgeMatrixValidationError:
            engine_refuses = True
        mine = M7._w33_hard_veto_codes(["x"], flash_provider=provider, flash_fee_bps=fee, kamino_reserve_decoded=decoded)
        if provider in ("kamino", "klend"):
            assert ("KAMINO_ZERO_FLASH_FEE_UNVERIFIED" in mine) is engine_refuses, (provider, fee, decoded)


# =============================================================================================== 8. router
def _route(tickets, **kw):
    return run(M8, tickets=tickets, plan_ts_ms=kw.pop("plan_ts_ms", TS), now_ms=kw.pop("now_ms", NOW), **kw)


def test_m8_every_router_venue_resolves_into_the_15_venue_matrix_with_exact_fee_scoring():
    assert set(M8.WAVE33_ROUTER_VENUE_MAP.values()) <= set(mx.VENUE_IDS) and len(mx.VENUE_IDS) == 15
    for venue, mid in M8.WAVE33_ROUTER_VENUE_MAP.items():
        spec = mx.get_venue_spec(mid)
        ticket = {"venue": venue, "symbol": "BTC", "notional_usd": "10000", "account_mode": "DEMO", "reduce_only": mid == "hyperevm"}
        out = _route([ticket], corewriter_delay_ms="1000")
        row = out["routed_tickets"][0]
        assert row["matrix_venue_id"] == mid and row["matrix_rank"] == spec.rank_index and row["matrix_status"] == spec.status
        assert D(row["fee_bps"]) == spec.taker_fee_bps
        half = D("2.0") if mid in {"hyperliquid", "binance", "bybit", "okx"} else D("4.0")
        assert D(row["all_in_cost_bps"]) == spec.taker_fee_bps + half
        assert D(row["estimated_cost_usd"]) == dq(str(D("10000") * (spec.taker_fee_bps + half) / D("10000")))
        assert row["funding_interval_hours"] == spec.funding_interval_hours
    maker = _route([{"venue": "hyperliquid", "symbol": "BTC", "notional_usd": "10000", "rebate_tier_reached": True}], execution_style="MAKER")["routed_tickets"][0]
    base = _route([{"venue": "hyperliquid", "symbol": "BTC", "notional_usd": "10000"}], execution_style="MAKER")["routed_tickets"][0]
    assert D(maker["fee_bps"]) == mx.get_venue_spec("hyperliquid").best_rebate_tier_bps == D("-0.3") and D(base["fee_bps"]) == D("1.5")


def test_m8_funding_clock_arithmetic_and_boundary_warning():
    out = _route([{"venue": "hyperliquid", "symbol": "BTC", "notional_usd": "1000"}, {"venue": "binance", "symbol": "BTC", "notional_usd": "1000"},
                  {"venue": "polymarket", "symbol": "X", "notional_usd": "1000"}], holding_hours="17")
    rows = {r["venue"]: r for r in out["routed_tickets"]}
    assert rows["hyperliquid"]["funding_settlements_in_window"] == 17 and rows["binance"]["funding_settlements_in_window"] == 2
    assert rows["hyperliquid"]["next_funding_clock_in_ms"] == 3_600_000 - NOW % 3_600_000
    assert rows["binance"]["next_funding_clock_in_ms"] == 28_800_000 - NOW % 28_800_000
    assert rows["polymarket"]["funding_interval_hours"] is None and rows["polymarket"]["next_funding_clock_in_ms"] is None
    near = NOW + 3_600_000 - 30_000  # 30 s before the next hourly funding clock
    warn = _route([{"venue": "hyperliquid", "symbol": "BTC", "notional_usd": "1000"},
                   {"venue": "hyperliquid", "symbol": "ETH", "notional_usd": "1000", "reduce_only": True}], now_ms=near, plan_ts_ms=near - 1000)
    flags = {r["symbol"]: r["funding_clock_boundary_warning"] for r in warn["routed_tickets"]}
    assert flags == {"BTC": True, "ETH": False}  # advisory only for openings; reductions are never flagged or delayed
    assert warn["status"] == "OK"


def test_m8_corewriter_delay_buffer_and_reduction_bypass():
    hevm = {"venue": "hyperevm", "symbol": "HYPE", "notional_usd": "900"}
    red = {"venue": "hyperevm", "symbol": "HYPE", "notional_usd": "400", "reduce_only": True}
    assert mx.MAX_COREWRITER_DELAY_MS == int(M8.WAVE33_COREWRITER_MAX_DELAY_MS)
    unmeasured = _route([hevm, red])
    assert [(v["code"]) for v in unmeasured["vetoes"]] == ["COREWRITER_DELAY_UNMEASURED"]
    assert len(unmeasured["routed_tickets"]) == 1 and unmeasured["routed_tickets"][0]["reduction"] is True
    ok = _route([hevm], corewriter_delay_ms="2500")
    assert D(ok["routed_tickets"][0]["corewriter_buffer_ms"]) == D("5000") and ok["status"] == "OK"
    edge = _route([hevm], corewriter_delay_ms="10000")
    assert D(edge["routed_tickets"][0]["corewriter_buffer_ms"]) == D("20000.00")
    over = _route([hevm, red], corewriter_delay_ms="10001")
    assert codes(over) == ["COREWRITER_DELAY_EXCEEDS_LIMIT"] and [r["reduction"] for r in over["routed_tickets"]] == [True]
    assert over["routed_tickets"][0]["corewriter_buffer_ms"] is None
    for bad in (True, "-1", float("nan"), "abc"):
        with pytest.raises(M8.Wave33FundOverlayError):
            _route([hevm], corewriter_delay_ms=bad)


def test_m8_drift_mt5_live_kamino_and_unknown_venue_blocks():
    tickets = [
        {"venue": "drift_v2", "symbol": "SOL", "notional_usd": "100", "reduce_only": True},
        {"venue": "mt5", "symbol": "XAUUSD", "notional_usd": "100", "account_mode": "LIVE"},
        {"venue": "mt5", "symbol": "XAUUSD", "notional_usd": "100"},                      # missing account mode: fail closed
        {"venue": "mt5", "symbol": "XAUUSD", "notional_usd": "100", "account_mode": "demo"},
        {"venue": "solana_dex", "symbol": "JUP", "notional_usd": "100", "flash_provider": "kamino", "flash_fee_bps": "0"},
        {"venue": "solana_dex", "symbol": "JUP", "notional_usd": "100", "flash_provider": "kamino", "flash_fee_bps": "0", "reduce_only": True},
        {"venue": "solana_dex", "symbol": "ORCA", "notional_usd": "100", "flash_provider": "kamino", "flash_fee_bps": "0", "kamino_reserve_decoded": True},
        {"venue": "madeup_dex", "symbol": "ZZZ", "notional_usd": "100"},
        {"venue": "hyperliquid", "symbol": "BTC", "notional_usd": "100", "vector": "drift_perps_arb"},
    ]
    out = _route(tickets)
    vs = [(v["code"], v["subject"]) for v in out["vetoes"]]
    assert vs.count(("MT5_LIVE_FORBIDDEN", "mt5:XAUUSD")) == 2
    assert ("DRIFT_HARD_BLOCKED", "drift_v2:SOL") in vs and ("DRIFT_HARD_BLOCKED", "hyperliquid:BTC") in vs
    assert ("KAMINO_ZERO_FLASH_FEE_UNVERIFIED", "solana_dex:JUP") in vs and ("VENUE_NOT_IN_15_VENUE_MATRIX", "madeup_dex:ZZZ") in vs
    routed = [(r["venue"], r["symbol"], r["reduction"]) for r in out["routed_tickets"]]
    assert ("mt5", "XAUUSD", False) in routed and ("solana_dex", "ORCA", False) in routed
    assert ("solana_dex", "JUP", True) in routed  # reduce_only Kamino ticket is not blocked by the 0 bp fee rule
    assert not any(v == "drift_v2" for v, _, _ in routed) and out["status"] == "PARTIAL"
    frozen = _route([{"venue": "hyperliquid", "symbol": "BTC", "notional_usd": "100"}, {"venue": "hyperliquid", "symbol": "BTC", "notional_usd": "50", "urgency_override": "FLATTEN"}],
                    o4_alert={"now_ms": NOW - 1, "o4_global_freeze": True})
    assert [r["reduction"] for r in frozen["routed_tickets"]] == [True] and codes(frozen) == ["O4_SELF_DEFENCE_OPENING_BLOCKED"]
    for bad in ({"notional_usd": True}, {"notional_usd": float("nan")}, {"notional_usd": "-5"}, {"venue": "bad venue"}, {"reduce_only": "no"},
                {"rebate_tier_reached": "yes"}, {"urgency_override": "NUKE"}):
        with pytest.raises(M8.Wave33FundOverlayError):
            _route([{"venue": "hyperliquid", "symbol": "BTC", "notional_usd": "100", **bad}])
    for kw in ({"execution_style": "LIMIT"}, {"holding_hours": True}, {"holding_hours": "-1"}):
        with pytest.raises(M8.Wave33FundOverlayError):
            _route([{"venue": "hyperliquid", "symbol": "BTC", "notional_usd": "100"}], **kw)


def test_m8_routes_a_real_router_plan_end_to_end():
    import datetime as dt

    from apex.fund.multi_venue_router import build_multi_venue_routing_plan

    scan = {"cross_venue_funding_spreads": [{"symbol": "BTC", "spread_ann_pct": "40", "breakeven_days": "3", "ext_venue": "binance", "action": "short HL"}],
            "hyperliquid_spot_perp_basis": [{"symbol": "ETH", "basis_bp": "12"}]}
    # The router adds its MT5 gold leg only while venue_calendar has the IC Markets CFD session open, so the plan is pinned to a
    # Wednesday session: on the wall clock the weekly Sunday nightly (gold closed) built a plan with no MT5 ticket at all.
    wed_open = dt.datetime(2026, 12, 2, 14, 0, tzinfo=dt.timezone.utc)
    plan = build_multi_venue_routing_plan(capital_usd=D("200000.00"), edge_scan=scan, mode="institutional", now_utc=wed_open)
    assert any(t["venue"] == "mt5" for t in plan["tickets"])
    assert plan["tickets_count"] >= 2
    failed_closed = _route(plan["tickets"])  # router tickets carry no account mode: MT5 must fail closed
    assert codes(failed_closed) == ["MT5_LIVE_FORBIDDEN"] and len(failed_closed["routed_tickets"]) == plan["tickets_count"] - 1
    out = _route(plan["tickets"], mt5_account_mode="DEMO")
    assert out["status"] == "OK" and len(out["routed_tickets"]) == plan["tickets_count"]
    assert _route(plan["tickets"], mt5_account_mode="LIVE")["status"] == "PARTIAL"
    assert all(r["matrix_venue_id"] in mx.VENUE_IDS for r in out["routed_tickets"])
    assert sum(1 for r in out["routed_tickets"] if r["matrix_venue_id"] == "icmarkets_mt5_demo") <= 1


# =============================================================================================== 9. omni stack
def test_m9_entropy_is_exact_and_the_gate_curve_is_monotone():
    assert M9.wave33_normalized_entropy(["0.5", "0.5"], "p") == 1 or abs(M9.wave33_normalized_entropy(["0.5", "0.5"], "p") - 1) < D("1e-40")
    assert abs(M9.wave33_normalized_entropy(["0.25"] * 4, "p") - 1) < D("1e-40")
    assert M9.wave33_normalized_entropy(["1", "0"], "p") == 0 and M9.wave33_normalized_entropy(["0", "1", "0"], "p") == 0
    h = M9.wave33_normalized_entropy(["0.9", "0.1"], "p")
    import decimal as _dec

    with _dec.localcontext() as ctx:
        ctx.prec = 50
        ref = -(D("0.9") * D("0.9").ln() + D("0.1") * D("0.1").ln()) / D(2).ln()
    assert abs(h - ref) < D("1e-45")
    for bad in ([], ["1"], ["0.5", "0.6"], ["0.5", "0.4"], [True, False], ["nan", "0.5"], ["-0.1", "1.1"], "01", None, [float("inf"), 0]):
        with pytest.raises(M9.Wave33FundOverlayError):
            M9.wave33_normalized_entropy(bad, "p")
    curve = [M9.wave33_entropy_multiplier(D(x)) for x in ("0", "0.5", "0.6", "0.7", "0.8", "0.9", "1")]
    assert curve[:3] == [1, 1, 1] and curve[-1] == D("0.25") and M9.wave33_entropy_multiplier(D("0.8")) == D("0.625")
    assert all(a >= b for a, b in zip(curve, curve[1:]))


def test_m9_collateral_stacking_credit_is_602bp_and_romc_matches_the_engine_allocator():
    assert M9.WAVE33_COLLATERAL_STACKING_BPS_PER_YEAR == D("602")
    units = [unit("carry", pnl="30000"), unit("trend", pnl="20000", vol="0.15", dd="0.12", conf="0.7"),
             unit("mev", model="ZERO_BALANCE_SHEET_FLASH", pnl="12000", denom="500", vol="0.2", dd="0.05", conf="0.5", cap="0.05", capacity="5000", venues=("hyperevm",))]
    out = run(M9, units=units, base_weights={"carry": "0.5", "trend": "0.4", "mev": "0.1"}, total_equity_usd="250000", regime="BOX_STRESS_100BP",
              stackable_collateral_usd={"carry": "50000"}, now_ms=NOW)
    credited = [unit("carry", pnl=str(D("30000") + D("50000") * D("0.0602"))), *units[1:]]
    profiles = [cs.CapitalUnitProfile(**{**u, "venues": tuple(u["venues"]), "expected_annual_net_pnl_usd": D(str(u["expected_annual_net_pnl_usd"])),
                                         "scarce_capital_denominator_usd": D(u["scarce_capital_denominator_usd"]), "ann_volatility": D(u["ann_volatility"]),
                                         "stress_max_drawdown": D(u["stress_max_drawdown"]), "evidence_confidence": D(u["evidence_confidence"]),
                                         "max_risk_cap_frac": D(u["max_risk_cap_frac"]), "max_capacity_usd": D(u["max_capacity_usd"])}) for u in credited]
    ref = cs.ScarceMarginCapitalAllocator().allocate(D("250000"), profiles, regime="BOX_STRESS_100BP")
    rows = {r["unit_id"]: r for r in out["units"]}
    for r in ref.rankings:
        assert D(rows[r.unit_id]["risk_adjusted_romc"]) == r.risk_adjusted_romc.quantize(D("0.000001"))
    assert D(rows["carry"]["stack_credit_usd_per_year"]) == D("3010.00") and D(rows["trend"]["stack_credit_usd_per_year"]) == 0
    plain = run(M9, units=units, base_weights={"carry": "0.5", "trend": "0.4", "mev": "0.1"}, total_equity_usd="250000", regime="BOX_STRESS_100BP", now_ms=NOW)
    assert D({r["unit_id"]: r for r in plain["units"]}["carry"]["risk_adjusted_romc"]) < D(rows["carry"]["risk_adjusted_romc"])
    assert out["collateral_stacking_bps_per_year"] == "602"


def test_m9_weights_sum_to_exactly_one_and_blend_endpoints_follow_base_or_romc():
    units = [unit("a", pnl="30000"), unit("b", pnl="20000", vol="0.15"), unit("c", pnl="9000", vol="0.2", dd="0.2")]
    base = {"a": "0.2", "b": "0.3", "c": "0.5"}
    kw = dict(units=units, base_weights=base, total_equity_usd="250000", regime="CALM_RISK_ON", now_ms=NOW)
    for beta in ("0", "0.25", "0.5", "1"):
        out = run(M9, blend=beta, **kw)
        assert D(out["weights_blended_total"]) == 1 and D(out["weights_out_total"]) == 1 and D(out["cash_held_by_entropy_gate"]) == 0
    zero = run(M9, blend="0", **kw)
    assert {r["unit_id"]: D(r["blended_weight"]) for r in zero["units"]} == {k: D(v) for k, v in base.items()}
    full = run(M9, blend="1", **kw)
    assert all(D(r["blended_weight"]) == D(r["romc_weight"]) for r in full["units"])
    for bad in ("2", "-0.1", True, float("nan")):
        with pytest.raises(M9.Wave33FundOverlayError):
            run(M9, blend=bad, **kw)
    assert M9._w33_normalize_exact({"x": D(1), "y": D(1), "z": D(1)}) == {"x": D("0.333334"), "y": D("0.333333"), "z": D("0.333333")}
    assert sum(M9._w33_normalize_exact({"x": D(1), "y": D(2), "z": D(4)}).values()) == 1


def test_m9_event_entropy_gate_scales_only_balance_sheet_models_and_never_reductions():
    units = [unit("margin"), unit("flash", model="ZERO_BALANCE_SHEET_FLASH", pnl="12000", denom="500", cap="0.05", capacity="5000", venues=("hyperevm",)),
             unit("exit", reduce_only=True, pnl="1000")]
    base = {"margin": "0.5", "flash": "0.2", "exit": "0.3"}
    events = [{"event_id": "fomc", "kind": "macro", "ts_ms": TS, "probs": ["0.4", "0.35", "0.25"]},
              {"event_id": "wx", "kind": "weather", "ts_ms": TS, "probs": ["0.9", "0.1"]}]
    out = run(M9, units=units, base_weights=base, total_equity_usd="250000", regime="CALM_RISK_ON", event_distributions=events, now_ms=NOW)
    rows = {r["unit_id"]: r for r in out["units"]}
    mult = D(out["entropy_gate"]["multiplier"])
    assert D(out["entropy_gate"]["max_normalized_entropy"]) == dq(str(M9.wave33_normalized_entropy(["0.4", "0.35", "0.25"])), "0.000001")
    assert mult < D("0.3")
    assert D(rows["margin"]["weight_out"]) == (D(rows["margin"]["blended_weight"]) * mult).quantize(D("0.000001"))
    assert D(rows["flash"]["weight_out"]) == D(rows["flash"]["blended_weight"]) and D(rows["flash"]["entropy_multiplier_applied"]) == 1
    assert D(rows["exit"]["weight_out"]) == D(rows["exit"]["blended_weight"]) and rows["exit"]["reduction"] is True
    assert D(out["cash_held_by_entropy_gate"]) == D(rows["margin"]["blended_weight"]) - D(rows["margin"]["weight_out"])
    assert D(out["weights_out_total"]) + D(out["cash_held_by_entropy_gate"]) == D(out["weights_blended_total"])
    calm = run(M9, units=units, base_weights=base, total_equity_usd="250000", regime="CALM_RISK_ON", now_ms=NOW,
               event_distributions=[{"event_id": "e", "kind": "macro", "ts_ms": TS, "probs": ["0.97", "0.02", "0.01"]}])
    assert D(calm["entropy_gate"]["multiplier"]) == 1 and calm["cash_held_by_entropy_gate"] == "0.000000"
    nothing = run(M9, units=units, base_weights=base, total_equity_usd="250000", regime="CALM_RISK_ON", now_ms=NOW)
    assert D(nothing["entropy_gate"]["multiplier"]) == 1 and nothing["entropy_gate"]["events"] == []


def test_m9_drift_o4_and_unsafe_input_handling():
    units = [unit("ok"), unit("dr", venues=("hyperliquid", "drift_v2"), reduce_only=True), unit("named", display_name="Drift Perps Desk"),
             unit("mt5u", venues=("mt5",))]
    out = run(M9, units=units, base_weights={"ok": "1"}, total_equity_usd="100000", regime="CALM_RISK_ON", now_ms=NOW)
    assert {(v["code"], v["subject"]) for v in out["vetoes"]} == {("DRIFT_HARD_BLOCKED", "dr"), ("DRIFT_HARD_BLOCKED", "named")} | (
        {("MT5_LIVE_FORBIDDEN", "mt5u")})
    assert [r["unit_id"] for r in out["units"]] == ["ok"] and out["status"] == "PARTIAL"
    frozen = run(M9, units=[unit("ok"), unit("exit", reduce_only=True)], base_weights={"ok": "0.5", "exit": "0.5"}, total_equity_usd="100000",
                 regime="CALM_RISK_ON", now_ms=NOW, o4_alert={"now_ms": NOW - 1, "o4_global_freeze": True})
    assert [r["unit_id"] for r in frozen["units"]] == ["exit"] and codes(frozen) == ["O4_SELF_DEFENCE_OPENING_BLOCKED"]
    base_kw = dict(units=[unit("ok")], base_weights={"ok": "1"}, total_equity_usd="100000", regime="CALM_RISK_ON", now_ms=NOW)
    for patch in ({"regime": "PARTY"}, {"regime": None}, {"total_equity_usd": "0"}, {"total_equity_usd": True}, {"total_equity_usd": float("nan")},
                  {"base_weights": {"ghost": "1"}}, {"base_weights": {"ok": "1.5"}}, {"base_weights": {"ok": True}}, {"units": []}, {"units": "x"},
                  {"stackable_collateral_usd": {"ok": "-1"}}, {"stackable_collateral_usd": {"ok": float("inf")}},
                  {"units": [unit("ok", reduce_only="no")]}, {"units": [unit("ok", pnl=True)]}, {"units": [{**unit("ok"), "venues": "hl"}]},
                  {"event_distributions": [{"event_id": "e", "kind": "sports", "ts_ms": TS, "probs": ["0.5", "0.5"]}]},
                  {"event_distributions": [{"event_id": "e", "kind": "macro", "ts_ms": TS, "probs": ["0.5", "0.6"]}]},
                  {"event_distributions": [{"event_id": "e", "kind": "macro", "ts_ms": NOW - 400_000, "probs": ["0.5", "0.5"]}]},
                  {"event_distributions": "x"}):
        with pytest.raises(M9.Wave33FundOverlayError):
            run(M9, **{**base_kw, **patch})
    with pytest.raises(M9.Wave33FundOverlayError):
        run(M9, **{**base_kw, "units": [unit("ok"), unit("ok")]})  # duplicate unit ids are rejected (RoMC engine)


# =============================================================================================== 10. orchestrator
def test_m10_nine_universal_upgrades_are_required_exactly():
    assert len(M10.WAVE33_UNIVERSAL_ADAPTER_UPGRADES) == 9 == len(set(M10.WAVE33_UNIVERSAL_ADAPTER_UPGRADES))
    out = run(M10, adapters=[{"strategy_id": "a", "ts_ms": TS, "upgrades": FULL_UPGRADES}], now_ms=NOW)
    row = out["adapters"][0]
    assert row["upgrades_verified"] is True and row["upgrades_present"] == row["upgrades_required"] == 9 and row["state"] == "ACTIVE"
    assert out["stack_state"] == "ACTIVE" and out["adapters_fully_upgraded"] == 1 and out["required_upgrades"] == list(M10.WAVE33_UNIVERSAL_ADAPTER_UPGRADES)
    for missing in M10.WAVE33_UNIVERSAL_ADAPTER_UPGRADES:
        att = {**FULL_UPGRADES, missing: False}
        out = run(M10, adapters=[{"strategy_id": "a", "ts_ms": TS, "upgrades": att}], now_ms=NOW)
        assert out["adapters"][0]["missing_upgrades"] == [missing] and out["adapters"][0]["state"] == "HELD_OUT"
        assert codes(out) == ["UNIVERSAL_ADAPTER_UPGRADES_INCOMPLETE"] and out["stack_state"] == "HELD_OUT" and out["status"] == "VETOED"
    for fake in (1, "True", "yes", None, 0):  # only a real bool counts; truthy non-bool never verifies an upgrade
        att = {**FULL_UPGRADES, "exact_decimal_math": fake}
        row = run(M10, adapters=[{"strategy_id": "a", "ts_ms": TS, "upgrades": att}], now_ms=NOW)["adapters"][0]
        assert row["missing_upgrades"] == ["exact_decimal_math"]
    row = run(M10, adapters=[{"strategy_id": "a", "ts_ms": TS, "upgrades": {}}], now_ms=NOW)["adapters"][0]
    assert row["upgrades_present"] == 0 and len(row["missing_upgrades"]) == 9
    with pytest.raises(M10.Wave33FundOverlayError):
        run(M10, adapters=[{"strategy_id": "a", "ts_ms": TS, "upgrades": {**FULL_UPGRADES, "ten_x_alpha": True}}], now_ms=NOW)


CLEAN_SRC = 'from __future__ import annotations\nimport math\nPAPER_SHADOW_ONLY = True\nEXECUTION_MODE = "PAPER_SHADOW_ONLY"\nLIVE_ORDER_CAPABLE = False\n'


@pytest.mark.parametrize(
    "source,expected",
    [
        (CLEAN_SRC, []),
        ('EXECUTION_MODE = "PAPER_SHADOW_ONLY"\n', []),
        ("PAPER_SHADOW_ONLY = True\n" + "import apex.live.mainnet\n", ["SOURCE_IMPORTS_APEX_LIVE"]),
        ("PAPER_SHADOW_ONLY = True\n" + "from apex.live import order_gate\n", ["SOURCE_IMPORTS_APEX_LIVE"]),
        ("PAPER_SHADOW_ONLY = True\n" + "from apex import live\n", ["SOURCE_IMPORTS_APEX_LIVE"]),
        ("PAPER_SHADOW_ONLY = True\n" + "def f():\n    from apex.live.dynamic import x\n", ["SOURCE_IMPORTS_APEX_LIVE"]),
        ("PAPER_SHADOW_ONLY = True\n" + "import importlib\nimportlib.import_module('apex.live.mainnet')\n", ["SOURCE_IMPORTS_APEX_LIVE"]),
        ("PAPER_SHADOW_ONLY = True\nLIVE_ORDER_CAPABLE = True\n", ["SOURCE_CLAIMS_LIVE_ORDER_CAPABLE"]),
        ("LIVE_ORDER_CAPABLE: bool = True\nPAPER_SHADOW_ONLY = True\n", ["SOURCE_CLAIMS_LIVE_ORDER_CAPABLE"]),
        ("x = 1\n", ["SOURCE_NOT_PAPER_SHADOW_ONLY"]),
        ("PAPER_SHADOW_ONLY = False\n", ["SOURCE_NOT_PAPER_SHADOW_ONLY"]),
        ("def broken(:\n", ["SOURCE_SYNTAX_ERROR"]),
        ("", ["SOURCE_EMPTY_OR_NOT_TEXT"]),
        (None, ["SOURCE_EMPTY_OR_NOT_TEXT"]),
        (b"PAPER_SHADOW_ONLY = True", ["SOURCE_EMPTY_OR_NOT_TEXT"]),
    ],
)
def test_m10_source_ast_verification_of_the_no_live_import_upgrade(source, expected):
    assert M10.wave33_verify_adapter_source(source) == expected


def test_m10_source_ast_overrides_a_false_attestation_and_real_fund_modules_verify_clean():
    ads = [{"strategy_id": "liar", "ts_ms": TS, "upgrades": FULL_UPGRADES}, {"strategy_id": "honest", "ts_ms": TS, "upgrades": FULL_UPGRADES}]
    out = run(M10, adapters=ads, now_ms=NOW, module_sources={"liar": "import apex.live.mainnet\n", "honest": CLEAN_SRC})
    rows = {r["strategy_id"]: r for r in out["adapters"]}
    assert rows["liar"]["state"] == "HELD_OUT" and rows["liar"]["missing_upgrades"] == ["paper_shadow_only_no_live_import"]
    assert rows["liar"]["source_violations"] == ["SOURCE_IMPORTS_APEX_LIVE", "SOURCE_NOT_PAPER_SHADOW_ONLY"] and rows["liar"]["source_ast_verified"] is False
    assert rows["honest"]["state"] == "ACTIVE" and rows["honest"]["source_ast_verified"] is True
    for name in ("apex_prime_superstack", "independent_multi_stack_netter", "multi_exec_orchestrator", "master_all_stacks_executor"):
        src = (ROOT / "apex" / "fund" / f"{name}.py").read_text(encoding="utf-8")
        got = M10.wave33_verify_adapter_source(src)
        assert "SOURCE_IMPORTS_APEX_LIVE" not in got and "SOURCE_CLAIMS_LIVE_ORDER_CAPABLE" not in got, (name, got)
    with pytest.raises(M10.Wave33FundOverlayError):
        run(M10, adapters=ads[:1], now_ms=NOW, module_sources="nope")


def test_m10_o4_global_self_defence_freeze_stale_alert_fails_closed_and_reductions_survive():
    partial = {**FULL_UPGRADES, "collateral_stacking_romc": False}
    ads = [{"strategy_id": "a_full", "ts_ms": TS, "upgrades": FULL_UPGRADES}, {"strategy_id": "c_exit", "ts_ms": TS, "upgrades": partial, "reduce_only": True},
           {"strategy_id": "d_halt", "ts_ms": TS, "upgrades": {}, "urgency_override": "HALT"}]
    frozen = run(M10, adapters=ads, now_ms=NOW, o4_alert={"now_ms": NOW - 1_000, "o4_global_freeze": True})
    states = {r["strategy_id"]: r["state"] for r in frozen["adapters"]}
    assert states == {"a_full": "O4_FROZEN", "c_exit": "ACTIVE_REDUCE_ONLY", "d_halt": "ACTIVE_REDUCE_ONLY"}
    assert frozen["stack_state"] == "O4_FROZEN" and frozen["o4"]["global_self_defence_freeze"] is True
    assert frozen["reduction_immunity"] == {"reductions_total": 2, "reductions_active": 2} and codes(frozen) == ["O4_SELF_DEFENCE_OPENING_BLOCKED"]
    stale = run(M10, adapters=ads[:1], now_ms=NOW, o4_alert={"now_ms": NOW - 31_000, "o4_global_freeze": False})
    assert stale["o4"]["status"] == "INVALID_FAIL_CLOSED" and stale["stack_state"] == "O4_FROZEN"
    nohold = run(M10, adapters=ads[:1], now_ms=NOW, o4_alert={"now_ms": NOW - 1, "self_defence": {"verdict": "APEX_SELF_DEFENCE_NO_HOLD"}})
    assert nohold["stack_state"] == "O4_FROZEN"
    tok = run(M10, adapters=[{"strategy_id": "PEPE", "ts_ms": TS, "upgrades": FULL_UPGRADES}, ads[0]], now_ms=NOW, o4_alert={"now_ms": NOW - 1, "o4_vetoed_tokens": ["pepe"]})
    assert {r["strategy_id"]: r["state"] for r in tok["adapters"]} == {"PEPE": "O4_FROZEN", "a_full": "ACTIVE"} and tok["stack_state"] == "PARTIAL"
    clear = run(M10, adapters=ads[:1], now_ms=NOW, o4_alert={"now_ms": NOW - 1, "self_defence": {"verdict": "CLEAR"}})
    assert clear["stack_state"] == "ACTIVE" and clear["o4"]["freeze_openings"] is False


def test_m10_drift_kamino_mt5_vetoes_and_unsafe_inputs():
    ok = {"strategy_id": "ok", "ts_ms": TS, "upgrades": FULL_UPGRADES}
    ads = [ok,
           {**ok, "strategy_id": "dr", "venues": ["drift_v2"], "reduce_only": True},
           {**ok, "strategy_id": "kam", "flash_provider": "kamino", "flash_fee_bps": "0"},
           {**ok, "strategy_id": "kam_exit", "flash_provider": "kamino", "flash_fee_bps": "0", "reduce_only": True},
           {**ok, "strategy_id": "kam_dec", "flash_provider": "kamino", "flash_fee_bps": "0", "kamino_reserve_decoded": True},
           {**ok, "strategy_id": "mt5l", "venues": ["mt5"], "account_mode": "LIVE"},
           {**ok, "strategy_id": "mt5d", "venues": ["mt5"], "account_mode": "DEMO"}]
    out = run(M10, adapters=ads, now_ms=NOW)
    states = {r["strategy_id"]: r["state"] for r in out["adapters"]}
    assert states == {"ok": "ACTIVE", "dr": "REFUSED", "kam": "HELD_OUT", "kam_exit": "ACTIVE_REDUCE_ONLY", "kam_dec": "ACTIVE", "mt5l": "REFUSED", "mt5d": "ACTIVE"}
    assert {(v["code"], v["subject"]) for v in out["vetoes"]} == {("DRIFT_HARD_BLOCKED", "dr"), ("KAMINO_ZERO_FLASH_FEE_UNVERIFIED", "kam"), ("MT5_LIVE_FORBIDDEN", "mt5l")}
    for patch in ({"strategy_id": "bad id"}, {"upgrades": None}, {"upgrades": "all"}, {"ts_ms": True}, {"reduce_only": 1},
                  {"venues": "hl"}, {"venues": ["bad venue"]}, {"flash_fee_bps": float("nan"), "flash_provider": "kamino"}):
        with pytest.raises(M10.Wave33FundOverlayError):
            run(M10, adapters=[{**ok, **patch}], now_ms=NOW)
    with pytest.raises(M10.Wave33FundOverlayError):
        run(M10, adapters=[ok, ok], now_ms=NOW)
    assert run(M10, adapters=[], now_ms=NOW)["stack_state"] == "EMPTY"


# =============================================================================================== cross-module
@pytest.mark.parametrize("name", [n for n in MODULE_NAMES if n in {"apex_grand_combined_main_stack", "independent_multi_stack_netter", "multi_exec_orchestrator",
                                                                  "master_all_stacks_executor", "multi_venue_router", "strategy_stack_orchestrator"}])
def test_drift_is_an_absolute_ban_even_for_reduce_only_in_every_order_path_module(name):
    mod = MODS[name]
    if name == "apex_grand_combined_main_stack":
        out = run(mod, pod_mode="STACKED_FEDERATED", desires=[desire("d", "-1", venue="drift", reduce_only=True)], now_ms=NOW)
    elif name == "independent_multi_stack_netter":
        out = run(mod, stack_desires=[desire("d", "-1", venue="drift", reduce_only=True)], now_ms=NOW)
    elif name == "multi_exec_orchestrator":
        out = run(mod, orders=[_order("d", venue="drift", qty="-1", reduce_only=True)], now_ms=NOW)
    elif name == "master_all_stacks_executor":
        out = run(mod, preset_id="CUSTOM_SELECT", pods=[{"pod_id": "d", "mode": "STANDALONE", "venue": "drift"}],
                  desires=[desire("d", "-1", reduce_only=True)], now_ms=NOW)
    elif name == "multi_venue_router":
        out = _route([{"venue": "drift", "symbol": "SOL", "notional_usd": "5", "reduce_only": True}])
    else:
        out = run(mod, adapters=[{"strategy_id": "d", "ts_ms": TS, "upgrades": FULL_UPGRADES, "venues": ["drift"], "reduce_only": True}], now_ms=NOW)
    assert "DRIFT_HARD_BLOCKED" in codes(out)
    assert out["status"] in {"VETOED", "PARTIAL"}


@pytest.mark.parametrize("name", ["apex_grand_combined_main_stack", "independent_multi_stack_netter", "multi_exec_orchestrator", "master_all_stacks_executor"])
def test_halt_flatten_stop_exit_reduce_only_are_never_blocked_by_a_global_o4_freeze(name):
    mod = MODS[name]
    frozen = {"now_ms": NOW - 10, "o4_global_freeze": True}
    for override in ("HALT", "FLATTEN", "STOP_EXIT"):
        if name == "apex_grand_combined_main_stack":
            out = run(mod, pod_mode="STANDALONE", desires=[desire("p", "-1", urgency_override=override)], now_ms=NOW, o4_alert=frozen)
            accepted = out["crossing"]["desires_accepted"]
        elif name == "independent_multi_stack_netter":
            out = run(mod, stack_desires=[desire("p", "-1", urgency_override=override)], now_ms=NOW, o4_alert=frozen)
            accepted = out["crossing"]["desires_accepted"]
        elif name == "multi_exec_orchestrator":
            out = run(mod, orders=[_order("p", qty="-1", urgency_override=override)], now_ms=NOW, o4_alert=frozen)
            accepted = len(out["routed_orders"])
            assert out["routed_orders"][0]["route"] == "IMMEDIATE_IOC" and out["routed_orders"][0]["priority_rank"] == 0
        else:
            out = run(mod, preset_id="CUSTOM_SELECT", pods=[{"pod_id": "p", "mode": "STANDALONE"}], desires=[desire("p", "-1", urgency_override=override)],
                      now_ms=NOW, o4_alert=frozen)
            accepted = len(out["standalone_external_orders"])
        assert accepted == 1 and out["vetoes"] == [] and out["status"] == "OK", (name, override)


def test_overlay_modules_do_not_change_legacy_public_behaviour_flags():
    for name in MODULE_NAMES:
        mod = MODS[name]
        assert mod.WAVE33_FUND_UPGRADED is True
    assert M1.EXECUTION_MODE == "PAPER_SHADOW_ONLY" and M1.LIVE_ORDER_CAPABLE is False
    assert M3.EXECUTION_MODE == "PAPER_SHADOW_ONLY" and M3.LIVE_ORDER_CAPABLE is False
    assert M4.PAPER_SHADOW_ONLY is True and M4.LIVE_ORDER_CAPABLE is False
    assert M7.EXECUTION_MODE == "PAPER_SHADOW_ONLY" and M8.LIVE_ORDER_CAPABLE is False
    assert M9.EXECUTION_MODE == "PAPER_SHADOW_ONLY" and M2.LIVE_ORDER_CAPABLE is False
    for name in ("multi_exec_orchestrator", "dynamic_rebalance_qp", "benchmark_certifier", "strategy_stack_orchestrator"):
        mod = MODS[name]
        for exported in ("WAVE33_FUND_UPGRADED", "apply_wave33_fund_overlay", "Wave33FundOverlayError", "verify_wave33_overlay_seal"):
            assert exported in mod.__all__
        assert len(mod.__all__) == len(set(mod.__all__))

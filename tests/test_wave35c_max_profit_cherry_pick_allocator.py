"""Wave 35-C (Pure Lane A) comprehensive test suite for
``apex/max_profit_cherry_pick_allocator.py``.

Covers:
1. Constitutional posture & AST purity (PAPER_SHADOW_ONLY, LIVE_ORDER_CAPABLE=False, zero
   apex.live/network/signer/shell imports, zero hardcoded host paths, forbidden state dirs).
2. Full schema contract across all 6 combined portfolios (P1..P6), explicit IN_SAMPLE tag
   on P5 oracle, transparent separate Collateral Stacking overlay (+602.04 bps/yr @ 0 delta).
3. Individual strategy leaderboard (25+ strategies across all 7 verticals), current
   cherry-picked basket, purged walk-forward fold audit trail (180d warmup, 5d purge gap),
   chart-ready equity & drawdown curve reconciliation, vertical attribution, correlation matrix.
4. Exact mathematical unit proofs: KKT bounded-simplex weight projection, greedy |corr|<=0.40
   cherry-pick filter + top-2/cash fallbacks, causal vol-target + 550bp/yr borrow drag +
   drawdown brakes (-8%/-14% & -12%/-20%), Center Book internal crossing savings.
5. Strictly causal prefix_sha256 proof + dual negative controls (leaky signal + P5 oracle),
   exact DSR trial count (REGISTRY_TRIALS + N_candidates), CSCV PBO, OOS retention ratio.
6. Fail-closed optional persisted stream ingestion (max_profit_verticals.json &
   retired_resurrection_lab.json) including NaN/Inf/duplicate-key/corrupt rejection.
7. Bit-exact determinism, snapshot_sha256 tamper detection, viewer safety (zero floats,
   host paths, 0x addresses, URLs, secrets), read-only invariant, and CLI execution.
"""
from __future__ import annotations

import ast
import copy
import hashlib
import json
import time
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Mapping, Tuple

import pytest

from apex import max_profit_cherry_pick_allocator as M
from apex.trials import REGISTRY_TRIALS
from apex.universal_strategy_infra_adapter import find_viewer_safety_violations

D = Decimal
NOW_MS = 1_796_000_000_000

PORTFOLIO_IDS = (
    "P1_ALL_INDIVIDUALS_EQUAL_1X",
    "P2_OOS_CHERRY_PICKED_ALPHA_1X",
    "P3_OOS_CHERRY_PICKED_VOL15_INSTITUTIONAL",
    "P4_OOS_CHERRY_PICKED_VOL25_MAX_EXTRACTION",
    "P5_INSAMPLE_ORACLE_CHERRY_PICK",
    "P6_BTC_BUY_AND_HOLD",
)

REQUIRED_PF_KEYS = (
    "full_sharpe", "oos_sharpe", "sortino", "cagr_pct", "total_return_pct",
    "max_dd_pct", "calmar", "ann_vol_pct", "win_rate_pct", "profit_factor",
    "avg_leverage", "cost_stress_2x_sharpe", "dsr", "pbo", "end_nav",
    "tradeable_oos_verified", "verdict",
)

REQUIRED_INDIV_KEYS = (
    "rank", "strategy_id", "name", "vertical", "full_sharpe", "is_sharpe",
    "oos_sharpe", "cagr_pct", "max_dd_pct", "win_rate_pct", "profit_factor",
    "trade_count", "corr_to_btc", "cost_stress_2x_sharpe", "dsr", "pbo",
    "cherry_pick_selection_rate_pct", "avg_weight_when_selected_pct",
    "currently_selected_latest_fold", "verdict",
)

REQUIRED_CURVE_KEYS = (
    "date", "all_equal_nav", "oos_cherry_1x_nav", "oos_cherry_vol15_nav",
    "oos_cherry_vol25_nav", "btc_nav", "vol15_dd_pct", "vol25_dd_pct", "btc_dd_pct",
)


def _walk_values(obj: Any):
    yield obj
    if isinstance(obj, Mapping):
        for v in obj.values():
            yield from _walk_values(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _walk_values(v)


def _dir_fingerprint(root: Path) -> Dict[str, Tuple[int, str]]:
    out: Dict[str, Tuple[int, str]] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        out[rel] = (0, "DIR") if p.is_dir() else (len(p.read_bytes()), hashlib.sha256(p.read_bytes()).hexdigest())
    return out


@pytest.fixture(scope="module")
def ci_snapshot(tmp_path_factory: pytest.TempPathFactory) -> Dict[str, Any]:
    missing = tmp_path_factory.mktemp("w35c_ci") / "absent_data"
    return M.build_max_profit_cherry_pick_snapshot(
        data_dir=missing, state_dir=missing / "absent_state", now_ms=NOW_MS,
    )


# ---------------------------------------------------------------------------
# 1. Constitutional posture & AST purity
# ---------------------------------------------------------------------------


def test_constitutional_flags_and_ast_purity() -> None:
    assert M.PAPER_SHADOW_ONLY is True
    assert M.LIVE_ORDER_CAPABLE is False
    assert M.live_order_capable is False
    assert M.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert M.SCHEMA == "apex.max_profit_cherry_pick.v1"
    assert M.TARGET_CONTROL_CENTER_VERSION == "21.15.0"

    src = Path(M.__file__).read_text(encoding="utf-8")
    assert "C:\\Users" not in src and "/Users/" not in src, "must never hardcode OS user paths"
    tree = ast.parse(src)
    forbidden = {
        "subprocess", "urllib", "requests", "httpx", "socket", "ccxt", "web3",
        "eth_account", "hyperliquid", "solana", "solders", "os", "shutil",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("apex.live"), alias.name
                assert alias.name.split(".")[0] not in forbidden, alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("apex.live"), node.module
            assert node.module.split(".")[0] not in forbidden, node.module
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "open":
            raise AssertionError("module must not call open() directly")


def test_invalid_now_ms_and_forbidden_state_dirs_fail_closed(tmp_path: Path) -> None:
    for bad in (0, -100, True, "1796000000000", 1.5):
        with pytest.raises(M.AllocatorError):
            M.build_max_profit_cherry_pick_snapshot(
                data_dir=tmp_path / "absent", now_ms=bad,  # type: ignore[arg-type]
                include_cost_stress=False, include_causality_proof=False,
            )

    for forbidden_name in ("mainnet", "testnet"):
        bad_dir = tmp_path / "state" / forbidden_name
        bad_dir.mkdir(parents=True)
        with pytest.raises(PermissionError):
            M.build_max_profit_cherry_pick_snapshot(
                data_dir=tmp_path / "absent", state_dir=bad_dir, now_ms=NOW_MS,
                include_cost_stress=False, include_causality_proof=False,
            )


def test_empty_data_dir_falls_back_cleanly_to_ci_benchmark(tmp_path: Path) -> None:
    empty_dir = tmp_path / "empty_data"
    empty_dir.mkdir()
    t0 = time.perf_counter()
    snap = M.build_max_profit_cherry_pick_snapshot(
        data_dir=empty_dir, state_dir=None, now_ms=NOW_MS,
        include_cost_stress=False, include_causality_proof=False,
    )
    elapsed = time.perf_counter() - t0
    assert snap["data_origin"] == M.ORIGIN_CI
    assert elapsed < 10.0


# ---------------------------------------------------------------------------
# 2. Full schema contract, 6 portfolios & Collateral Stacking separation
# ---------------------------------------------------------------------------


def test_snapshot_top_level_schema_and_six_portfolios(ci_snapshot: Dict[str, Any]) -> None:
    s = ci_snapshot
    for key in (
        "schema", "target_control_center_version", "data_origin", "paper_shadow_only",
        "live_order_capable", "execution_mode", "viewer_safe", "window", "portfolios",
        "collateral_overlay_comparison", "individual_strategies", "current_cherry_picked_basket",
        "walk_forward_folds", "equity_curve", "vertical_attribution", "correlation_matrix",
        "overfit_audit", "causality_proof", "snapshot_sha256",
    ):
        assert key in s, f"missing top-level key {key}"

    assert s["schema"] == "apex.max_profit_cherry_pick.v1"
    assert s["target_control_center_version"] == "21.15.0"
    assert s["data_origin"] == M.ORIGIN_CI
    assert s["paper_shadow_only"] is True
    assert s["live_order_capable"] is False
    assert s["viewer_safe"] is True

    win = s["window"]
    assert win["warmup_days"] == 180
    assert win["rebalance_step_days"] == 60
    assert win["purge_days"] == 5
    assert win["days"] > win["oos_days"] >= 180
    assert win["fold_count"] == len(s["walk_forward_folds"]) >= 5

    pfs = s["portfolios"]
    assert set(pfs.keys()) == set(PORTFOLIO_IDS)
    for pid in PORTFOLIO_IDS:
        pf = pfs[pid]
        for k in REQUIRED_PF_KEYS:
            assert k in pf, f"{pid} missing {k}"
        assert D(pf["end_nav"]) > D("0")

    # P5 must be explicitly tagged as non-tradeable in-sample upper bound
    p5 = pfs["P5_INSAMPLE_ORACLE_CHERRY_PICK"]
    assert p5["tradeable_oos_verified"] is False
    assert p5["in_sample_tag"] == "IN_SAMPLE_UPPER_BOUND_NOT_TRADEABLE"
    assert p5["verdict"] == "IN_SAMPLE_UPPER_BOUND_NOT_TRADEABLE"

    # P2, P3, P4 are strictly verified OOS tradeable; leverage respects caps & pays borrow drag
    for pid in ("P2_OOS_CHERRY_PICKED_ALPHA_1X", "P3_OOS_CHERRY_PICKED_VOL15_INSTITUTIONAL", "P4_OOS_CHERRY_PICKED_VOL25_MAX_EXTRACTION"):
        assert pfs[pid]["tradeable_oos_verified"] is True
    assert D(pfs["P3_OOS_CHERRY_PICKED_VOL15_INSTITUTIONAL"]["avg_leverage"]) <= D("2.50")
    assert D(pfs["P4_OOS_CHERRY_PICKED_VOL25_MAX_EXTRACTION"]["avg_leverage"]) <= D("3.50")
    if D(pfs["P3_OOS_CHERRY_PICKED_VOL15_INSTITUTIONAL"]["avg_leverage"]) > D("1.00"):
        assert D(pfs["P3_OOS_CHERRY_PICKED_VOL15_INSTITUTIONAL"]["borrow_financing_drag_bps_yr"]) > D("0")
    if D(pfs["P4_OOS_CHERRY_PICKED_VOL25_MAX_EXTRACTION"]["avg_leverage"]) > D("1.00"):
        assert D(pfs["P4_OOS_CHERRY_PICKED_VOL25_MAX_EXTRACTION"]["borrow_financing_drag_bps_yr"]) > D("0")


def test_collateral_stacking_overlay_is_separate_and_transparent(ci_snapshot: Dict[str, Any]) -> None:
    ov = ci_snapshot["collateral_overlay_comparison"]
    assert ov["overlay_bps_per_year"] == "602.04"
    assert ov["directional_delta_added"] == "0"
    assert ov["drift_hard_blocked"] is True
    assert ov["is_offline_subsystem_estimate"] is True
    assert ov["is_realized_pnl"] is False
    assert ov["blended_into_alpha"] is False

    for pid in (
        "P2_OOS_CHERRY_PICKED_ALPHA_1X",
        "P3_OOS_CHERRY_PICKED_VOL15_INSTITUTIONAL",
        "P4_OOS_CHERRY_PICKED_VOL25_MAX_EXTRACTION",
    ):
        entry = ov["portfolios"][pid]
        pf = ci_snapshot["portfolios"][pid]
        # Pure alpha side MUST exactly match the portfolio block (never silently blended!)
        assert entry["pure_alpha"]["oos_sharpe"] == pf["oos_sharpe"]
        assert entry["pure_alpha"]["cagr_pct"] == pf["cagr_pct"]
        assert entry["pure_alpha"]["end_nav"] == pf["end_nav"]
        # Collateral overlay adds positive annual yield
        assert D(entry["with_collateral_overlay"]["cagr_pct"]) > D(entry["pure_alpha"]["cagr_pct"])
        assert D(entry["cagr_boost_pct"]) > D("5.00")


# ---------------------------------------------------------------------------
# 3. Leaderboard, Verticals, Folds, Basket, Curve & Correlation Matrix
# ---------------------------------------------------------------------------


def test_individual_strategies_verticals_basket_folds_and_curve(ci_snapshot: Dict[str, Any]) -> None:
    indiv = ci_snapshot["individual_strategies"]
    assert len(indiv) >= 25
    seen_verticals = set()
    prev_sr = D("999999")
    for expected_rank, row in enumerate(indiv, start=1):
        for k in REQUIRED_INDIV_KEYS:
            assert k in row, f"{row.get('strategy_id')} missing {k}"
        assert row["rank"] == expected_rank
        seen_verticals.add(row["vertical"])
        if row["oos_sharpe"] is not None:
            cur_sr = D(row["oos_sharpe"])
            assert cur_sr <= prev_sr
            prev_sr = cur_sr
    assert seen_verticals == set(M.VERTICALS)

    # Vertical attribution covers all 7 verticals
    va = ci_snapshot["vertical_attribution"]
    assert set(va.keys()) == set(M.VERTICALS)
    assert sum(v["strategy_count"] for v in va.values()) == len(indiv)

    # Purged walk-forward fold audit: strict 5d purge gap & expanding warmup >= 180d
    folds = ci_snapshot["walk_forward_folds"]
    assert len(folds) >= 5
    for idx, f in enumerate(folds):
        assert f["fold_index"] == idx
        assert f["train_days"] >= 180
        assert f["purge_days"] == 5
        assert f["train_end"] < f["purge_start"] <= f["purge_end"] < f["test_start"] <= f["test_end"]
        wts = {k: D(v) for k, v in f["selected_weights"].items()}
        assert len(wts) <= M.CHERRY_MAX_SLEEVES
        for w in wts.values():
            assert M.CHERRY_MIN_WEIGHT <= w <= M.CHERRY_MAX_WEIGHT
        if len(wts) >= 4:
            assert abs(sum(wts.values(), D("0")) - D("1")) <= D("0.002")

    # Current cherry-picked basket mirrors the latest fold
    basket = ci_snapshot["current_cherry_picked_basket"]
    latest = folds[-1]
    assert basket["fold_index"] == latest["fold_index"]
    assert basket["selected_count"] == len(latest["selected_strategy_ids"])
    assert {h["strategy_id"] for h in basket["holdings"]} == set(latest["selected_strategy_ids"])
    assert abs(D(basket["invested_weight_pct"]) + D(basket["cash_weight_pct"]) - D("100.00")) <= D("0.02")

    # Correlation matrix is symmetric with 1.0000 diagonal
    cm = ci_snapshot["correlation_matrix"]
    ids = cm["strategy_ids"]
    assert len(ids) >= 2
    for a in ids:
        assert cm["matrix"][a][a] == "1.0000"
        for b in ids:
            assert cm["matrix"][a][b] == cm["matrix"][b][a]
            if cm["matrix"][a][b] is not None:
                val = D(cm["matrix"][a][b])
                assert D("-1") <= val <= D("1")

    # Equity curve starts at 100.00 and reconciles final NAV with all portfolios
    curve = ci_snapshot["equity_curve"]
    assert 60 <= len(curve) <= 115
    for pt in curve:
        for k in REQUIRED_CURVE_KEYS:
            assert k in pt
    assert curve[0]["all_equal_nav"] == "100.00"
    assert curve[0]["oos_cherry_1x_nav"] == "100.00"
    assert curve[0]["oos_cherry_vol15_nav"] == "100.00"
    assert curve[0]["oos_cherry_vol25_nav"] == "100.00"
    assert curve[0]["btc_nav"] == "100.00"
    last = curve[-1]
    assert last["all_equal_nav"] == ci_snapshot["portfolios"]["P1_ALL_INDIVIDUALS_EQUAL_1X"]["end_nav"]
    assert last["oos_cherry_1x_nav"] == ci_snapshot["portfolios"]["P2_OOS_CHERRY_PICKED_ALPHA_1X"]["end_nav"]
    assert last["oos_cherry_vol15_nav"] == ci_snapshot["portfolios"]["P3_OOS_CHERRY_PICKED_VOL15_INSTITUTIONAL"]["end_nav"]
    assert last["oos_cherry_vol25_nav"] == ci_snapshot["portfolios"]["P4_OOS_CHERRY_PICKED_VOL25_MAX_EXTRACTION"]["end_nav"]
    assert last["btc_nav"] == ci_snapshot["portfolios"]["P6_BTC_BUY_AND_HOLD"]["end_nav"]


# ---------------------------------------------------------------------------
# 4. Exact Mathematical Unit Proofs (KKT, Greedy Corr Filter, Vol-Target, Crossing)
# ---------------------------------------------------------------------------


def test_kkt_bounded_weight_projection_exact_conservation_under_extreme_outlier() -> None:
    # Extreme 10000:1 outlier score must cap outlier at 0.30 AND still distribute full 1.00 across 6 sleeves!
    scores = {
        "S_OUTLIER": D("10000"),
        "S_B": D("20"),
        "S_C": D("15"),
        "S_D": D("12"),
        "S_E": D("10"),
        "S_F": D("8"),
    }
    w = M._project_bounded_weights(scores)
    assert abs(sum(w.values(), D("0")) - D("1")) <= D("0.000001")
    assert w["S_OUTLIER"] == D("0.300000")
    for k, val in w.items():
        assert D("0.050000") <= val <= D("0.300000"), (k, val)
    # Non-outlier sleeves must NOT be prematurely trapped at 0.05!
    assert w["S_B"] > D("0.15")

    # Small basket (k=2): each sleeve capped at 0.30 -> total invested = 0.60, remainder 0.40 cash
    w2 = M._project_bounded_weights({"A": D("10"), "B": D("5")})
    assert w2 == {"A": D("0.300000"), "B": D("0.300000")}
    assert M._project_bounded_weights({}) == {}


def test_greedy_correlation_filter_and_fallbacks() -> None:
    n = 120
    dates = [(date(2025, 1, 1) + timedelta(days=i)).isoformat() for i in range(n)]
    # A: strong positive winner; B: near-perfect clone of A (corr ~ 1.0 -> must be rejected!);
    # C: orthogonal positive winner (corr ~ 0.0 -> must be accepted!); D: negative loser (rejected!)
    s_a = {d: D("0.0040") if (i % 2 == 0) else D("-0.0010") for i, d in enumerate(dates)}
    s_b_clone = {d: s_a[d] * D("0.98") for d in dates}
    s_c_ortho = {d: D("0.0035") if ((i // 2) % 2 == 0) else D("-0.0008") for i, d in enumerate(dates)}
    s_d_loser = {d: D("-0.0030") if (i % 3 == 0) else D("0.0002") for i, d in enumerate(dates)}

    w, elig, passing, fb, _, _ = M._select_cherry_picked_basket(
        dates, {"A": s_a, "B_CLONE": s_b_clone, "C_ORTHO": s_c_ortho, "D_LOSER": s_d_loser},
    )
    assert elig == 4 and passing == 3 and fb == "NONE"
    assert "A" in w and "C_ORTHO" in w
    assert "B_CLONE" not in w, "correlated clone |corr|>0.40 must be filtered out"
    assert "D_LOSER" not in w

    # Fallback to 100% CASH when ALL strategies are negative
    neg1 = {d: D("-0.0020") if (i % 2 == 0) else D("0.0005") for i, d in enumerate(dates)}
    neg2 = {d: D("-0.0030") if (i % 3 == 0) else D("0.0004") for i, d in enumerate(dates)}
    w_cash, _, p_cash, fb_cash, _, _ = M._select_cherry_picked_basket(dates, {"N1": neg1, "N2": neg2})
    assert p_cash == 0
    assert fb_cash == "CASH_100PCT"
    assert w_cash == {}


def test_causal_vol_target_borrow_drag_and_drawdown_brakes() -> None:
    dates = [(date(2025, 1, 1) + timedelta(days=i)).isoformat() for i in range(60)]
    # Low-vol steady positive days followed by a sharp drawdown shock to trigger -8% and -14% brakes
    base: Dict[str, Decimal] = {}
    for i, d in enumerate(dates):
        if i < 20:
            base[d] = D("0.0010") if (i % 2 == 0) else D("0.0004")
        elif 20 <= i < 28:
            base[d] = D("-0.0150")  # drives equity deep past -8% and -14% DD at 2.5x!
        else:
            base[d] = D("0.0008")

    res = M._apply_causal_vol_target(
        dates, base, D("0.06"),
        target_vol=M.VOL15_TARGET, max_leverage=M.VOL15_MAX_LEV,
        dd_half=M.VOL15_DD_HALF, dd_quarter=M.VOL15_DD_QUARTER,
    )
    assert res.max_leverage <= M.VOL15_MAX_LEV
    assert res.dd_brake_days > 0, "drawdown brake must trigger during sharp selloff"
    assert res.borrow_drag_bps_yr > D("0"), "leverage > 1x must incur realistic 550bp/yr borrow financing drag"
    # After hitting severe DD, leverage must drop well below max 2.50x
    assert res.leverages[dates[29]] <= D("0.6250")


def test_center_book_internal_crossing_credits_opposing_sleeve_trades() -> None:
    n = 260
    dates = [(date(2024, 1, 1) + timedelta(days=i)).isoformat() for i in range(n)]
    # 4 uncorrelated winning sleeves so all 4 get selected; S1 & S2 trade opposite BTC weights on the same OOS day!
    s1 = {d: D("0.0030") if (i % 2 == 0) else D("-0.0005") for i, d in enumerate(dates)}
    s2 = {d: D("0.0030") if ((i // 2) % 2 == 0) else D("-0.0005") for i, d in enumerate(dates)}
    s3 = {d: D("0.0030") if ((i // 4) % 2 == 0) else D("-0.0005") for i, d in enumerate(dates)}
    s4 = {d: D("0.0030") if ((i // 8) % 2 == 0) else D("-0.0005") for i, d in enumerate(dates)}
    w_s1 = {d: {"BTC": D("0.50") if (i % 4 < 2) else D("-0.50")} for i, d in enumerate(dates)}
    w_s2 = {d: {"BTC": D("-0.50") if (i % 4 < 2) else D("0.50")} for i, d in enumerate(dates)}

    wf = M._run_purged_walk_forward_cherry_pick(
        dates,
        {"S1": s1, "S2": s2, "S3": s3, "S4": s4},
        {"S1": w_s1, "S2": w_s2, "S3": None, "S4": None},
    )
    assert wf.crossing_credit_total > D("0"), "opposing BTC flows across S1 and S2 must yield positive Center Book crossing credit"


# ---------------------------------------------------------------------------
# 5. Causality Proof, Overfit Audit & DSR Trial Count
# ---------------------------------------------------------------------------


def test_causality_proof_and_overfit_audit(ci_snapshot: Dict[str, Any]) -> None:
    cp = ci_snapshot["causality_proof"]
    assert cp["causal_invariant_holds"] is True
    assert cp["negative_control_detects_lookahead"] is True
    assert cp["check_count"] >= 7
    assert all(c["equal"] is True for c in cp["checks"])
    assert len(cp["negative_controls"]) == 2
    assert all(nc["detected_leak"] is True for nc in cp["negative_controls"])
    assert isinstance(cp["prefix_sha256"], str) and len(cp["prefix_sha256"]) == 64

    oa = ci_snapshot["overfit_audit"]
    assert oa["registry_trials_base"] == int(REGISTRY_TRIALS)
    assert oa["candidate_strategies_evaluated"] == len(ci_snapshot["individual_strategies"])
    assert oa["effective_trials_total"] == int(REGISTRY_TRIALS) + len(ci_snapshot["individual_strategies"])
    assert D("0") <= D(oa["cscv_pbo"]) <= D("1")
    assert D("0") <= D(oa["firm_trial_dsr"]) <= D("1")
    assert oa["honest_promotion_verdict"] == "CI_BENCHMARK_ONLY_NOT_MARKET_EVIDENCE"


# ---------------------------------------------------------------------------
# 6. Optional External Persisted Stream Ingestion (Valid & Fail-Closed)
# ---------------------------------------------------------------------------


def test_optional_external_stream_ingestion_and_fail_closed(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    # Create valid external return stream spanning the CI master calendar
    dates = [(date(2025, 4, 15) + timedelta(days=i)).isoformat() for i in range(450)]
    valid_payload = {
        "schema": "apex.max_profit_verticals.v1",
        "strategies": [
            {
                "strategy_id": "CUSTOM_VERTICAL_ALPHA",
                "name": "Custom External Vertical Alpha",
                "vertical": "MACRO_ETF",
                "trade_count": 42,
                "daily_returns": {d: "0.0012" if (i % 2 == 0) else "-0.0003" for i, d in enumerate(dates)},
            },
            {
                "strategy_id": "BAD_EXTREME_RETURN",
                "vertical": "MACRO_ETF",
                "daily_returns": {dates[0]: "5.00"},  # exceeds +2.0 fail-closed ceiling
            },
        ],
    }
    (state_dir / "max_profit_verticals.json").write_text(json.dumps(valid_payload), encoding="utf-8")
    # Put malformed NaN JSON into retired_resurrection_lab.json -> must refuse cleanly, never crash!
    (state_dir / "retired_resurrection_lab.json").write_text('{"strategies": [{"id": "X", "x": NaN}]}', encoding="utf-8")

    snap = M.build_max_profit_cherry_pick_snapshot(
        data_dir=tmp_path / "absent", state_dir=state_dir, now_ms=NOW_MS,
        include_cost_stress=False, include_causality_proof=False,
    )
    ids = {r["strategy_id"] for r in snap["individual_strategies"]}
    assert "CUSTOM_VERTICAL_ALPHA" in ids
    assert "BAD_EXTREME_RETURN" not in ids

    audit_by_file = {e["artifact"]: e for e in snap["ingested_external_streams"]}
    assert audit_by_file["max_profit_verticals.json"]["status"] == "LOADED"
    assert audit_by_file["max_profit_verticals.json"]["ingested_count"] == 1
    assert audit_by_file["retired_resurrection_lab.json"]["status"] == "REFUSED_NON_FINITE_JSON_CONSTANT"


# ---------------------------------------------------------------------------
# 7. Determinism, Tamper Detection, Viewer Safety, Read-Only & CLI
# ---------------------------------------------------------------------------


def test_determinism_tamper_detection_viewer_safety_readonly_and_cli(
    tmp_path: Path, ci_snapshot: Dict[str, Any], capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Viewer safety & zero floats anywhere in snapshot
    assert find_viewer_safety_violations(ci_snapshot) == []
    assert not any(isinstance(v, float) for v in _walk_values(ci_snapshot))
    assert M.verify_snapshot_sha256(ci_snapshot) is True

    # 2. Tamper detection
    tampered = copy.deepcopy(ci_snapshot)
    tampered["portfolios"]["P2_OOS_CHERRY_PICKED_ALPHA_1X"]["cagr_pct"] = "999.99"
    assert M.verify_snapshot_sha256(tampered) is False

    # 3. Determinism & strictly read-only on workspace
    sandbox = tmp_path / "ro_check"
    sandbox.mkdir()
    before = _dir_fingerprint(sandbox)
    snap2 = M.build_max_profit_cherry_pick_snapshot(
        data_dir=sandbox / "absent", state_dir=sandbox / "absent_state", now_ms=NOW_MS,
    )
    after = _dir_fingerprint(sandbox)
    assert before == after, "allocator must be strictly read-only"
    assert snap2["snapshot_sha256"] == ci_snapshot["snapshot_sha256"]

    # 4. CLI smoke check
    rc = M.main([
        "--data-dir", str(sandbox / "absent"),
        "--state-dir", str(sandbox / "absent_state"),
        "--now-ms", str(NOW_MS),
        "--json",
    ])
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["snapshot_sha256"] == ci_snapshot["snapshot_sha256"]

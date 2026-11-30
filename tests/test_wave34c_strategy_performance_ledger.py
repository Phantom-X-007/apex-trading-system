"""Wave 34-C (Pure Lane A) verification suite for ``apex/strategy_performance_ledger.py``.

Covers:
1. Constitutional posture: paper-shadow flags, AST purity (no ``apex.live``, no network/signer modules,
   no ``float`` anywhere in the module), ``mainnet``/``testnet`` state refusal.
2. CI fallback honesty: with no local ``data/`` every computed number is tagged
   ``CI_DETERMINISTIC_BENCHMARK`` and never ``REAL_PARQUET_WALKFORWARD``; a local data directory that
   cannot be turned into a panel fails closed instead of silently using the fixture.
3. Coverage: every one of the catalogued registry modules has exactly one row; helpers carry
   ``INFRA_OR_SUPPORT_MODULE`` and no invented metric; unevaluated modules carry no number.
4. The four-portfolio combined meta-strategy (legacy / standalone / stacked / BTC buy-and-hold), the
   chart-ready equity and drawdown series, the per-sleeve attribution and its exact reconciliation.
5. Stacking mathematics on hand-built sleeves: inverse-volatility weights, BOCPD attenuation and
   floor, Center Book crossing credit, rescale cost, causal prefix invariance.
6. Collateral overlay kept out of alpha and refused at non-zero delta.
7. Fail-closed artifact readers (NaN, duplicate keys, oversize, wrong schema), tolerant retired-lab
   loader, honest master-fund verdict, paper-fleet join, read-only invariant.
8. Causality proof (prefix hash + leaky negative control), snapshot sealing, tamper detection,
   determinism, viewer safety (no floats, URLs, host paths, wallets, secrets).
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Mapping, Tuple

import pytest

from apex import master_fund_compound_study as mfs
from apex import strategy_performance_ledger as L
from apex.universal_strategy_infra_adapter import build_universal_strategy_registry, find_viewer_safety_violations

D = Decimal
NOW_MS = 1_796_000_000_000
ROW_KEYS = (
    "strategy_id", "human_name", "desk", "desk_name", "category", "lifecycle_status", "data_provenance",
    "baseline_sharpe", "upgraded_sharpe", "sharpe_delta", "oos_sharpe", "ann_return_pct", "max_dd_pct",
    "win_rate_pct", "profit_factor", "trade_count", "dsr", "pbo", "live_paper_pnl_usd",
    "live_paper_return_pct", "performance_verdict", "plain_english_perf_note",
)
METRIC_KEYS = (
    "baseline_sharpe", "upgraded_sharpe", "sharpe_delta", "oos_sharpe", "ann_return_pct", "max_dd_pct",
    "win_rate_pct", "profit_factor", "trade_count", "dsr", "pbo",
)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


NOW_DT = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=NOW_MS)


def _fingerprint(root: Path) -> Dict[str, Tuple[int, str]]:
    out: Dict[str, Tuple[int, str]] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        out[rel] = (0, "DIR") if p.is_dir() else (len(p.read_bytes()), hashlib.sha256(p.read_bytes()).hexdigest())
    return out


def _walk(obj: Any):
    yield obj
    if isinstance(obj, Mapping):
        for v in obj.values():
            yield from _walk(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _walk(v)


@pytest.fixture(scope="module")
def registry() -> List[Dict[str, Any]]:
    return build_universal_strategy_registry(L._default_repo_root())


@pytest.fixture(scope="module")
def ci_snapshot(tmp_path_factory: pytest.TempPathFactory) -> Dict[str, Any]:
    missing = tmp_path_factory.mktemp("w34c_ci") / "no_data_here"
    return L.build_strategy_performance_ledger_snapshot(
        data_dir=missing, state_dir=missing / "no_state", now_ms=NOW_MS)


@pytest.fixture(scope="module")
def fixture_panel() -> mfs.CryptoCompoundPanel:
    return L._build_ci_fixture_panel()


# ---------------------------------------------------------------------------
# 1. Constitutional posture
# ---------------------------------------------------------------------------
def test_constitutional_flags_ast_purity_and_no_float() -> None:
    assert L.PAPER_SHADOW_ONLY is True
    assert L.LIVE_ORDER_CAPABLE is False
    assert L.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert L.SCHEMA == "apex.strategy_performance_ledger.v1"
    assert L.TARGET_CONTROL_CENTER_VERSION == "21.15.0"
    tree = ast.parse(Path(L.__file__).read_text(encoding="utf-8"))
    forbidden = {"subprocess", "urllib", "requests", "httpx", "socket", "ccxt", "web3", "eth_account",
                 "hyperliquid", "solana", "solders", "os", "shutil"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("apex.live"), alias.name
                assert alias.name.split(".")[0] not in forbidden, alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("apex.live"), node.module
            assert node.module.split(".")[0] not in forbidden, node.module
        elif isinstance(node, ast.Name):
            assert node.id != "float", "exact Decimal only: no float in the ledger module"
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "open":
            raise AssertionError("the ledger module must not open files itself (reads go through pathlib read_bytes)")


def test_mainnet_and_testnet_state_dirs_are_refused(tmp_path: Path) -> None:
    for name in ("mainnet", "testnet"):
        bad = tmp_path / "state" / name
        bad.mkdir(parents=True)
        with pytest.raises(PermissionError):
            L.build_strategy_performance_ledger_snapshot(
                data_dir=tmp_path / "nope", state_dir=bad, now_ms=NOW_MS,
                include_cost_stress=False, include_causality_proof=False)
    log = L.ArtifactLog()
    assert L._read_artifact(tmp_path / "state" / "mainnet", "master_fund_ab", log) is None
    assert log.entries[-1]["status"] in ("REFUSED_FORBIDDEN_PATH", "ABSENT")


def test_invalid_now_ms_is_rejected() -> None:
    for bad in (0, -5, True, "17", 1.5):
        with pytest.raises(L.LedgerError):
            L.build_strategy_performance_ledger_snapshot(now_ms=bad)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. CI fallback honesty and fail-closed data origin
# ---------------------------------------------------------------------------
def test_ci_fixture_is_flagged_everywhere(ci_snapshot: Dict[str, Any]) -> None:
    s = ci_snapshot
    assert s["data_origin"] == L.ORIGIN_CI
    assert s["data_origin_notes"] == ["LOCAL_DATA_DIR_ABSENT_USING_CI_FIXTURE"]
    meta = s["meta_strategy_combined"]
    assert meta["status"] == "OK" and meta["data_provenance"] == L.PROV_CI
    assert "CI_DETERMINISTIC_FIXTURE_NOT_MARKET_EVIDENCE" in meta["honesty_flags"]
    computed = [r for r in s["strategy_rows"] if "computed" in r["evidence_detail"]]
    assert computed, "the fixture must exercise the walk-forward path"
    for r in computed:
        assert r["data_provenance"] == L.PROV_CI and r["data_origin"] == L.ORIGIN_CI
    assert all(r["data_provenance"] != L.PROV_REAL for r in s["strategy_rows"])
    assert "CI fixture" in next(r for r in computed if r["evaluation_fidelity"] == L.FID_PROXY)["plain_english_perf_note"]


def test_existing_but_unusable_data_dir_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = tmp_path / "data"
    data.mkdir()

    def boom(_root: Any) -> None:
        raise RuntimeError("no parquet here")

    monkeypatch.setattr(mfs, "load_local_crypto_compound_panel", boom)
    snap = L.build_strategy_performance_ledger_snapshot(
        data_dir=data, state_dir=tmp_path / "nostate", now_ms=NOW_MS)
    assert snap["data_origin"] == L.ORIGIN_INSUFFICIENT
    assert snap["meta_strategy_combined"]["status"] == "UNAVAILABLE_FAIL_CLOSED"
    assert snap["causality_proof"]["causal_invariant_holds"] is None
    assert all("computed" not in r["evidence_detail"] for r in snap["strategy_rows"])
    assert all(r["data_provenance"] not in (L.PROV_REAL, L.PROV_CI) for r in snap["strategy_rows"])
    assert L.verify_ledger_snapshot(snap)


def test_local_origin_uses_real_tag_when_panel_loads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fixture_panel: mfs.CryptoCompoundPanel) -> None:
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(mfs, "load_local_crypto_compound_panel", lambda _root: fixture_panel)

    def no_xyz(_root: Any) -> None:
        raise FileNotFoundError("no xyz")

    monkeypatch.setattr(mfs, "load_local_xyz_weekend_panel", no_xyz)
    snap = L.build_strategy_performance_ledger_snapshot(
        data_dir=data, state_dir=tmp_path / "nostate", now_ms=NOW_MS,
        include_cost_stress=False, include_causality_proof=False)
    assert snap["data_origin"] == L.ORIGIN_LOCAL
    assert snap["data_origin_notes"] == ["XYZ_WEEKEND_PANEL_UNAVAILABLE:FileNotFoundError"]
    assert snap["meta_strategy_combined"]["data_provenance"] == L.PROV_REAL
    assert "WEEKEND_FADE" not in snap["meta_strategy_combined"]["sleeves_included"]
    assert "SLEEVES_UNAVAILABLE_WEEKEND_FADE" in snap["meta_strategy_combined"]["honesty_flags"]
    tags = {r["data_provenance"] for r in snap["strategy_rows"] if "computed" in r["evidence_detail"]}
    assert tags == {L.PROV_REAL}


# ---------------------------------------------------------------------------
# 3. Coverage and honesty of rows
# ---------------------------------------------------------------------------
def test_every_registry_module_has_exactly_one_row(ci_snapshot: Dict[str, Any], registry: List[Dict[str, Any]]) -> None:
    rows = ci_snapshot["strategy_rows"]
    ids = [r["strategy_id"] for r in rows]
    assert len(ids) == len(set(ids))
    by_id = {r["strategy_id"]: r for r in rows}
    assert len(registry) >= 138
    for entry in registry:
        row = by_id[entry["strategy_id"]]
        assert row["human_name"] == entry["human_name"] and row["desk"] == entry["desk"]
        assert row["lifecycle_status"] == entry["lifecycle_status"]
    for r in rows:
        for key in ROW_KEYS:
            assert key in r, (r["strategy_id"], key)
        assert r["category"] in L.CATEGORIES
        assert r["data_provenance"] in L.DATA_PROVENANCE_TAGS
        assert r["plain_english_perf_note"].strip()


def test_helpers_get_no_invented_metrics_and_unevaluated_rows_have_no_numbers(ci_snapshot: Dict[str, Any]) -> None:
    helpers = [r for r in ci_snapshot["strategy_rows"] if r["category"] == L.CAT_HELPER]
    assert len(helpers) >= 50
    for r in helpers:
        assert r["data_provenance"] == L.PROV_INFRA
        assert r["performance_verdict"] == "N/A_INFRASTRUCTURE_HELPER"
        assert all(r[k] is None for k in METRIC_KEYS)
    blanks = [r for r in ci_snapshot["strategy_rows"]
              if r["data_provenance"] == L.PROV_NONE or r["performance_verdict"] == "ARCHIVED_NO_RESCORE_RECORDED_FAILURE_STANDS"]
    assert blanks
    for r in blanks:
        assert all(r[k] is None for k in METRIC_KEYS), r["strategy_id"]
    archived = [r for r in blanks if r["performance_verdict"] == "ARCHIVED_NO_RESCORE_RECORDED_FAILURE_STANDS"]
    assert archived and all(r["category"] == L.CAT_RETIRED and r["closed_reason"] for r in archived)


def test_computed_rows_carry_walk_forward_fields(ci_snapshot: Dict[str, Any]) -> None:
    by_id = {r["strategy_id"]: r for r in ci_snapshot["strategy_rows"]}
    for sid in ("alpha.trend_vt", "strategies.crypto_factor_model", "strategies.stat_arb_pca", "carry_exec.engine"):
        r = by_id[sid]
        assert r["upgraded_sharpe"] is not None and r["baseline_sharpe"] is not None
        assert D(r["sharpe_delta"]) == (D(r["upgraded_sharpe"]) - D(r["baseline_sharpe"])).quantize(D("0.0001"))
        assert r["oos_sharpe"] is not None and r["dsr"] is not None and r["pbo"] is None
        assert 0 <= D(r["dsr"]) <= 1
        assert r["performance_verdict"] in {
            "PROMOTION_BARS_MET_PENDING_FORWARD_TEST", "UPGRADE_HELPS_POSITIVE_BUT_NOT_PROMOTABLE",
            "UPGRADE_HELPS_BUT_NOT_MATERIAL", "UPGRADE_DOES_NOT_HELP"}
        stats = r["evidence_detail"]["computed"]
        assert stats["upgraded"]["full"]["days"] > 900
    retired = by_id["strategies.funding_persistence"]
    assert retired["category"] == L.CAT_RETIRED and "closed_reason" in retired
    assert "Archived reason on record" in retired["plain_english_perf_note"]
    assert "stand-in for the catalogued pair engine" in by_id["carry_exec.engine"]["plain_english_perf_note"].lower()


# ---------------------------------------------------------------------------
# 4. Combined meta-strategy
# ---------------------------------------------------------------------------
def test_four_portfolios_with_exact_btc_benchmark(ci_snapshot: Dict[str, Any], fixture_panel: mfs.CryptoCompoundPanel) -> None:
    meta = ci_snapshot["meta_strategy_combined"]
    assert set(meta["portfolios"]) == {
        "LEGACY_EQUAL_UNUPGRADED", "UPGRADED_STANDALONE_META", "UPGRADED_STACKED_META_COMBINED", "BTC_BUY_AND_HOLD"}
    h = meta["headline_before_vs_after"]
    for key in ("legacy_sharpe", "standalone_sharpe", "stacked_alpha_sharpe", "btc_buy_and_hold_sharpe"):
        assert h[key] is not None
    start, end = meta["window"]["start"], meta["window"]["end"]
    p0 = fixture_panel.btc_closes[fixture_panel.dates[fixture_panel.dates.index(start) - 1]]
    expected = (D("100") * fixture_panel.btc_closes[end] / p0).quantize(D("0.01"))
    assert D(meta["portfolios"]["BTC_BUY_AND_HOLD"]["ending_nav"]) == expected
    for p in meta["portfolios"].values():
        for slice_name in ("full", "in_sample", "out_of_sample"):
            assert slice_name in p["stats"]
    w = meta["window"]
    assert w["in_sample_days"] + w["embargo_days"] + w["out_of_sample_days"] == w["days"]
    assert meta["performance_verdict"] in {
        "PROMOTION_BARS_MET_PENDING_FORWARD_TEST", "UPGRADE_HELPS_POSITIVE_BUT_NOT_PROMOTABLE",
        "UPGRADE_HELPS_BUT_NOT_MATERIAL", "UPGRADE_DOES_NOT_HELP"}
    assert meta["cscv_pbo"]["n_configs"] >= 6 and D(meta["cscv_pbo"]["pbo"]) <= 1
    assert meta["cost_stress_2x"]["cost_multiplier"] == "2"


def test_equity_curve_is_chart_ready(ci_snapshot: Dict[str, Any]) -> None:
    meta = ci_snapshot["meta_strategy_combined"]
    curve = meta["equity_curve"]
    assert curve is ci_snapshot["equity_curve"] or curve == ci_snapshot["equity_curve"]
    assert len(curve) <= L.EQUITY_CURVE_TARGET_POINTS + 6 and len(curve) >= 40
    first = curve[0]
    for k in ("legacy_nav", "standalone_nav", "stacked_meta_nav", "btc_nav"):
        assert first[k] == "100.00"
    assert first["stacked_dd_pct"] == first["legacy_dd_pct"] == "0.00"
    dates = [p["date"] for p in curve]
    assert dates == sorted(dates) and len(set(dates)) == len(dates)
    for p in curve:
        assert p["ts_utc"].endswith("T00:00:00Z")
        assert 0 <= D(p["stacked_dd_pct"]) <= 100 and 0 <= D(p["legacy_dd_pct"]) <= 100
        assert all(D(p[k]) >= 0 for k in ("legacy_nav", "standalone_nav", "stacked_meta_nav", "btc_nav"))
    assert curve[-1]["date"] == meta["window"]["end"]
    assert D(curve[-1]["stacked_meta_nav"]) == D(meta["portfolios"]["UPGRADED_STACKED_META_COMBINED"]["ending_nav"])
    assert D(curve[-1]["legacy_nav"]) == D(meta["portfolios"]["LEGACY_EQUAL_UNUPGRADED"]["ending_nav"])
    # the close timestamp of a day-labelled bar is the next midnight UTC (GROUND_TRUTH bar convention)
    assert curve[1]["ts_utc"] == (datetime.fromisoformat(curve[1]["date"]) + timedelta(days=1)).strftime("%Y-%m-%dT00:00:00Z")


def test_attribution_covers_every_sleeve_and_reconciles(ci_snapshot: Dict[str, Any]) -> None:
    meta = ci_snapshot["meta_strategy_combined"]
    attr = meta["sleeve_attribution"]
    assert [a["sleeve_key"] for a in attr] == sorted(meta["sleeves_included"])
    for a in attr:
        for k in ("avg_weight_pct", "standalone_upgraded_sharpe", "standalone_legacy_sharpe",
                  "marginal_contribution_to_meta_sharpe", "return_contribution_pct", "max_dd_contribution_pct",
                  "crossing_fee_savings_bps_per_year", "corr_to_btc"):
            assert k in a
        assert a["data_provenance"] == L.PROV_CI
        assert -1 <= D(a["corr_to_btc"]) <= 1
    assert abs(sum(D(a["avg_weight_pct"]) for a in attr) - D("100")) < D("0.5") or len(attr) < 5
    fx = meta["stacking_effects"]
    assert fx["reconciles"] is True and abs(D(fx["reconciliation_error"])) < D("1e-9")
    parts = D(fx["sum_sleeve_contributions_pct_pts"]) + D(fx["crossing_credit_pct_pts"]) - D(fx["rescale_cost_pct_pts"])
    assert abs(parts - D(fx["meta_total_pct_pts"])) <= D("0.02")
    assert D(fx["crossing_credit_pct_pts"]) >= 0 and D(fx["rescale_cost_pct_pts"]) >= 0
    assert D("0.15") <= D(fx["min_bocpd_multiplier"]) <= D(fx["avg_bocpd_multiplier"]) <= 1


# ---------------------------------------------------------------------------
# 5. Stacking mathematics on hand-built sleeves
# ---------------------------------------------------------------------------
def _days(n: int) -> List[str]:
    return [(datetime(2024, 1, 1) + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(n)]


def _r(coin: str = "BTC") -> Decimal:
    return L._rebal_frac(coin)


def test_stack_crossing_credit_is_exact_for_opposing_weights() -> None:
    days = _days(12)
    nets = {"A": {d: D("0.001") for d in days}, "B": {d: D("0.001") for d in days}}
    flat: Dict[str, Dict[str, Decimal]] = {d: {} for d in days}
    wa = {d: ({"BTC": D("0.4")} if i >= 5 else {}) for i, d in enumerate(days)}
    wb = {d: ({"BTC": D("-0.4")} if i >= 5 else {}) for i, d in enumerate(days)}
    res = L._stack(days, nets, {"A": wa, "B": wb})
    # both sleeves open opposite 0.4 BTC on day 5 at allocation 0.5 each: standalone 0.4*r, netted 0
    assert res.credit[days[5]] == D("0.4") * _r()
    assert all(res.credit[d] == 0 for i, d in enumerate(days) if i != 5)
    assert all(res.rescale[d] == 0 for d in days)
    assert res.returns[days[5]] == D("0.001") + D("0.4") * _r()
    same = L._stack(days, nets, {"A": wa, "B": wa})
    assert all(same.credit[d] == 0 for d in days), "same-direction trades cannot cross"
    none = L._stack(days, nets, {"A": None, "B": None})
    assert all(none.credit[d] == 0 and none.rescale[d] == 0 for d in days)
    assert flat  # keep the flat map referenced for readability


def test_stack_rescale_cost_when_a_sleeve_joins() -> None:
    days = _days(30)
    nets = {"A": {d: D("0.001") for d in days}, "B": {d: D("0.001") for d in days[10:]}}
    wa = {d: {"BTC": D("0.4")} for d in days}
    wb = {d: {} for d in days}
    res = L._stack(days, nets, {"A": wa, "B": wb})
    # day 10: allocation A 1 -> 0.5 against yesterday's 0.4 BTC => rescale trade of 0.2 BTC
    assert res.rescale[days[10]] == D("0.2") * _r()
    assert res.rescale[days[9]] == 0 and res.rescale[days[11]] == 0
    assert res.omega[days[10]] == {"A": D("0.5"), "B": D("0.5")}


def test_stack_weights_are_inverse_vol_and_equal_before_enough_history() -> None:
    days = _days(120)
    rng_a, rng_b = L._Lcg(11), L._Lcg(12)
    nets = {"A": {d: D("0.002") * rng_a.normal() for d in days}, "B": {d: D("0.010") * rng_b.normal() for d in days}}
    res = L._stack(days, nets, {"A": None, "B": None})
    assert res.omega[days[0]] == {"A": D("0.5"), "B": D("0.5")}
    assert res.omega[days[L.STACK_MIN_OBS - 1]] == {"A": D("0.5"), "B": D("0.5")}
    late = res.omega[days[100]]
    assert abs(sum(late.values()) - 1) < D("1e-40")
    assert late["A"] > late["B"] * 2, "the calmer sleeve must get the larger weight"
    eq = L._stack(days, nets, {"A": None, "B": None}, weighting="equal")
    assert all(eq.omega[d] == {"A": D("0.5"), "B": D("0.5")} for d in days)


def test_stack_bocpd_attenuation_hits_the_floor_and_can_be_disabled() -> None:
    days = _days(60)
    series = {}
    for i, d in enumerate(days):
        if i < 40:
            series[d] = D("0.001") if i % 2 == 0 else D("-0.001")
        else:
            series[d] = D("0.02") if i % 2 == 0 else D("-0.02")
    res = L._stack(days, {"A": series}, {"A": None})
    assert res.f_series[days[0]] == 1
    assert res.f_series[days[45]] == L.SIZE_MULT_FLOOR
    assert all(L.SIZE_MULT_FLOOR <= f <= L.SIZE_MULT_CAP for f in res.f_series.values())
    off = L._stack(days, {"A": series}, {"A": None}, use_bocpd=False)
    assert all(f == 1 for f in off.f_series.values())
    # attenuation only reduces exposure: scaled earn magnitude never exceeds the unscaled one
    assert all(abs(res.returns[d]) <= abs(series[d]) + D("1e-30") for d in days)


def test_stack_is_causal_prefix_invariant() -> None:
    days = _days(150)
    rngs = {k: L._Lcg(40 + i) for i, k in enumerate("ABC")}
    nets = {k: {d: D("0.004") * rngs[k].normal() for d in days} for k in "ABC"}
    wts = {k: {d: {"BTC": D("0.1") * (1 + (i % 3)) * (-1 if k == "B" else 1)} for i, d in enumerate(days)} for k in "ABC"}
    full = L._stack(days, nets, wts)
    cut = 90
    head = days[:cut]
    part = L._stack(head, {k: {d: nets[k][d] for d in head} for k in nets}, wts)
    for d in head:
        assert full.returns[d] == part.returns[d]
        assert full.f_series[d] == part.f_series[d]
    shocked = {k: {d: (v * 10 if i >= cut else v) for i, (d, v) in enumerate(nets[k].items())} for k in nets}
    again = L._stack(days, shocked, wts)
    assert all(full.returns[d] == again.returns[d] for d in head), "future returns must not move the past"


def test_collateral_overlay_is_a_flat_accrual_and_is_validated() -> None:
    days = _days(365)
    base = {d: D("0") for d in days}
    out = L.apply_collateral_overlay(base, D("602.04"))
    assert abs(sum(out.values()) - D("0.060204")) < D("1e-25")
    assert all(v == out[days[0]] for v in out.values())
    for bad in (D("-1"), D("5001"), D("NaN"), D("Infinity")):
        with pytest.raises(L.LedgerError):
            L.apply_collateral_overlay(base, bad)
    ok = {"engines": {"collateral_stacking": {
        "incremental_yield_boost_bps": D("602.04"), "directional_delta_added": D("0"), "regime": "CALM_RISK_ON"}}}
    assert L._load_collateral_overlay(ok)["incremental_yield_boost_bps_per_year"] == D("602.04")
    ok["engines"]["collateral_stacking"]["directional_delta_added"] = D("0.01")
    assert L._load_collateral_overlay(ok) is None, "overlay is only valid at exactly zero directional delta"
    assert L._load_collateral_overlay({"engines": {}}) is None


# ---------------------------------------------------------------------------
# Statistics helpers
# ---------------------------------------------------------------------------
def test_series_stats_exact_win_rate_profit_factor_and_short_series() -> None:
    days = _days(40)
    rets = {d: (D("0.02") if i % 2 == 0 else D("-0.01")) for i, d in enumerate(days)}
    st = L._series_stats(days, rets)
    assert st["status"] == "OK" and st["win_rate_pct"] == "50.00" and st["profit_factor"] == "2.0000"
    short = L._series_stats(days[:10], rets)
    assert short["status"] == "INSUFFICIENT_DAYS" and short["sharpe"] is None and short["dsr"] is None
    assert L._series_stats([], {})["days"] == 0


def test_walk_forward_split_is_chronological_with_embargo() -> None:
    days = _days(100)
    is_d, oos_d = L._wf_split(days)
    assert is_d == days[:60] and oos_d == days[65:]
    assert max(is_d) < min(oos_d) and len(days) - len(is_d) - len(oos_d) == L.EMBARGO_DAYS
    assert L._wf_split(days[:3]) == (days[:1], [])


def test_sample_indices_keeps_endpoints_and_extremes() -> None:
    idx = L._sample_indices(973, 80, (0, 972, 400, 700))
    assert idx[0] == 0 and idx[-1] == 972 and 400 in idx and 700 in idx and idx == sorted(set(idx))
    assert L._sample_indices(10, 80, ()) == list(range(10))


def test_signal_builders_are_dollar_neutral_and_deterministic(fixture_panel: mfs.CryptoCompoundPanel) -> None:
    feat = L._Feat(fixture_panel)
    i = len(feat.dates) - 40
    while date_weekday(feat.dates[i]) != 0:
        i += 1
    for name in ("XSMOM", "RESMOM", "REV", "FUNDIR"):
        w = L.GENERIC_SLEEVE_FNS[name](feat, i)
        assert w is not None and w
        assert sum(w.values()) == 0 and abs(sum(abs(x) for x in w.values()) - 1) < D("0.001")
        assert w == L.GENERIC_SLEEVE_FNS[name](feat, i)
    t = L.GENERIC_SLEEVE_FNS["TSMOM"](feat, i)
    assert t is not None and sum(abs(x) for x in t.values()) <= L.TSMOM_MAX_GROSS
    assert all(abs(x) <= L.SLEEVE_COIN_CAP for x in t.values())


def date_weekday(day: str) -> int:
    return datetime.fromisoformat(day).weekday()


# ---------------------------------------------------------------------------
# 7. Artifact readers, tolerant loaders and the joined snapshot
# ---------------------------------------------------------------------------
def _write(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(obj if isinstance(obj, str) else json.dumps(obj), encoding="utf-8")


def test_artifact_reader_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = tmp_path / "state"
    state.mkdir()
    log = L.ArtifactLog()
    assert L._read_artifact(None, "master_fund_ab", log) is None
    assert L._read_artifact(state, "master_fund_ab", log) is None
    _write(state / "master_fund_ab.json", '{"schema": NaN}')
    assert L._read_artifact(state, "master_fund_ab", log) is None
    _write(state / "master_fund_ab.json", '{"a": 1, "a": 2}')
    assert L._read_artifact(state, "master_fund_ab", log) is None
    _write(state / "master_fund_ab.json", "[1, 2]")
    assert L._read_artifact(state, "master_fund_ab", log) is None
    _write(state / "master_fund_ab.json", "\xff\xfe not json")
    assert L._read_artifact(state, "master_fund_ab", log) is None
    _write(state / "master_fund_ab.json", {"schema": "apex.master_fund_ab.v1", "big": "x" * 200})
    monkeypatch.setattr(L, "MAX_ARTIFACT_BYTES", 100)
    assert L._read_artifact(state, "master_fund_ab", log) is None
    monkeypatch.setattr(L, "MAX_ARTIFACT_BYTES", 8_000_000)
    assert L._read_artifact(state, "master_fund_ab", log)["schema"] == "apex.master_fund_ab.v1"
    statuses = [e["status"] for e in log.entries]
    assert statuses == [
        "ABSENT_NO_STATE_DIR", "ABSENT", "REFUSED_NON_FINITE_JSON_CONSTANT", "REFUSED_DUPLICATE_JSON_KEY",
        "REFUSED_NOT_AN_OBJECT", "REFUSED_UNREADABLE_OR_CORRUPT", "REFUSED_TOO_LARGE", "LOADED"]
    assert len(log.entries[-1]["file_sha256"]) == 64
    assert L._load_master_anchor({"schema": "something.else"}) is None
    assert L._load_master_anchor(None) is None


def test_retired_lab_loader_is_tolerant_and_counts_skips() -> None:
    reg_ids = ["strategies.funding_persistence", "strategies.orthogonal_factors", "alpha.smc"]
    as_dict = {"schema": "apex.retired_resurrection_lab.v1", "strategies": {
        "funding_persistence": {"before": {"sharpe": "-0.5"}, "after": {"sharpe": "0.2", "trade_count": 40}},
        "ghost_module": {"before": {"sharpe": "1"}}, "alpha.smc": {"note": "no numbers"}}}
    got, skipped = L._load_retired_lab(as_dict, reg_ids)
    assert list(got) == ["strategies.funding_persistence"] and skipped == 2
    as_list = {"schema": "apex.retired_resurrection_lab.v1", "rows": [
        {"module": "strategies.orthogonal_factors", "baseline": {"sharpe": "0.1"}, "resurrected": {"sharpe": "0.4", "cagr_pct": "3"}}, 7]}
    got2, skipped2 = L._load_retired_lab(as_list, reg_ids)
    assert got2["strategies.orthogonal_factors"]["after"]["ann_return_pct"] == D("3") and skipped2 == 0
    assert L._load_retired_lab({"schema": "other"}, reg_ids) == ({}, 0)


@pytest.fixture(scope="module")
def artifact_state(tmp_path_factory: pytest.TempPathFactory) -> Path:
    state = tmp_path_factory.mktemp("w34c_state") / "state"
    leg = {"sharpe": "-0.8260", "cagr_pct": "-4.01", "max_dd_pct": "14.98", "calmar": "-0.2674", "dsr": "0.0000",
           "psr": "0.0878", "fee_drag_bps": "653.26", "stop_fires": 1097}
    up = {"sharpe": "0.7808", "cagr_pct": "6.92", "max_dd_pct": "10.10", "calmar": "0.6848", "dsr": "0.0010",
          "psr": "0.9003", "fee_drag_bps": "1506.71", "stop_fires": 53}
    _write(state / "master_fund_ab.json", {
        "schema": "apex.master_fund_ab.v1", "data_origin": "local_verified",
        "splits": {"dev_start": "2024-02-01", "dev_end": "2025-11-10", "oos_start": "2025-11-11", "oos_end": "2026-09-30",
                   "full_start": "2024-02-01", "full_end": "2026-09-30", "full_days": 973, "oos_days": 324},
        "study_1_summary": {"stop_fires_reduction_pct": "95.17"},
        "study_3_meta": {
            "ab_superiority_confirmed": True, "bars_passed": 7, "bars_total": 10, "overall_verdict": "FAIL",
            "cscv_pbo_full_1x": "0.1173", "cscv_pbo_oos_1x": "0.4711",
            "legacy_full_1x": leg, "upgraded_full_1x": up,
            "legacy_oos_1x": dict(leg, sharpe="0.3901"), "upgraded_oos_1x": dict(up, sharpe="1.0317"),
            "paired_delta_full_1x": {"sharpe_delta": "1.6068", "paired_t_stat": "2.3636", "paired_spread_ann_bps": "1107.36"}}})
    _write(state / "retired_resurrection_lab.json", {
        "schema": "apex.retired_resurrection_lab.v1", "strategies": [
            {"strategy_id": "funding_persistence", "before": {"sharpe": "-0.67", "max_dd_pct": "20.1"},
             "after": {"sharpe": "0.31", "oos_sharpe": "0.20", "max_dd_pct": "11.2", "dsr": "0.02", "trade_count": 120}},
            {"strategy_id": "unknown_thing", "before": {"sharpe": "1"}}, {"garbage": True}]})
    sleeve = lambda eng, sh: {"engine_id": eng, "standalone_sharpe": sh, "standalone_cagr": D("-0.05"),  # noqa: E731
                              "standalone_max_dd": D("0.08"), "active_bars": 406, "pruning_status": "CAUSALLY_QUARANTINED_BLEEDER"}
    _write(state / "paper" / "grand_main_stack" / "grand_main_summary.json", (
        '{"schema_version": "APEX_GRAND_ALL_WAVES_MAIN_STACK_V1", "real_historical_market_data": true, "is_live_data": false,'
        ' "date_range": {"start": "2024-03-02", "end": "2026-11-23", "sim_days": 997},'
        ' "flagship_grand_stack": {"metrics": {"sharpe": 2.1707, "dsr_320": 0.2271, "max_drawdown": 0.128458},'
        ' "sleeves": {"a": {"engine_id": "hlp_liquidation_oi_flow_alpha", "standalone_sharpe": -0.3797, "standalone_cagr": -0.05,'
        ' "standalone_max_dd": 0.08, "active_bars": 406, "pruning_status": "CAUSALLY_QUARANTINED_BLEEDER"},'
        ' "b": {"engine_id": "hlp_liquidation_oi_flow_alpha", "standalone_sharpe": -1.829, "standalone_cagr": -0.11,'
        ' "standalone_max_dd": 0.2, "active_bars": 406, "pruning_status": "CAUSALLY_QUARANTINED_BLEEDER"},'
        ' "c": {"engine_id": "stat_arb_pca_w6", "standalone_sharpe": 0.5687, "standalone_cagr": 0.04,'
        ' "standalone_max_dd": 0.1, "active_bars": 900, "pruning_status": "ACTIVE_DIVERSIFIER"}}},'
        ' "three_way_stacking_ab_proof": {"grand_all_waves_combined": {"sharpe": 2.1707, "cagr_pct": 37.05, "max_drawdown_pct": 12.85, "eligible_sleeves": 68},'
        ' "live_core_and_w2_3_only": {"sharpe": -0.0723, "cagr_pct": -1.09, "max_drawdown_pct": 15.98, "eligible_sleeves": 15}},'
        ' "statistical_validation": {"cscv_pbo": {"pbo": 0.0}, "lookahead_invariance": {"passed": true}}}'))
    _write(state / "cross_exchange_edge_matrix.json", {
        "schema": "apex.cross_exchange_edge_matrix.v1", "data_origin": "local_verified", "venue_count": 15,
        "summary": {"actionable_shadow_ann_net_bps": "12453.98", "total_unlockable_ann_net_bps": "20765.98",
                    "top_edge_id": "HYPEREVM_COREWRITER_DELAY_BUFFERED_ARB", "top_edge_ann_net_bps": "3119.70"},
        "edges": [{"edge_id": "HYPEREVM_COREWRITER_DELAY_BUFFERED_ARB", "annualized_net_bps": "3119.70", "net_edge_bps": "9.5",
                   "all_in_cost_bps": "13.0", "verdict": "ACTIONABLE_SHADOW", "capital_efficiency_tier": "ZERO_CAP_FLASH"}]})
    _write(state / "composable_pod_stack.json", {"data_origin": "local_verified", "active_cycle": {"federated_layer": {
        "leverage_reduction_pct": "72.3270", "fee_spread_saved_usd": "191.9600", "standalone_estimated_cost_usd": "285.0300"}}})
    _write(state / "secrets_frontier_live.json", {"data_origin": "local_verified", "engines": {
        "collateral_stacking": {"incremental_yield_boost_bps": "602.04", "directional_delta_added": "0", "regime": "CALM_RISK_ON",
                                "drift_hard_blocked": True},
        "center_book": {"crossing_efficiency_pct": "78.65", "savings_bps_crossed": "8.47", "data_source": "OFFLINE_FIXTURE"}}})
    for book, nav, pnl, ret in (("carry_book", "199754.50", "-245.50", "-0.12"), ("live_edge_book", "230739.54", "30739.54", "15.37")):
        _write(state / "paper" / book / "book_state.json", {
            "nav_usd": nav, "net_pnl_usd": pnl, "return_pct": ret, "open_positions_count": 3,
            "as_of_utc": _iso(NOW_DT - timedelta(minutes=10))})
    _write(state / "paper" / "edge_scanner" / "latest.json", {"engine_role": "READ_ONLY_PUBLIC_SCANNER", "as_of_utc": _iso(NOW_DT - timedelta(minutes=5))})
    return state


@pytest.fixture(scope="module")
def joined_snapshot(artifact_state: Path, tmp_path_factory: pytest.TempPathFactory) -> Tuple[Dict[str, Any], Dict[str, Tuple[int, str]], Dict[str, Tuple[int, str]]]:
    before = _fingerprint(artifact_state)
    snap = L.build_strategy_performance_ledger_snapshot(
        data_dir=tmp_path_factory.mktemp("w34c_nodata") / "absent", state_dir=artifact_state, now_ms=NOW_MS,
        include_cost_stress=False, include_causality_proof=False)
    return snap, before, _fingerprint(artifact_state)


def test_joined_snapshot_is_read_only_and_logs_every_artifact(joined_snapshot: Any) -> None:
    snap, before, after = joined_snapshot
    assert before == after, "the ledger must never write, create or delete anything"
    status = {e["artifact"]: e["status"] for e in snap["source_artifacts"]}
    assert status["master_fund_ab.json"] == "LOADED" and status["grand_main_summary.json"] == "LOADED"
    assert status["secrets_frontier_live.json"] == "LOADED" and status["retired_resurrection_lab.json"] == "LOADED"
    assert L.verify_ledger_snapshot(snap)


def test_master_fund_verdict_is_not_softened(joined_snapshot: Any) -> None:
    snap, _, _ = joined_snapshot
    anchor = snap["master_fund_ab_anchor"]
    assert anchor["data_provenance"] == L.PROV_MASTER
    assert anchor["ab_superiority_confirmed"] is True and anchor["overall_verdict"] == "FAIL" and anchor["promotable"] is False
    assert "NOT promotable" in anchor["honesty_note"] and anchor["recompute_reconciliation"] is None
    assert anchor["legacy_full_1x"]["sharpe"] == "-0.8260" and anchor["upgraded_full_1x"]["sharpe"] == "0.7808"
    assert anchor["upgraded_oos_1x"]["sharpe"] == "1.0317" and anchor["stop_fires_reduction_pct"] == "95.17"
    row = next(r for r in snap["strategy_rows"] if r["strategy_id"] == "master_fund.compound_legacy_vs_upgraded")
    assert row["data_provenance"] == L.PROV_MASTER and row["performance_verdict"] == "AB_SUPERIORITY_CONFIRMED_BUT_BARS_FAILED"
    assert row["sharpe_delta"] == "1.6068" and row["pbo"] == "0.1173" and row["dsr"] == "0.0010"


def test_retired_lab_persisted_and_edge_evidence_join(joined_snapshot: Any) -> None:
    snap, _, _ = joined_snapshot
    by_id = {r["strategy_id"]: r for r in snap["strategy_rows"]}
    lab = by_id["strategies.funding_persistence"]
    assert lab["data_provenance"] == L.PROV_RETIRED and lab["baseline_sharpe"] == "-0.6700" and lab["upgraded_sharpe"] == "0.3100"
    assert lab["trade_count"] == 120 and "computed" not in lab["evidence_detail"]
    assert lab["evidence_sources"][0] == L.PROV_RETIRED and "computed_fallback_crosscheck" in lab["evidence_detail"]
    assert snap["retired_lab"] == {"entries_loaded": 1, "entries_skipped_unparseable": 2, "status": "LOADED"}
    pers = by_id["strategies.hlp_liquidation_oi_flow_alpha"]
    assert pers["data_provenance"] == L.PROV_PERSISTED and pers["baseline_sharpe"] is None and pers["upgraded_sharpe"] is None
    det = pers["evidence_detail"]["persisted_engine_run"]
    assert det["sleeve_count"] == 2 and det["sharpe_worst"] == "-1.8290" and det["sharpe_best"] == "-0.3797"
    assert pers["performance_verdict"] == "PERSISTED_FULL_SAMPLE_NEGATIVE_OR_FLAT" and "not re-computed" in pers["plain_english_perf_note"]
    both = by_id["strategies.stat_arb_pca"]
    assert both["data_provenance"] == L.PROV_CI and "persisted full-sample run" in both["plain_english_perf_note"]
    assert {L.PROV_CI, L.PROV_PERSISTED} <= set(both["evidence_sources"])
    edge = by_id["strategies.hyperevm_arb"]
    assert edge["data_provenance"] == L.PROV_SUBSYSTEM and edge["upgraded_sharpe"] is None
    assert edge["performance_verdict"] == "SUBSYSTEM_STRUCTURAL_EDGE_ESTIMATE_ONLY" and "not realized PnL" in edge["plain_english_perf_note"]
    assert edge["evidence_detail"]["subsystem_edges"][0]["is_realized_pnl"] is False
    ref = snap["grand_stack_reference"]
    assert ref["stack_dsr_320"] == "0.2271" and ref["self_declared_real_historical_data"] is True and "engines" not in ref


def test_subsystem_measurements_are_structural_not_sharpe(joined_snapshot: Any) -> None:
    snap, _, _ = joined_snapshot
    m = {(x["subsystem"], x["metric"]): x for x in snap["subsystem_measurements"]}
    assert m[("collateral_stacking", "incremental_yield_boost")]["value"] == "602.04"
    assert m[("composable_pod", "net_leverage_reduction")]["value"] == "72.33"
    assert m[("composable_pod", "fee_spread_savings")]["value"] == "67.35"
    assert m[("center_book", "savings_bps_crossed")]["subsystem_data_source"] == "OFFLINE_FIXTURE"
    assert m[("venue_edge_matrix", "total_unlockable_annualized_net")]["value"] == "20765.98"
    for x in snap["subsystem_measurements"]:
        assert x["data_provenance"] == L.PROV_SUBSYSTEM and x["is_realized_pnl"] is False
        assert x["measurement_class"] == "STRUCTURAL_NOT_TRADING_SHARPE"


def test_collateral_overlay_never_touches_alpha(joined_snapshot: Any, ci_snapshot: Dict[str, Any]) -> None:
    snap, _, _ = joined_snapshot
    meta, base = snap["meta_strategy_combined"], ci_snapshot["meta_strategy_combined"]
    key = "UPGRADED_STACKED_META_COMBINED"
    assert meta["portfolios"][key]["stats"] == base["portfolios"][key]["stats"], "overlay must not change alpha"
    col = meta["collateral_overlay"]
    assert col["applied_to"] == "total_with_collateral_only" and col["data_provenance"] == L.PROV_SUBSYSTEM
    assert col["incremental_yield_boost_bps_per_year"] == "602.04" and col["directional_delta_added"] == "0"
    assert col["subsystem_data_source"] == "NOT_STATED_BY_SUBSYSTEM"
    assert D(col["total_with_collateral_sharpe"]) > D(col["alpha_sharpe"])
    assert "COLLATERAL_OVERLAY_IS_OFFLINE_ESTIMATE_NOT_REALIZED_YIELD" in meta["honesty_flags"]
    ending = D(meta["equity_curve"][-1]["stacked_meta_total_nav"])
    assert ending > D(meta["equity_curve"][-1]["stacked_meta_nav"])
    assert base["collateral_overlay"]["applied_to"] == "nothing" and base["collateral_overlay"]["total_with_collateral_sharpe"] is None


def test_paper_fleet_join_and_rows(joined_snapshot: Any) -> None:
    snap, _, _ = joined_snapshot
    fleet = snap["live_paper_fleet_summary"]
    assert fleet["status"] == "OK" and fleet["is_real_money"] is False and fleet["data_provenance"] == L.PROV_PAPER
    assert fleet["active_live_ticking_count"] == 3 and fleet["active_books_with_equity"] == 2
    assert fleet["best_active_book"]["book_name"] == "live_edge_book" and fleet["worst_active_book"]["book_name"] == "carry_book"
    assert D(fleet["active_combined_paper_pnl_usd"]) == D("30494.04")
    paper_rows = [r for r in snap["strategy_rows"] if r["category"] == L.CAT_PAPER]
    assert {r["strategy_id"] for r in paper_rows} >= {"paper_book.carry_book", "paper_book.live_edge_book", "paper_book.edge_scanner"}
    book = next(r for r in paper_rows if r["strategy_id"] == "paper_book.live_edge_book")
    assert book["data_provenance"] == L.PROV_PAPER and book["live_paper_pnl_usd"] == "30739.54" and book["performance_verdict"] == "LIVE_PAPER_POSITIVE"
    assert all(r[k] is None for r in paper_rows for k in ("upgraded_sharpe", "baseline_sharpe", "dsr"))
    scanner = next(r for r in paper_rows if r["strategy_id"] == "paper_book.edge_scanner")
    assert scanner["performance_verdict"] == "LIVE_PAPER_NO_PNL_REPORTED" and scanner["live_paper_pnl_usd"] is None
    pair = next(r for r in snap["strategy_rows"] if r["strategy_id"] == "carry_exec.engine")
    assert pair["live_paper_pnl_usd"] == "-245.50" and L.PROV_PAPER in pair["evidence_sources"]
    assert snap["summary"]["by_category"][L.CAT_PAPER] == len(paper_rows)


# ---------------------------------------------------------------------------
# 8. Causality, sealing, determinism, viewer safety
# ---------------------------------------------------------------------------
def test_causality_proof_holds_and_leaky_control_is_detected(ci_snapshot: Dict[str, Any]) -> None:
    proof = ci_snapshot["causality_proof"]
    assert proof["causal_invariant_holds"] is True and proof["negative_control_detects_lookahead"] is True
    names = {c["check"] for c in proof["checks"]}
    assert {"weights_TSMOM", "weights_XSMOM", "weights_REV", "weights_RESMOM", "weights_FUNDIR", "weights_FUNDDISP",
            "stack_prefix_truncation", "engine_TSMOM_upgraded_returns"} <= names
    assert all(c["equal"] for c in proof["checks"]) and len(proof["prefix_sha256"]) == 64
    assert datetime.fromisoformat(proof["cut_date"]).weekday() == 2


def test_leaky_signal_really_does_change_with_future(fixture_panel: mfs.CryptoCompoundPanel) -> None:
    cut = "2025-06-04"
    pert = mfs._perturb_crypto_panel_after_cut(fixture_panel, cut)  # noqa: SLF001
    fb, fp = L._Feat(fixture_panel), L._Feat(pert)
    clean_b = L._prefix_hash(L._weekly_weights(fb, L._w_tsmom), cut)
    clean_p = L._prefix_hash(L._weekly_weights(fp, L._w_tsmom), cut)
    leaky_b = L._prefix_hash(L._weekly_weights(fb, L._w_leaky_forward), cut)
    leaky_p = L._prefix_hash(L._weekly_weights(fp, L._w_leaky_forward), cut)
    assert clean_b == clean_p and leaky_b != leaky_p


def test_snapshot_sealing_and_tamper_detection(ci_snapshot: Dict[str, Any]) -> None:
    s = ci_snapshot
    assert L.verify_ledger_snapshot(s) and len(s["snapshot_sha256"]) == 64
    bad = json.loads(json.dumps(s))
    bad["strategy_rows"][0]["upgraded_sharpe"] = "9.9999"
    assert not L.verify_ledger_snapshot(bad)
    bad2 = json.loads(json.dumps(s))
    bad2["snapshot_sha256"] = "0" * 64
    assert not L.verify_ledger_snapshot(bad2)
    bad3 = json.loads(json.dumps(s))
    bad3["schema"] = "apex.other.v1"
    assert not L.verify_ledger_snapshot(bad3)
    leak = json.loads(json.dumps(s))
    leak["meta_strategy_combined"]["scope_note"] = "see C:\\Users\\someone\\secret\\keys.txt"
    assert not L.verify_ledger_snapshot(leak)
    assert not L.verify_ledger_snapshot({})  # type: ignore[arg-type]


def test_snapshot_envelope_fields(ci_snapshot: Dict[str, Any]) -> None:
    s = ci_snapshot
    assert s["schema"] == L.SCHEMA and s["target_control_center_version"] == "21.15.0" and s["wave"] == "34-C"
    assert s["execution_mode"] == "PAPER_SHADOW_ONLY" and s["paper_shadow_only"] is True and s["live_order_capable"] is False
    assert s["viewer_safe"] is True and s["as_of_ms"] == NOW_MS and s["as_of_source"] == "EXPLICIT_NOW_MS"
    assert s["data_provenance_tags"] == list(L.DATA_PROVENANCE_TAGS) and len(s["assumptions"]) >= 6
    assert any("No maker (ALO) fill credit" in a for a in s["assumptions"])
    assert s["summary"]["row_count"] == len(s["strategy_rows"])
    assert sum(s["summary"]["by_category"].values()) == len(s["strategy_rows"])
    assert s["live_paper_fleet_summary"]["status"] == "DEGRADED_NO_STATE_DIR"
    assert {e["status"] for e in s["source_artifacts"]} == {"ABSENT_NO_STATE_DIR"}


def test_viewer_safety_no_floats_no_paths_no_wallets(ci_snapshot: Dict[str, Any], joined_snapshot: Any) -> None:
    for snap in (ci_snapshot, joined_snapshot[0]):
        assert find_viewer_safety_violations(snap) == []
        text = json.dumps(snap, allow_nan=False, sort_keys=True)
        assert not any(isinstance(x, float) for x in _walk(snap))
        for needle in ("http://", "https://", "C:\\", "/Users/", "AppData", "0x", "BEGIN PRIVATE", "state/mainnet"):
            assert needle not in text, needle
        assert text.isascii()


def test_two_builds_are_byte_identical(tmp_path: Path) -> None:
    a = L.build_strategy_performance_ledger_snapshot(
        data_dir=tmp_path / "x", state_dir=tmp_path / "y", now_ms=NOW_MS, include_cost_stress=False, include_causality_proof=False)
    b = L.build_strategy_performance_ledger_snapshot(
        data_dir=tmp_path / "x", state_dir=tmp_path / "y", now_ms=NOW_MS, include_cost_stress=False, include_causality_proof=False)
    assert a["snapshot_sha256"] == b["snapshot_sha256"] and json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    c = L.build_strategy_performance_ledger_snapshot(
        data_dir=tmp_path / "x", state_dir=tmp_path / "y", now_ms=NOW_MS + 1, include_cost_stress=False, include_causality_proof=False)
    assert c["snapshot_sha256"] != a["snapshot_sha256"]


def test_cli_prints_sealed_json(ci_snapshot: Dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(L, "build_strategy_performance_ledger_snapshot", lambda *a, **k: ci_snapshot)
    assert L.main(["--json", "--now-ms", str(NOW_MS)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["snapshot_sha256"] == ci_snapshot["snapshot_sha256"]
    assert L.main(["--now-ms", str(NOW_MS)]) == 0
    text = capsys.readouterr().out
    assert "Sharpe" in text and ci_snapshot["snapshot_sha256"] in text


def test_ledger_does_not_depend_on_the_wall_clock_when_now_ms_given(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def no_clock() -> int:
        raise AssertionError("wall clock read with an explicit now_ms")

    monkeypatch.setattr(L.time, "time_ns", no_clock)
    snap = L.build_strategy_performance_ledger_snapshot(
        data_dir=tmp_path / "x", state_dir=tmp_path / "y", now_ms=NOW_MS, include_cost_stress=False, include_causality_proof=False)
    assert snap["as_of_ms"] == NOW_MS


# ---------------------------------------------------------------------------
# Optional: real local data smoke (skipped in CI)
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not os.environ.get("APEX_W34C_REAL_DATA_DIR"), reason="set APEX_W34C_REAL_DATA_DIR to run against real local data")
def test_real_local_data_reproduces_the_persisted_master_fund_ab() -> None:
    snap = L.build_strategy_performance_ledger_snapshot(
        data_dir=os.environ["APEX_W34C_REAL_DATA_DIR"], state_dir=os.environ.get("APEX_W34C_REAL_STATE_DIR"), now_ms=NOW_MS)
    assert snap["data_origin"] == L.ORIGIN_LOCAL and snap["meta_strategy_combined"]["data_provenance"] == L.PROV_REAL
    assert snap["causality_proof"]["causal_invariant_holds"] is True
    rec = (snap["master_fund_ab_anchor"] or {}).get("recompute_reconciliation")
    if rec is not None:
        assert rec["matches"] is True, rec

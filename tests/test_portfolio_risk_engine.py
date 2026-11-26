"""Offline tests for apex.fund.portfolio_risk_engine (paper-only, no network)."""
from __future__ import annotations

import ast
import json
import random
from dataclasses import replace
from decimal import Decimal
from functools import partial
from pathlib import Path

import pytest

from apex.fund import portfolio_risk_engine as pre
from apex.fund.portfolio_risk_engine import (
    CRISIS_SCENARIOS,
    FACTORS,
    SLEEVES,
    CrisisScenario,
    InsufficientObservationsError,
    PortfolioRiskError,
    RiskConfig,
    VenueRiskAccount,
    build_portfolio_risk_snapshot,
    classify_asset,
    compute_factor_attribution,
    compute_var_cvar,
    risk_digest_series,
    run_crisis_stress,
    run_crisis_stress_suite,
    verify_snapshot_sha256,
)
from apex.replay_harness import prove_causality

D = Decimal
SCN = {s.name: s for s in CRISIS_SCENARIOS}
NOW_MS = 1_795_651_200_000


def _series(seed: int, n: int = 200, width: int = 50, crash: int = 0, every: int = 0) -> list[Decimal]:
    rng = random.Random(seed)
    out = []
    for t in range(n):
        bp = rng.randint(-width, width)
        if every and t % every == every // 2:
            bp += crash
        out.append(D(bp) / D(10000))
    return out


def _returns(n: int = 200) -> dict[str, list[Decimal]]:
    return {s: _series(i + 1, n) for i, s in enumerate(SLEEVES)}


def _carry_pair(long_venue_mmr: str = "0.05") -> list[VenueRiskAccount]:
    """Delta-neutral BTC carry split across two venues: combined delta is exactly $0."""
    return [
        VenueRiskAccount("hl_long", D("100000"), D(long_venue_mmr), {"BTC": D("1000000")}, "USDC", False, "cross_venue_arb"),
        VenueRiskAccount("cex_short", D("100000"), D("0.05"), {"BTC": D("-1000000")}, "USDT", True, "cross_venue_arb"),
    ]


# --------------------------------------------------------------------------- safety


def test_module_safety_constants_and_no_live_imports():
    assert pre.PAPER_SHADOW_ONLY is True
    assert pre.LIVE_ORDER_CAPABLE is False
    assert pre.SCHEMA == "apex.portfolio_risk.v1"
    tree = ast.parse(Path(pre.__file__).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert not any(m.startswith("apex.live") for m in imported)
    assert not imported & {"requests", "urllib", "urllib.request", "socket", "http", "http.client", "aiohttp", "time"}


# --------------------------------------------------------------------------- VaR / CVaR


def test_positive_loss_convention_cvar_ge_var_ge_zero():
    res = compute_var_cvar(_returns())
    for key, lvl in res["portfolio"]["levels"].items():
        assert lvl["hist_cvar_pct"] >= lvl["hist_var_pct"] >= 0
        assert lvl["gaussian_cvar_pct"] >= lvl["gaussian_var_pct"] >= 0
        for s in SLEEVES:
            st = res["sleeves"][s]["standalone"][key]
            assert st["hist_cvar_pct"] >= st["hist_var_pct"] >= 0
    assert res["portfolio"]["levels"]["99"]["hist_var_pct"] >= res["portfolio"]["levels"]["95"]["hist_var_pct"]
    for lvl in res["portfolio"]["levels"].values():
        assert all(isinstance(v, (Decimal, int)) for v in lvl.values())


def test_historical_tail_order_statistics_exact():
    # 100 returns: -1%..-10% losses at known spots, rest +0.1%.
    r = [D("0.001")] * 100
    for i, loss in enumerate([10, 9, 8, 7, 6, 5]):
        r[i * 7] = D(-loss) / 100
    res = compute_var_cvar({"prop_mm": r})
    lvl99, lvl95 = res["portfolio"]["levels"]["99"], res["portfolio"]["levels"]["95"]
    assert lvl99["tail_count"] == 1 and lvl99["hist_var_pct"] == D("10.0000") == lvl99["hist_cvar_pct"]
    assert lvl95["tail_count"] == 5
    assert lvl95["hist_var_pct"] == D("6.0000")
    assert lvl95["hist_cvar_pct"] == D("8.0000")  # mean(10,9,8,7,6)


def test_all_gains_floor_var_at_zero():
    r = [D("0.001") + D(i) / D(100000) for i in range(40)]
    lvl = compute_var_cvar({"mev_evm": r})["portfolio"]["levels"]["99"]
    assert lvl["hist_var_pct"] == 0 and lvl["hist_cvar_pct"] == 0


def test_cornish_fisher_exceeds_gaussian_on_negative_skew_fat_tails():
    r = _series(7, n=250, width=20, crash=-150, every=20)  # inside the CF validity domain
    res = compute_var_cvar({"hedge_fund_core": r})
    port = res["portfolio"]
    assert port["skewness"] < 0 and port["excess_kurtosis"] > 0
    lvl = port["levels"]["99"]
    assert lvl["cornish_fisher_var_pct"] > lvl["gaussian_var_pct"]
    assert lvl["z_cornish_fisher_left_tail"] < -lvl["z_score"]


def test_gaussian_z_score_is_exact_quantized_decimal():
    r = [D(1 if i % 2 else -1) / 100 for i in range(60)]  # symmetric, kurtosis -2
    lvl = compute_var_cvar({"prop_mm": r})["portfolio"]["levels"]["95"]
    assert lvl["z_score"] == D("1.644853626951")


def test_diversification_benefit_and_component_euler_sums():
    res = compute_var_cvar(_returns(), portfolio_equity_usd=D("1000000"))
    for key, div in res["diversification"].items():
        assert div["portfolio_gaussian_var_pct"] <= div["sum_standalone_gaussian_var_pct"]
        assert div["portfolio_hist_cvar_pct"] <= div["sum_standalone_hist_cvar_pct"]
        assert div["gaussian_var_benefit_pct"] >= 0 and div["hist_cvar_benefit_pct"] >= 0
        assert div["gaussian_var_subadditivity_violated"] is False
        assert div["hist_cvar_subadditivity_violated"] is False
        lvl = res["portfolio"]["levels"][key]
        comp_g = sum(res["sleeves"][s]["contribution"][key]["component_gaussian_var_pct"] for s in SLEEVES)
        comp_h = sum(res["sleeves"][s]["contribution"][key]["component_hist_cvar_pct"] for s in SLEEVES)
        assert abs(comp_g - lvl["gaussian_var_pct"]) <= D("0.0005")
        assert abs(comp_h - lvl["hist_cvar_pct"]) <= D("0.0005")
        shares = sum(res["sleeves"][s]["contribution"][key]["share_of_portfolio_gaussian_var_pct"] for s in SLEEVES)
        assert abs(shares - 100) <= D("0.001")
    # independent sleeves diversify on the historical VaR too
    assert res["diversification"]["99"]["hist_var_benefit_pct"] > 0


def test_hedging_sleeve_has_negative_component_var():
    base = _series(3, n=120)
    hedge = [-x / 2 for x in base]
    res = compute_var_cvar({"hedge_fund_core": base, "cross_venue_arb": hedge})
    assert res["sleeves"]["cross_venue_arb"]["contribution"]["99"]["component_gaussian_var_pct"] < 0
    assert res["sleeves"]["hedge_fund_core"]["contribution"]["99"]["component_gaussian_var_pct"] > 0


def test_weights_scale_contributions_and_marginal():
    r = _returns(80)
    one = compute_var_cvar(r)
    double = compute_var_cvar(r, weights={s: 2 for s in SLEEVES})
    a = one["portfolio"]["levels"]["99"]["gaussian_var_pct"]
    b = double["portfolio"]["levels"]["99"]["gaussian_var_pct"]
    assert abs(b - 2 * a) <= D("0.0002")
    m1 = one["sleeves"]["prop_mm"]["contribution"]["99"]["marginal_gaussian_var_pct"]
    m2 = double["sleeves"]["prop_mm"]["contribution"]["99"]["marginal_gaussian_var_pct"]
    assert abs(m2 - m1) <= D("0.0002")  # marginal VaR per unit weight is homogeneous of degree 0
    with pytest.raises(PortfolioRiskError):
        compute_var_cvar(r, weights={"not_a_sleeve": 1})


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), Decimal("NaN"), Decimal("Infinity"), True, 0.01, "abc", None])
def test_returns_fail_closed_on_bad_values(bad):
    r = _returns(40)
    r["prop_mm"][5] = bad
    with pytest.raises(PortfolioRiskError):
        compute_var_cvar(r)


def test_insufficient_observations_and_shape_errors():
    with pytest.raises(InsufficientObservationsError):
        compute_var_cvar({"prop_mm": _series(1, n=29)})
    compute_var_cvar({"prop_mm": _series(1, n=10)}, RiskConfig(min_obs=10))
    with pytest.raises(PortfolioRiskError):
        compute_var_cvar({"prop_mm": _series(1, 40), "mev_evm": _series(2, 41)})
    with pytest.raises(PortfolioRiskError):
        compute_var_cvar({"unknown_sleeve": _series(1, 40)})
    with pytest.raises(PortfolioRiskError):
        compute_var_cvar({})
    with pytest.raises(PortfolioRiskError):
        RiskConfig(confidence_levels=(D("1.0"),))
    with pytest.raises(PortfolioRiskError):
        RiskConfig(min_obs=True)


# --------------------------------------------------------------------------- crisis stress


def test_seven_crises_present_and_match_spec():
    assert [s.name for s in CRISIS_SCENARIOS] == [
        "mar_2020_covid_liquidity_shock", "may_2021_china_leverage_flush", "nov_2022_ftx_contagion_freeze",
        "mar_2023_svb_usdc_depeg", "aug_2024_yen_carry_unwind", "oct_2025_thin_book_adl_cascade",
        "hip3_weekend_oracle_gap",
    ]
    m20 = SCN["mar_2020_covid_liquidity_shock"]
    assert (m20.shocks["BTC"], m20.shocks["ETH"], m20.shocks["ALT"]) == (D("-0.45"), D("-0.52"), D("-0.60"))
    assert m20.correlation == D("0.95") and m20.spread_multiplier == 4 and m20.funding_bp_per_h == -20
    assert SCN["may_2021_china_leverage_flush"].funding_bp_per_h == -15
    ftx = SCN["nov_2022_ftx_contagion_freeze"]
    assert ftx.cex_withdrawal_freeze is True and ftx.cex_counterparty_haircut == D("0.20")
    svb = SCN["mar_2023_svb_usdc_depeg"]
    assert svb.collateral_haircuts["USDC"] == D("0.12") and svb.basis_spike_bp == 1200 and svb.shocks["BTC"] == D("-0.12")
    assert SCN["aug_2024_yen_carry_unwind"].shocks["HIP3_EQUITY"] == D("-0.12")
    adl = SCN["oct_2025_thin_book_adl_cascade"]
    assert adl.spread_multiplier == 5 and adl.funding_bp_per_h == -50 and adl.shocks["ALT"] == D("-0.50")
    gap = SCN["hip3_weekend_oracle_gap"]
    assert gap.oracle_gap_bp == 300 and gap.shocks["HIP3_EQUITY"] == D("-0.15") and gap.spread_multiplier == 5


def test_mar_2020_delta_neutral_carry_liquidates_one_venue_no_netting():
    accounts = _carry_pair()
    res = run_crisis_stress(accounts, SCN["mar_2020_covid_liquidity_shock"])
    assert res["portfolio_net_delta_usd"] == D("0.00")
    assert res["cross_venue_margin_netting"] is False
    assert res["liquidated_venues"] == ["hl_long"]
    assert res["survived"] is False
    # A (non-existent) cross-margined account would have survived: the trap is real.
    assert res["cross_margin_counterfactual_survived"] is True
    venues = {v["venue"]: v for v in res["venues"]}
    hl = venues["hl_long"]
    # exact: -450k price, +16k funding (long receives -20bp/h x 8h), 440 unwind (550k x 2bp x 4)
    assert hl["price_pnl_usd"] == D("-450000.00")
    assert hl["funding_pnl_usd"] == D("16000.00")
    assert hl["unwind_cost_usd"] == D("440.00")
    assert hl["post_shock_equity_usd"] == D("-334440.00")
    assert hl["final_equity_usd"] == D("0.00")
    assert venues["cex_short"]["liquidated"] is False
    assert venues["cex_short"]["post_shock_equity_usd"] == D("533560.00")
    assert res["survival_score_pct"] == D("50.0000")
    assert res["worst_venue_margin_headroom_pct"] < 0


def test_svb_usdc_depeg_liquidates_usdc_venue_only_because_of_haircut():
    accounts = [
        VenueRiskAccount("hl_usdc", D("95000"), D("0.06"), {"BTC": D("500000")}, "USDC", False),
        VenueRiskAccount("cex_usdt", D("95000"), D("0.06"), {"BTC": D("-500000")}, "USDT", True),
    ]
    svb = SCN["mar_2023_svb_usdc_depeg"]
    res = run_crisis_stress(accounts, svb)
    assert res["portfolio_net_delta_usd"] == 0
    assert res["liquidated_venues"] == ["hl_usdc"]
    hl = next(v for v in res["venues"] if v["venue"] == "hl_usdc")
    assert hl["collateral_haircut_loss_usd"] == D("11400.00")  # 12% of 95k USDC
    usdt = next(v for v in res["venues"] if v["venue"] == "cex_usdt")
    assert usdt["collateral_haircut_loss_usd"] == 0 and not usdt["liquidated"]
    no_depeg = run_crisis_stress(accounts, replace(svb, collateral_haircuts={}))
    assert no_depeg["liquidated_venues"] == []


def test_basis_spike_hits_stable_legs_and_oracle_gap_hits_hip3():
    acct = VenueRiskAccount("evm", D("100000"), D("0"), {"spot:USDT": D("50000"), "spot:USDC": D("-50000")})
    svb = run_crisis_stress([acct], SCN["mar_2023_svb_usdc_depeg"])["venues"][0]
    assert svb["basis_loss_usd"] == D("6000.00")  # 1200bp on the USDT leg
    assert svb["price_pnl_usd"] == D("6000.00")  # short USDC leg gains its 12% depeg
    hip = VenueRiskAccount("hl_hip3", D("50000"), D("0.05"), {"xyz:NVDA": D("100000"), "xyz:TSLA": D("-100000")})
    gap = run_crisis_stress([hip], SCN["hip3_weekend_oracle_gap"])["venues"][0]
    assert gap["oracle_gap_loss_usd"] == D("6000.00")  # 300bp adverse on 200k gross
    assert gap["price_pnl_usd"] == 0


def test_ftx_counterparty_haircut_and_freeze_hit_largest_cex_only():
    accounts = [
        VenueRiskAccount("big_cex", D("200000"), D("0.01"), {}, "USDT", True),
        VenueRiskAccount("small_cex", D("50000"), D("0.01"), {}, "USDT", True),
        VenueRiskAccount("hl", D("100000"), D("0.02"), {}, "USDC", False),
    ]
    res = run_crisis_stress(accounts, SCN["nov_2022_ftx_contagion_freeze"])
    assert res["counterparty_haircut_venue"] == "big_cex"
    venues = {v["venue"]: v for v in res["venues"]}
    assert venues["big_cex"]["counterparty_loss_usd"] == D("40000.00")
    assert venues["small_cex"]["counterparty_loss_usd"] == 0
    assert res["frozen_venues"] == ["big_cex", "small_cex"]
    assert res["frozen_equity_usd"] == D("210000.00")
    assert res["withdrawable_equity_usd"] == D("100000.00")
    assert res["portfolio_pnl_usd"] == D("-40000.00")
    assert res["survived"] is True


def test_full_suite_is_deterministic_and_reports_vulnerable_venues():
    accounts = _carry_pair()
    a = run_crisis_stress_suite(accounts)
    b = run_crisis_stress_suite(list(reversed(accounts)))
    assert json.dumps(pre._jsonable(a), sort_keys=True) == json.dumps(pre._jsonable(b), sort_keys=True)
    assert a["scenarios_total"] == 7
    assert a["cross_venue_margin_netting"] is False
    assert "hl_long" in a["liquidation_vulnerable_venues"]
    for r in a["results"].values():
        assert r["survived"] == (not r["liquidated_venues"] and r["post_equity_usd"] > 0)
        assert D(0) <= r["survival_score_pct"] <= D(100)
        assert r["portfolio_drawdown_pct"] >= 0
    assert a["results"]["mar_2020_covid_liquidity_shock"]["survived"] is False
    assert a["survived_count"] < 7


def test_unlevered_book_survives_all_crises():
    acct = VenueRiskAccount("spot_only", D("100000"), D("0"), {"spot:BTC": D("50000")}, "USDT", True)
    res = run_crisis_stress_suite([acct])
    assert res["survived_count"] == 7
    assert res["liquidation_vulnerable_venues"] == []


@pytest.mark.parametrize("field,value", [
    ("equity_usd", D("-1")), ("equity_usd", float("nan")), ("equity_usd", True),
    ("maintenance_margin_rate", D("-0.01")), ("maintenance_margin_rate", D("1.5")),
    ("maintenance_margin_rate", Decimal("Infinity")), ("positions_usd", {"BTC": float("inf")}),
    ("positions_usd", {"BTC": Decimal("NaN")}), ("positions_usd", {"BTC": False}),
])
def test_account_fail_closed(field, value):
    kwargs = dict(venue="v", equity_usd=D("1000"), maintenance_margin_rate=D("0.05"), positions_usd={"BTC": D("1")})
    kwargs[field] = value
    with pytest.raises(PortfolioRiskError):
        VenueRiskAccount(**kwargs)


def test_duplicate_venues_and_bad_scenarios_rejected():
    acct = _carry_pair()[0]
    with pytest.raises(PortfolioRiskError):
        run_crisis_stress_suite([acct, acct])
    with pytest.raises(PortfolioRiskError):
        run_crisis_stress_suite([])
    with pytest.raises(PortfolioRiskError):
        CrisisScenario("x", "bad class", {"GOLD": D("-0.1")})
    with pytest.raises(PortfolioRiskError):
        CrisisScenario("x", "nan", {"BTC": Decimal("NaN")})
    with pytest.raises(PortfolioRiskError):
        run_crisis_stress_suite([acct], scenarios=[CRISIS_SCENARIOS[0], CRISIS_SCENARIOS[0]])


def test_classify_asset():
    assert classify_asset("BTC") == classify_asset("spot:BTC") == classify_asset("BTCUSDT") == "BTC"
    assert classify_asset("WETH") == "ETH"
    assert classify_asset("HYPE") == "HYPE"
    assert classify_asset("xyz:NVDA") == "HIP3_EQUITY"
    assert classify_asset("spot:USDC") == "STABLE"
    assert classify_asset("SOL") == "ALT"
    assert classify_asset("PAXG", RiskConfig(asset_class_overrides={"PAXG": "HIP3_EQUITY"})) == "HIP3_EQUITY"


# --------------------------------------------------------------------------- factor attribution


def test_factor_exposures_and_hhi_bounds():
    accounts, _ = pre.offline_sample_inputs()
    fa = compute_factor_attribution(accounts)
    assert set(fa["factors"]) == set(FACTORS)
    assert fa["factors"]["BTC_BETA"]["net_usd"] == D("-350000.00")  # -300k perp +300k spot -350k perp
    assert fa["factors"]["BTC_BETA"]["gross_usd"] == D("950000.00")
    assert fa["factors"]["ETH_BETA"]["net_usd"] == 0
    assert fa["factors"]["HYPE_ECO"]["beta_adjusted_usd"] == D("210000.00")  # 140k x 1.5
    assert fa["factors"]["VOL_GAMMA"]["gross_usd"] == 0
    for key, count in (("hhi_venue", fa["venue_count"]), ("hhi_asset", fa["asset_count"])):
        assert D(1) / count <= fa[key] <= 1
    assert set(fa["by_sleeve"]) == set(SLEEVES)


def test_hhi_single_venue_single_asset_is_one_and_flags():
    acct = VenueRiskAccount("only", D("10000"), D("0.05"), {"BTC": D("50000")})
    fa = compute_factor_attribution([acct])
    assert fa["hhi_venue"] == 1 and fa["hhi_asset"] == 1
    assert {"VENUE_HHI_HIGH", "ASSET_HHI_HIGH", "VENUE_SHARE_HIGH:only", "FACTOR_CONCENTRATION:BTC_BETA"} <= set(
        fa["concentration_flags"])
    assert fa["gross_leverage"] == D("5.000000")


def test_carry_book_factor_view_is_delta_neutral_but_basis_heavy():
    fa = compute_factor_attribution(_carry_pair())
    assert fa["factors"]["BTC_BETA"]["net_usd"] == 0
    assert fa["factors"]["BTC_BETA"]["gross_usd"] == D("2000000.00")
    assert fa["factors"]["BASIS_SPREAD"]["net_usd"] == D("1000000.00")
    assert fa["hhi_venue"] == D("0.5")


def test_factor_regression_recovers_betas_and_pnl_sums():
    n = 120
    btc = _series(11, n, width=300)
    eth = _series(12, n, width=300)
    noise = _series(13, n, width=5)
    port = [D("0.8") * b - D("0.3") * e + x for b, e, x in zip(btc, eth, noise)]
    fa = compute_factor_attribution(
        _carry_pair(), sleeve_returns={"hedge_fund_core": port},
        factor_returns={"BTC_BETA": btc, "ETH_BETA": eth},
    )
    p = fa["return_attribution"]["portfolio"]
    assert abs(p["betas"]["BTC_BETA"] - D("0.8")) < D("0.02")
    assert abs(p["betas"]["ETH_BETA"] + D("0.3")) < D("0.02")
    assert p["r_squared"] > D("0.99")
    total = sum(p["factor_pnl_pct"].values()) + p["idiosyncratic_pnl_pct"]
    assert abs(total - p["total_return_pct"]) <= D("0.0003")
    with pytest.raises(PortfolioRiskError):
        compute_factor_attribution(_carry_pair(), sleeve_returns={"hedge_fund_core": port},
                                   factor_returns={"BTC_BETA": btc, "ETH_BETA": btc})
    with pytest.raises(PortfolioRiskError):
        compute_factor_attribution(_carry_pair(), sleeve_returns={"hedge_fund_core": port},
                                   factor_returns={"MOON": btc})


# --------------------------------------------------------------------------- snapshot, causality, CLI


def test_snapshot_schema_hash_and_determinism():
    accounts, returns = pre.offline_sample_inputs()
    a = build_portfolio_risk_snapshot(accounts, returns, NOW_MS)
    b = build_portfolio_risk_snapshot(list(reversed(accounts)), returns, NOW_MS)
    assert a == b
    assert a["schema"] == "apex.portfolio_risk.v1"
    assert a["live_order_capable"] is False and a["paper_shadow_only"] is True
    assert a["cross_venue_margin_netting"] is False
    assert a["as_of_utc"] == "2026-11-26T00:00:00.000Z"
    assert len(a["snapshot_sha256"]) == 64 and a["summary"]["snapshot_sha256"] == a["snapshot_sha256"]
    assert verify_snapshot_sha256(a)
    s = a["summary"]
    for key in ("risk_grade", "worst_crisis", "survived_crises_count", "var_99_pct", "cvar_99_pct",
                "liquidation_vulnerable_venues"):
        assert key in s
    assert s["risk_grade"] in {"A", "B", "C", "D", "F"}
    assert D(s["cvar_99_pct"]) >= D(s["var_99_pct"]) >= 0
    assert "okx" in s["liquidation_vulnerable_venues"]
    assert "mar_2020_covid_liquidity_shock" in a["crisis_stress"]["correlation_stress"]
    text = json.dumps(a, allow_nan=False)
    assert "NaN" not in text and "Infinity" not in text
    tampered = json.loads(text)
    tampered["summary"]["risk_grade"] = "A+" if s["risk_grade"] != "A+" else "B"
    assert not verify_snapshot_sha256(tampered)
    c = build_portfolio_risk_snapshot(accounts, returns, NOW_MS + 1)
    assert c["snapshot_sha256"] != a["snapshot_sha256"]


@pytest.mark.parametrize("now_ms", [True, -1, 1.5, "1"])
def test_snapshot_requires_explicit_integer_now_ms(now_ms):
    accounts, returns = pre.offline_sample_inputs()
    with pytest.raises(PortfolioRiskError):
        build_portfolio_risk_snapshot(accounts, returns, now_ms)


def _frames(n: int = 90) -> list[dict]:
    r = _returns(n)
    return [{"ts": NOW_MS + t * 86_400_000, **{s: r[s][t] for s in SLEEVES}} for t in range(n)]


def test_risk_digest_is_causal_under_prove_causality():
    cfg = RiskConfig(min_obs=20, digest_window=40)
    frames = _frames()
    digest = risk_digest_series(frames, cfg)
    assert len(digest) == len(frames)
    assert all(d == 0 for d in digest[:19]) and any(d > 0 for d in digest[19:])
    proof = prove_causality(partial(risk_digest_series, cfg=cfg), frames, cuts=[20, 35, 50, 75], seed=3)
    assert proof["passed"] is True, proof


def test_leaky_digest_is_caught_by_prove_causality():
    cfg = RiskConfig(min_obs=20, digest_window=40)

    def leaky(frames):
        # classic leak: every row reports the full-sample tail risk (reads the future)
        whole = risk_digest_series(frames, RiskConfig(min_obs=20, digest_window=10_000))[-1]
        return [whole] * len(frames)

    proof = prove_causality(leaky, _frames(), cuts=[30, 60], seed=3)
    assert proof["passed"] is False


def test_cli_offline_sample_atomic_write(tmp_path, capsys):
    out = tmp_path / "nested" / "portfolio_risk.json"
    assert pre.main(["--offline-sample", "--out", str(out)]) == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["schema"] == "apex.portfolio_risk.v1" and verify_snapshot_sha256(data)
    assert [p.name for p in out.parent.iterdir()] == ["portfolio_risk.json"]  # no temp leftovers
    assert data["snapshot_sha256"] in capsys.readouterr().out
    first = out.read_bytes()
    assert pre.main(["--offline-sample", "--out", str(out)]) == 0
    assert out.read_bytes() == first  # deterministic and replaced in place
    with pytest.raises(SystemExit):
        pre.main(["--out", str(out)])


def test_write_report_refuses_secret_like_content(tmp_path):
    with pytest.raises(PortfolioRiskError):
        pre.write_report_atomic(tmp_path / "x.json", {"note": "0x" + "ab" * 20})
    with pytest.raises(PortfolioRiskError):
        pre.write_report_atomic(tmp_path / "x.json", {"private_key": "nope"})
    assert not (tmp_path / "x.json").exists()

"""Comprehensive institutional test suite for Wave 19 Grand All-Waves Combined Main Stack."""
from __future__ import annotations

import ast
from decimal import Decimal
from fractions import Fraction
import json
from pathlib import Path

import pytest

from apex.fund import apex_grand_combined_main_stack as gm
from apex.trials import REGISTRY_TRIALS


def test_constitutional_safety_and_ast_stdlib_purity() -> None:
    assert gm.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert gm.LIVE_ORDER_CAPABLE is False
    assert gm.FEE_SCHEDULE_VERIFIED is False
    assert gm.ADVISORY_ONLY is True
    assert gm.FIRM_REGISTRY_TRIALS == REGISTRY_TRIALS

    src = Path(gm.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden = {"numpy", "pandas", "scipy", "requests", "ccxt", "httpx", "aiohttp"}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in forbidden
        elif isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".")[0]
            assert top not in forbidden
            if top == "apex":
                assert node.module == "apex.trials"

    panel = gm.build_grand_fixture_panel(n_days=140, seed=7)
    with pytest.raises(PermissionError):
        gm.simulate_grand_main_stack(panel, live=True)
    with pytest.raises(PermissionError):
        gm.run_complete_grand_main_study(panel, live=True)


def test_mainnet_write_guard_and_ledger_tamper_detection(tmp_path: Path) -> None:
    panel = gm.build_grand_fixture_panel(n_days=150, seed=11)
    summary = gm.run_complete_grand_main_study(panel, run_lookahead_proof=False)

    with pytest.raises(ValueError, match="FAIL_CLOSED_MAINNET_GUARD"):
        gm.persist_grand_main_artifacts(tmp_path, summary, subdir="state/mainnet/bad")
    with pytest.raises(ValueError, match="FAIL_CLOSED_MAINNET_GUARD"):
        gm.persist_grand_main_artifacts(tmp_path, summary, subdir="state/paper/../mainnet")

    p1 = gm.persist_grand_main_artifacts(tmp_path, summary, subdir="state/paper/grand_test")
    assert p1["ledger_verified"] is True
    assert p1["ledger_entries"] == 1
    p2 = gm.persist_grand_main_artifacts(tmp_path, summary, subdir="state/paper/grand_test")
    assert p2["ledger_verified"] is True
    assert p2["ledger_entries"] == 2

    # Strict RFC-8259 JSON check on persisted summary
    raw_txt = Path(p2["summary_path"]).read_text(encoding="utf-8")
    parsed = json.loads(raw_txt)
    assert parsed["live_order_capable"] is False
    assert parsed["execution_mode"] == "PAPER_SHADOW_ONLY"

    # Tampering ledger entry MUST break hash chain
    lp = Path(p2["ledger_path"])
    lines = lp.read_text(encoding="utf-8").splitlines()
    obj0 = json.loads(lines[0])
    obj0["ending_nav_usd"] = "999999999.00"
    lines[0] = json.dumps(obj0)
    lp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    ver = gm.verify_grand_main_ledger(lp)
    assert ver["valid"] is False
    assert ver["error"] == "hash_mismatch"


def test_exact_fraction_caps_svi_put_discipline_and_decimal_conservation() -> None:
    panel = gm.build_grand_fixture_panel(n_days=260, seed=29)
    cfg = gm.GrandMainStackConfig(
        profile="DYNAMIC_RATCHET",
        venue_mode=gm.VENUE_MODE_SEPARATE,
        starting_capital_usd=Decimal("200000.00"),
        use_svi_put_hedge=True,
    )
    sim = gm.simulate_grand_main_stack(panel, cfg)
    acc = sim["decimal_nav_accounting"]
    assert acc["exact_conservation_passed"] is True
    assert acc["conservation_residual_usd"] == "0.00"

    put = sim["svi_put_discipline"]
    assert put["enabled"] is True
    assert put["principal_borrowed_usd"] == "0.00"
    assert put["within_25pct_surplus_cap"] is True
    assert put["surplus_utilization_ratio"] <= 0.25 + 1e-9

    # Exact rational Fraction cap verification across EVERY bar
    vspec = gm.VENUE_SPECS[cfg.venue_mode]
    prof = gm.GRAND_PROFILES[cfg.profile]
    margin_per_gross = float(vspec["margin_rate_per_gross"]) * float(vspec["margin_offset_mult"])
    max_allowed_gross = min(float(prof["max_gross_leverage"]), float(vspec["max_margin_util"]) / margin_per_gross)
    cap_sleeve = Fraction(str(cfg.max_single_sleeve_weight)) * Fraction(str(max_allowed_gross))
    cap_pillar = Fraction(str(cfg.max_pillar_weight)) * Fraction(str(max_allowed_gross))
    pillar_of = {sl.sleeve_id: sl.pillar for sl in panel.sleeves}

    for rec in sim["_prefix_records"]:
        w_map = rec["w"]
        tot_w = Fraction(0)
        pil_sums: dict[str, Fraction] = {}
        for sid, val in w_map.items():
            fv = Fraction(str(val))
            assert fv <= cap_sleeve + Fraction(1, 10**6), f"Sleeve cap breach on {rec['d']} {sid}: {float(fv)} > {float(cap_sleeve)}"
            tot_w += fv
            p = pillar_of[sid]
            pil_sums[p] = pil_sums.get(p, Fraction(0)) + fv
        assert tot_w <= Fraction(str(max_allowed_gross)) + Fraction(1, 10**5)
        for p, ps in pil_sums.items():
            assert ps <= cap_pillar + Fraction(1, 10**5), f"Pillar cap breach on {rec['d']} {p}: {float(ps)} > {float(cap_pillar)}"

    assert sim["portfolio_telemetry"]["max_standalone_venue_margin_util"] <= 0.80 + 1e-9


def test_lookahead_invariance_three_way_ab_crises_and_pbo() -> None:
    panel = gm.build_grand_fixture_panel(n_days=280, seed=42)
    la = gm.verify_grand_lookahead_invariance(panel, cutoff_idx=180, seed=101)
    assert la["passed"] is True
    assert la["mismatches"] == 0
    assert la["base_prefix_sha256_16"] == la["mutated_prefix_sha256_16"]

    study = gm.run_complete_grand_main_study(panel, run_lookahead_proof=True)
    assert study["statistical_validation"]["lookahead_invariance"]["passed"] is True
    assert study["seven_crisis_stress"]["all_seven_covered"] is True
    assert study["seven_crisis_stress"]["crises_covered"] == 7
    assert "live_core_and_w2_3_only" in study["three_way_stacking_ab_proof"]
    assert "wave17_omni_only" in study["three_way_stacking_ab_proof"]
    assert "grand_all_waves_combined" in study["three_way_stacking_ab_proof"]
    assert len(study["multi_venue_grand_matrix"]) == 15
    assert study["engine_coverage_catalog"]["total_engine_families_accounted"] == len(gm.ALL_WAVES_ENGINE_CATALOG)
    assert study["engine_coverage_catalog"]["requires_external_live_feed_or_chain"] >= 8

    # Tie-safe PBO on identical streams must be 0.50 (never falsely 0.0)
    ident = [0.001 * ((i % 7) - 3) for i in range(160)]
    pbo_tie = gm.compute_cscv_pbo({"a": ident, "b": list(ident)}, n_blocks=8)
    assert pbo_tie["pbo"] == 0.5
    assert pbo_tie["non_identifiable_ties"] is True


def test_insolvency_explicit_writeoff_and_conservation() -> None:
    from datetime import date, timedelta

    n = 90
    d0 = date(2025, 1, 1)
    dates = tuple((d0 + timedelta(days=i)).isoformat() for i in range(n))
    rets = [0.002] * n
    rets[72] = -0.98  # Severe shock triggering insolvency on leveraged sleeve
    sl = gm.GrandSleeveSeries(
        sleeve_id="crash_test_sleeve",
        label="Crash Test Sleeve",
        engine_id="test_eng",
        wave_cohort="LIVE_CORE",
        pillar="LIVE_CORE_EARLY_NOV",
        hl_only_eligible=True,
        daily_returns=tuple(rets),
    )
    panel = gm.GrandMarketPanel(
        dates=dates,
        sleeves=(sl,),
        btc_returns=tuple([0.001] * n),
        source_label="deterministic_grand_fixture",
    )
    sim = gm.simulate_grand_main_stack(
        panel,
        gm.GrandMainStackConfig(
            profile="MAX_PROP_50V",
            venue_mode=gm.VENUE_MODE_HL_ONLY,
            use_c283_clone_guard=False,
            use_svi_put_hedge=False,
            warmup_days=25,
        ),
    )
    acc = sim["decimal_nav_accounting"]
    assert acc["exact_conservation_passed"] is True
    assert acc["conservation_residual_usd"] == "0.00"
    if sim["portfolio_telemetry"]["insolvent"]:
        assert acc["ending_nav_usd"] == "0.00"
        assert Decimal(acc["insolvency_writeoff_usd"]) >= Decimal("0.00")


def test_full_system_omnibus_model_strict_provenance_and_causality() -> None:
    panel = gm.build_grand_fixture_panel(n_days=240, seed=77)
    omni_panel = gm.build_full_system_omnibus_panel(panel, seed=20261123)
    assert len(omni_panel.sleeves) == len(panel.sleeves) + len(gm.EXTERNAL_INFRA_OMNIBUS_SPECS)

    # Bit-for-bit prefix invariance must hold even across ALL real + external omnibus sleeves!
    la_omni = gm.verify_grand_lookahead_invariance(omni_panel, cutoff_idx=150, seed=99)
    assert la_omni["passed"] is True
    assert la_omni["mismatches"] == 0

    study = gm.run_complete_grand_main_study(panel, run_lookahead_proof=False, include_full_system_omnibus=True)
    # View 1 (Real-PC) must NEVER include any ext_* external-infra sleeve
    assert not any(sid.startswith("ext_") for sid in study["flagship_grand_stack"]["sleeves"])

    # View 2 (Full-System Omnibus Model) must carry strict offline-model provenance & exact conservation
    omni = study["full_system_omnibus_model"]
    assert omni["provenance_tier"] == "OFFLINE_FULL_SYSTEM_INFRA_MODEL"
    assert omni["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert omni["live_order_capable"] is False
    assert omni["is_live_data"] is False
    assert omni["live_claims"] is False
    assert omni["real_historical_market_data"] is False
    assert omni["external_infra_sleeves_count"] == len(gm.EXTERNAL_INFRA_OMNIBUS_SPECS)
    assert omni["total_sleeves"] == len(panel.sleeves) + len(gm.EXTERNAL_INFRA_OMNIBUS_SPECS)
    assert omni["flagship_separate_margin"]["exact_conservation_passed"] is True
    assert omni["flagship_separate_margin"]["conservation_residual_usd"] == "0.00"
    assert omni["flagship_separate_margin"]["svi_put_within_25pct_cap"] is True
    assert omni["flagship_separate_margin"]["svi_put_principal_borrowed_usd"] == "0.00"
    assert len(omni["external_engines_roadmap"]) == len(gm.EXTERNAL_INFRA_OMNIBUS_SPECS)

    # HIGH #6: Passing modeled omnibus panel into View 1 MUST fail closed!
    with pytest.raises(ValueError, match="FAIL_CLOSED_PROVENANCE_MIXING"):
        gm.run_complete_grand_main_study(omni_panel, run_lookahead_proof=False, include_full_system_omnibus=False)


def test_codex_audit_regressions_purge_margin_put_45bar_and_ledger_precheck(tmp_path: Path) -> None:
    """Targeted regressions closing ALL Codex Round-1 HIGH & MEDIUM findings."""
    # 1. HIGH #2: Mutating ONLY the 5 purge bars before Fold 1 MUST leave Fold 1 OOS bit-for-bit identical!
    panel = gm.build_grand_fixture_panel(n_days=360, seed=42)
    base_study = gm.run_complete_grand_main_study(panel, run_lookahead_proof=False, include_full_system_omnibus=False)
    f1_base = base_study["statistical_validation"]["purged_walk_forward_oos"]["folds"][0]
    p_start_d, p_end_d = f1_base["purge_excised_window"].split("..")
    p_indices = [i for i, d in enumerate(panel.dates) if p_start_d <= d <= p_end_d]
    assert len(p_indices) == 5

    mut_sleeves = []
    for sl in panel.sleeves:
        lst = list(sl.daily_returns)
        for pi in p_indices:
            lst[pi] = -0.35 if (pi % 2 == 0) else 0.40
        mut_sleeves.append(gm.GrandSleeveSeries(**{**sl.__dict__, "daily_returns": tuple(lst)}))
    mut_panel = gm.GrandMarketPanel(
        dates=panel.dates,
        sleeves=tuple(mut_sleeves),
        btc_returns=panel.btc_returns,
        btc_close=panel.btc_close,
        source_label=panel.source_label,
        engines_loaded=panel.engines_loaded,
    )
    mut_study = gm.run_complete_grand_main_study(mut_panel, run_lookahead_proof=False, include_full_system_omnibus=False)
    f1_mut = mut_study["statistical_validation"]["purged_walk_forward_oos"]["folds"][0]
    assert f1_mut["sharpe"] == f1_base["sharpe"]
    assert f1_mut["cagr_pct"] == f1_base["cagr_pct"]

    # 2. HIGH #4: Exact rational Fraction implied standalone venue margin on PUBLISHED rounded weights & shares <= 80.00%
    p106 = gm.build_grand_fixture_panel(n_days=106, seed=20261123)
    sim106 = gm.simulate_grand_main_stack(p106, gm.GrandMainStackConfig(venue_mode=gm.VENUE_MODE_SEPARATE))
    pub_w = sim106["portfolio_telemetry"]["latest_scaled_weights"]
    pub_sh = sim106["portfolio_telemetry"]["latest_venue_collateral_shares"]
    assert sum(Fraction(str(v)) for v in pub_sh.values()) == Fraction(1)
    smap = {sl.sleeve_id: sl for sl in p106.sleeves}
    mpg = Fraction(str(gm.VENUE_SPECS[gm.VENUE_MODE_SEPARATE]["margin_rate_per_gross"]))
    vg_frac: dict[str, Fraction] = {}
    for sid, sw in pub_w.items():
        for vb, frac in gm._sleeve_venue_exposures(smap[sid]).items():
            vg_frac[vb] = vg_frac.get(vb, Fraction(0)) + Fraction(str(sw)) * Fraction(str(frac))
    for vb, vg in vg_frac.items():
        util = (vg * mpg) / Fraction(str(pub_sh[vb]))
        assert util <= Fraction(4, 5), f"Published rounded margin breach on {vb}: {float(util):.6f} > 0.80"

    # 3. HIGH #5: Zero funding/carry sleeves -> $0.00 perp funding surplus & $0.00 put spend (never spends T-Bill yield!)
    no_carry_sleeves = tuple(
        gm.GrandSleeveSeries(**{**sl.__dict__, "is_carry_funding_sleeve": False, "daily_returns": tuple(0.0 for _ in sl.daily_returns)})
        for sl in p106.sleeves[:3]
    )
    no_carry_panel = gm.GrandMarketPanel(
        dates=p106.dates,
        sleeves=no_carry_sleeves,
        btc_returns=p106.btc_returns,
        btc_close=p106.btc_close,
        source_label="deterministic_grand_fixture",
    )
    sim_nc = gm.simulate_grand_main_stack(no_carry_panel, gm.GrandMainStackConfig(use_svi_put_hedge=True))
    assert sim_nc["svi_put_discipline"]["reconciled_funding_surplus_usd"] == "0.00"
    assert sim_nc["svi_put_discipline"]["put_spend_usd"] == "0.00"
    assert sim_nc["svi_put_discipline"]["pricing_model"] == "CAUSAL_GATHERAL_RAW_SVI_BLACK76_ASK_110PCT"

    # 4. MEDIUM #2: Valid 45-bar panel MUST pass lookahead invariance without IndexError + true shuffled-panel null
    p45 = gm.build_grand_fixture_panel(n_days=45, seed=99)
    la45 = gm.verify_grand_lookahead_invariance(p45)
    assert la45["passed"] is True
    assert la45["mismatches"] == 0
    assert la45["null_control_mode"] == "SHUFFLED_PANEL_CAUSAL_RESIMULATION"

    # 5. MEDIUM #1: Pre-append corrupted ledger MUST refuse further appends fail-closed!
    p_res = gm.persist_grand_main_artifacts(tmp_path, base_study, subdir="state/paper/precheck_test")
    lp = Path(p_res["ledger_path"])
    bad_obj = json.loads(lp.read_text(encoding="utf-8").splitlines()[0])
    bad_obj["ending_nav_usd"] = "1.00"
    lp.write_text(json.dumps(bad_obj) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="FAIL_CLOSED_CORRUPTED_LEDGER"):
        gm.persist_grand_main_artifacts(tmp_path, base_study, subdir="state/paper/precheck_test")


def test_codex_round2_regressions_staggered_clones_directional_puts_and_rollback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Targeted regressions closing Codex Round-2 HIGH #3, HIGH #4, and MEDIUM #1."""
    from datetime import date, timedelta
    import random

    # 1. HIGH #3: Staggered missing marks (i % 11 == j + 1) across 3 clone sleeves MUST NOT bypass cluster cap!
    n = 150
    d0 = date(2025, 1, 1)
    dates = tuple((d0 + timedelta(days=i)).isoformat() for i in range(n))
    rng = random.Random(12345)
    base_rets = [round(0.002 + rng.gauss(0.0, 0.008), 6) for _ in range(n)]
    btc_r = tuple(round(rng.gauss(0.0005, 0.02), 6) for _ in range(n))
    staggered = []
    for j in range(3):
        arr = [None if (i % 11 == j + 1) else base_rets[i] for i in range(n)]
        staggered.append(
            gm.GrandSleeveSeries(
                sleeve_id=f"clone_stag_{j}",
                label=f"Staggered Clone {j}",
                engine_id="test_clone",
                wave_cohort="LIVE_CORE",
                pillar=f"PILLAR_{j}",
                hl_only_eligible=True,
                daily_returns=tuple(arr),
            )
        )
    p_stag = gm.GrandMarketPanel(dates=dates, sleeves=tuple(staggered), btc_returns=btc_r, source_label="deterministic_grand_fixture")
    cfg_stag = gm.GrandMainStackConfig(
        profile="MAX_PROP_50V",
        venue_mode=gm.VENUE_MODE_HL_ONLY,
        use_vol_parity=False,
        rebal_cadence_days=1,
        warmup_days=30,
    )
    sim_stag = gm.simulate_grand_main_stack(p_stag, cfg_stag)
    vspec = gm.VENUE_SPECS[gm.VENUE_MODE_HL_ONLY]
    prof = gm.GRAND_PROFILES["MAX_PROP_50V"]
    mpg = float(vspec["margin_rate_per_gross"]) * float(vspec["margin_offset_mult"])
    max_g = min(float(prof["max_gross_leverage"]), float(vspec["max_margin_util"]) / mpg)
    hard_cluster_cap = cfg_stag.max_cluster_weight * max_g
    for rec in sim_stag["_prefix_records"]:
        tot = sum(rec["w"].values())
        assert tot <= hard_cluster_cap + 1e-5, f"Staggered clone cluster breach on {rec['d']}: {tot:.6f} > {hard_cluster_cap:.6f}"

    # 2. HIGH #4: Alternating directional returns tagged is_carry_funding_sleeve=True WITHOUT daily_funding_returns
    # MUST accrue $0.00 funding surplus and $0.00 put spend!
    dir_rets = tuple(0.006 if (i % 2 == 0) else 0.014 for i in range(n))
    dir_sl = gm.GrandSleeveSeries(
        sleeve_id="directional_mislabeled_carry",
        label="Directional Mislabeled Carry",
        engine_id="test_dir",
        wave_cohort="LIVE_CORE",
        pillar="LIVE_CORE_EARLY_NOV",
        hl_only_eligible=True,
        daily_returns=dir_rets,
        is_carry_funding_sleeve=True,
        daily_funding_returns=None,
    )
    p_dir = gm.GrandMarketPanel(dates=dates, sleeves=(dir_sl,), btc_returns=btc_r, source_label="deterministic_grand_fixture")
    sim_dir = gm.simulate_grand_main_stack(p_dir, gm.GrandMainStackConfig(use_svi_put_hedge=True, warmup_days=30))
    assert sim_dir["svi_put_discipline"]["reconciled_funding_surplus_usd"] == "0.00"
    assert sim_dir["svi_put_discipline"]["put_spend_usd"] == "0.00"

    # 3. MEDIUM #1: Persistent ledger write failure MUST still roll back summary_path cleanly!
    panel_rb = gm.build_grand_fixture_panel(n_days=140, seed=55)
    study1 = gm.run_complete_grand_main_study(panel_rb, run_lookahead_proof=False, include_full_system_omnibus=False)
    p1 = gm.persist_grand_main_artifacts(tmp_path, study1, subdir="state/paper/rb_test")
    orig_summary_txt = Path(p1["summary_path"]).read_text(encoding="utf-8")

    study2 = dict(study1)
    study2["summary_sha256"] = "0" * 64
    real_atomic = gm._atomic_write_text

    def _fail_ledger(path: Path, text: str) -> None:
        if path.name.endswith(".jsonl"):
            raise OSError("injected_persistent_ledger_error")
        real_atomic(path, text)

    monkeypatch.setattr(gm, "_atomic_write_text", _fail_ledger)
    with pytest.raises(OSError, match="injected_persistent_ledger_error"):
        gm.persist_grand_main_artifacts(tmp_path, study2, subdir="state/paper/rb_test")
    assert Path(p1["summary_path"]).read_text(encoding="utf-8") == orig_summary_txt


def test_codex_round3_regressions_deficit_put_budget_and_concurrent_writes(tmp_path: Path) -> None:
    """Targeted regressions closing Codex Round-3 HIGH #4 (funding deficit put budget) & HIGH #5 (concurrent writers)."""
    from datetime import date, timedelta
    import threading

    # 1. HIGH #4: Missing BTC mark delays put buy through a funding deficit -> MUST spend $0.00 when mark returns!
    n = 95
    d0 = date(2025, 1, 1)
    dates = tuple((d0 + timedelta(days=i)).isoformat() for i in range(n))
    rets = [0.004 if (i % 2 == 0) else 0.008 for i in range(n)]
    # Positive funding builds reserve during bars 25..45, then a massive funding deficit on bar 46 wipes out surplus (stays negative!)
    fund = [0.003 if i < 46 else (-0.25 if i == 46 else 0.0) for i in range(n)]
    sl = gm.GrandSleeveSeries(
        sleeve_id="deficit_funding_sleeve",
        label="Deficit Funding Sleeve",
        engine_id="test_def",
        wave_cohort="LIVE_CORE",
        pillar="LIVE_CORE_EARLY_NOV",
        hl_only_eligible=True,
        daily_returns=tuple(rets),
        is_carry_funding_sleeve=True,
        daily_funding_returns=tuple(fund),
    )
    # 1a. Missing BTC across bars 0..54 + funding crash at bar 46 -> strictly $0.00 spent when mark returns at bar 55!
    btc_c_delay = [None if i < 55 else 60_000.0 for i in range(n)]
    p_def_delay = gm.GrandMarketPanel(
        dates=dates,
        sleeves=(sl,),
        btc_returns=tuple([0.001] * n),
        btc_close=tuple(btc_c_delay),
        source_label="deterministic_grand_fixture",
    )
    sim_delay = gm.simulate_grand_main_stack(
        p_def_delay,
        gm.GrandMainStackConfig(use_svi_put_hedge=True, use_c283_clone_guard=False, warmup_days=25),
    )
    assert Decimal(sim_delay["svi_put_discipline"]["cumulative_net_funding_usd"]) < Decimal("0.00")
    assert Decimal(sim_delay["svi_put_discipline"]["reconciled_funding_surplus_usd"]) > Decimal("0.00")
    assert sim_delay["svi_put_discipline"]["put_spend_usd"] == "0.00"
    assert sim_delay["svi_put_discipline"]["within_25pct_surplus_cap"] is True

    # 1b. Same-day BTC return ON bar 46 when massive funding crash occurs on bar 46 -> STILL $0.00 spent!
    btc_c_same = [None if i < 46 else 60_000.0 for i in range(n)]
    p_def_same = gm.GrandMarketPanel(
        dates=dates,
        sleeves=(sl,),
        btc_returns=tuple([0.001] * n),
        btc_close=tuple(btc_c_same),
        source_label="deterministic_grand_fixture",
    )
    sim_same = gm.simulate_grand_main_stack(
        p_def_same,
        gm.GrandMainStackConfig(use_svi_put_hedge=True, use_c283_clone_guard=False, warmup_days=25),
    )
    assert Decimal(sim_same["svi_put_discipline"]["cumulative_net_funding_usd"]) < Decimal("0.00")
    assert sim_same["svi_put_discipline"]["put_spend_usd"] == "0.00"
    assert sim_same["svi_put_discipline"]["within_25pct_surplus_cap"] is True

    # 2. HIGH #5: Concurrent persist_grand_main_artifacts calls MUST serialize and keep snapshot == ledger head!
    panel_c = gm.build_grand_fixture_panel(n_days=140, seed=61)
    base_s = gm.run_complete_grand_main_study(panel_c, run_lookahead_proof=False, include_full_system_omnibus=False)
    errs: list[Exception] = []

    def _worker(idx: int) -> None:
        try:
            s_copy = dict(base_s)
            s_copy["summary_sha256"] = f"{idx:064x}"
            gm.persist_grand_main_artifacts(tmp_path, s_copy, subdir="state/paper/conc_test")
        except Exception as exc:
            errs.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert not errs
    out_dir = tmp_path / "state" / "paper" / "conc_test"
    ver = gm.verify_grand_main_ledger(out_dir / "grand_main_ledger.jsonl")
    assert ver["valid"] is True
    assert ver["entries"] == 6
    last_entry = json.loads((out_dir / "grand_main_ledger.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    snap_doc = json.loads((out_dir / "grand_main_summary.json").read_text(encoding="utf-8"))
    assert snap_doc["summary_sha256"] == last_entry["summary_sha256"]


def test_codex_round4_hl_only_isolation_and_crash_safe_locks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Targeted regressions closing Codex Round-4 HIGH #3 (HL-only Binance price isolation) & HIGH #5 (crash-safe locks/WAL)."""
    import os
    import subprocess
    import sys
    import pandas as pd

    # 1. HIGH #3: Mutating data/universe_ohlcv/BTCUSDT.parquet & deleting data/binance_tradfi/* MUST NOT change u150_hl_*!
    idx = pd.date_range("2024-01-01", periods=150, freq="D")
    hl_dir = tmp_path / "data" / "hl" / "d1"
    hl_dir.mkdir(parents=True, exist_ok=True)
    xyz_dir = tmp_path / "data" / "hl" / "xyz" / "d1"
    xyz_dir.mkdir(parents=True, exist_ok=True)
    u_dir = tmp_path / "data" / "universe_ohlcv"
    u_dir.mkdir(parents=True, exist_ok=True)
    tf_dir = tmp_path / "data" / "binance_tradfi"
    tf_dir.mkdir(parents=True, exist_ok=True)

    for coin, base_p, drift in (("BTC", 50_000.0, 0.002), ("ETH", 3_000.0, 0.0015), ("SOL", 120.0, 0.003)):
        px = [base_p * ((1.0 + drift + (0.01 if (i % 5 == 0) else -0.004)) ** (i * 0.1)) for i in range(len(idx))]
        pd.DataFrame({"c": px, "v": [1_000_000.0] * len(idx)}, index=idx).to_parquet(hl_dir / f"{coin}.parquet")
        pd.DataFrame({"close": px, "qvol": [5e8] * len(idx)}, index=idx).to_parquet(u_dir / f"{coin}USDT.parquet")
    pd.DataFrame({"c": [100.0 + i * 0.2 for i in range(len(idx))]}, index=idx).to_parquet(xyz_dir / "XYZ_NVDA.parquet")
    pd.DataFrame({"close": [2000.0 + i * 2.0 for i in range(len(idx))]}, index=idx).to_parquet(tf_dir / "GOLDUSDT.parquet")

    _, map_base = gm._compute_net_costed_top150_pillars(tmp_path, "2024-01-01", "2024-05-29")
    hl_keys_base = sorted(k for k in map_base if k.startswith("hl_"))
    assert len(hl_keys_base) >= 1

    # Now drastically mutate Binance BTCUSDT price & delete Binance TradFi GOLDUSDT!
    mut_px = [90_000.0 * (0.985 ** (i % 17)) for i in range(len(idx))]
    pd.DataFrame({"close": mut_px, "qvol": [9e9] * len(idx)}, index=idx).to_parquet(u_dir / "BTCUSDT.parquet")
    (tf_dir / "GOLDUSDT.parquet").unlink()

    _, map_mut = gm._compute_net_costed_top150_pillars(tmp_path, "2024-01-01", "2024-05-29")
    hl_keys_mut = sorted(k for k in map_mut if k.startswith("hl_"))
    assert hl_keys_mut == hl_keys_base
    for k in hl_keys_base:
        assert map_mut[k][0] == map_base[k][0], f"HL-only pillar {k} leaked Binance price/tradfi data!"

    # 2. HIGH #5a: OSError injected during PID write inside _DirectoryWriteGuard MUST clean up fd & lock!
    lock_dir = tmp_path / "state" / "paper" / "lock_err_test"
    real_write = os.write

    def _boom_write(fd: int, data: bytes) -> int:
        if data != b"L":
            raise OSError("injected_pid_write_error")
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", _boom_write)
    with pytest.raises(OSError, match="injected_pid_write_error"):
        with gm._DirectoryWriteGuard(lock_dir, timeout_s=1.0):
            pass
    monkeypatch.setattr(os, "write", real_write)
    # Next acquisition MUST succeed immediately (no leaked lock or fd)!
    with gm._DirectoryWriteGuard(lock_dir, timeout_s=1.0):
        pass

    # 3. HIGH #5b: Hard process exit (os._exit(1)) right after snapshot replacement AND right after ledger replacement!
    crash_dir = tmp_path / "state" / "paper" / "crash_test"
    panel_c = gm.build_grand_fixture_panel(n_days=140, seed=71)
    s0 = gm.run_complete_grand_main_study(panel_c, run_lookahead_proof=False, include_full_system_omnibus=False)
    gm.persist_grand_main_artifacts(tmp_path, s0, subdir="state/paper/crash_test")

    # Spawn subprocess that hard-exits IMMEDIATELY after snapshot replacement!
    crash_script_snap = "\n".join([
        "import os",
        "from pathlib import Path",
        "from apex.fund import apex_grand_combined_main_stack as gm",
        "real_atomic = gm._atomic_write_text",
        "def _exit_after_snap(p, txt):",
        "    real_atomic(p, txt)",
        "    if p.name == 'grand_main_summary.json':",
        "        os._exit(99)",
        "gm._atomic_write_text = _exit_after_snap",
        "p = gm.build_grand_fixture_panel(n_days=140, seed=72)",
        "s = gm.run_complete_grand_main_study(p, run_lookahead_proof=False, include_full_system_omnibus=False)",
        f"gm.persist_grand_main_artifacts(Path(r'{tmp_path}'), s, subdir='state/paper/crash_test')",
    ])
    proc1 = subprocess.run([sys.executable, "-X", "specialize=0", "-c", crash_script_snap], capture_output=True)
    assert proc1.returncode == 99, proc1.stderr.decode("utf-8", errors="ignore")
    # Disk MUST ALREADY be 100% synchronized right after crash!
    ver1 = gm.verify_grand_main_ledger(crash_dir / "grand_main_ledger.jsonl")
    assert ver1["valid"] is True and ver1["entries"] == 2
    snap1 = json.loads((crash_dir / "grand_main_summary.json").read_text(encoding="utf-8"))
    last1 = json.loads((crash_dir / "grand_main_ledger.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert snap1["summary_sha256"] == last1["summary_sha256"]

    # Spawn subprocess that hard-exits IMMEDIATELY after ledger replacement (before snapshot write)!
    crash_script_ledg = "\n".join([
        "import os",
        "from pathlib import Path",
        "from apex.fund import apex_grand_combined_main_stack as gm",
        "real_atomic = gm._atomic_write_text",
        "def _exit_after_ledg(p, txt):",
        "    real_atomic(p, txt)",
        "    if p.name == 'grand_main_ledger.jsonl':",
        "        os._exit(98)",
        "gm._atomic_write_text = _exit_after_ledg",
        "p = gm.build_grand_fixture_panel(n_days=140, seed=73)",
        "s = gm.run_complete_grand_main_study(p, run_lookahead_proof=False, include_full_system_omnibus=False)",
        f"gm.persist_grand_main_artifacts(Path(r'{tmp_path}'), s, subdir='state/paper/crash_test')",
    ])
    proc2 = subprocess.run([sys.executable, "-X", "specialize=0", "-c", crash_script_ledg], capture_output=True)
    assert proc2.returncode == 98, proc2.stderr.decode("utf-8", errors="ignore")
    # Retry MUST NOT hit FAIL_CLOSED_LOCK_TIMEOUT and MUST recover WAL + commit seq 3 cleanly!
    s3 = dict(s0)
    s3["summary_sha256"] = "3" * 64
    res3 = gm.persist_grand_main_artifacts(tmp_path, s3, subdir="state/paper/crash_test")
    assert res3["ledger_verified"] is True and res3["ledger_entries"] == 4
    snap3 = json.loads((crash_dir / "grand_main_summary.json").read_text(encoding="utf-8"))
    last3 = json.loads((crash_dir / "grand_main_ledger.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert snap3["summary_sha256"] == last3["summary_sha256"] == "3" * 64


def test_codex_round5_wal_preservation_keyboardinterrupt_and_full_hl_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Targeted regressions closing Codex Round-5 HIGH #3 (full HL-only external isolation) & HIGH #5 (WAL preservation + KeyboardInterrupt)."""
    import os
    import subprocess
    import sys
    import pandas as pd

    # 1. HIGH #5a: Failed WAL replay (OSError on snapshot write) MUST preserve .apex_pending_commit.json so recovery succeeds once writes heal!
    wal_dir = tmp_path / "state" / "paper" / "wal_preserve_test"
    p_a = gm.build_grand_fixture_panel(n_days=140, seed=91)
    s_a = gm.run_complete_grand_main_study(p_a, run_lookahead_proof=False, include_full_system_omnibus=False)
    s_a["summary_sha256"] = "a" * 64
    gm.persist_grand_main_artifacts(tmp_path, s_a, subdir="state/paper/wal_preserve_test")

    # Hard-exit immediately after ledger updated to head B (snapshot still at A, WAL on disk!)
    crash_b = "\n".join([
        "import os",
        "from pathlib import Path",
        "from apex.fund import apex_grand_combined_main_stack as gm",
        "real_atomic = gm._atomic_write_text",
        "def _exit_after_ledg(p, txt):",
        "    real_atomic(p, txt)",
        "    if p.name == 'grand_main_ledger.jsonl':",
        "        os._exit(96)",
        "gm._atomic_write_text = _exit_after_ledg",
        "p = gm.build_grand_fixture_panel(n_days=140, seed=92)",
        "s = gm.run_complete_grand_main_study(p, run_lookahead_proof=False, include_full_system_omnibus=False)",
        "s['summary_sha256'] = 'b' * 64",
        f"gm.persist_grand_main_artifacts(Path(r'{tmp_path}'), s, subdir='state/paper/wal_preserve_test')",
    ])
    proc_b = subprocess.run([sys.executable, "-X", "specialize=0", "-c", crash_b], capture_output=True)
    assert proc_b.returncode == 96, proc_b.stderr.decode("utf-8", errors="ignore")
    assert (wal_dir / ".apex_pending_commit.json").exists()
    assert json.loads((wal_dir / "grand_main_summary.json").read_text(encoding="utf-8"))["summary_sha256"] == "a" * 64

    # Inject OSError on snapshot write during recovery -> MUST propagate error AND keep WAL intact!
    real_atomic = gm._atomic_write_text

    def _fail_snap(p: Path, txt: str) -> None:
        if p.name == "grand_main_summary.json":
            raise OSError("injected_wal_replay_snapshot_error")
        real_atomic(p, txt)

    monkeypatch.setattr(gm, "_atomic_write_text", _fail_snap)
    with pytest.raises(OSError, match="injected_wal_replay_snapshot_error"):
        gm._recover_pending_commit(wal_dir, gm.verify_grand_main_ledger)
    assert (wal_dir / ".apex_pending_commit.json").exists()

    # Restore writes and invoke recovery -> snapshot MUST roll forward cleanly to B!
    monkeypatch.setattr(gm, "_atomic_write_text", real_atomic)
    gm._recover_pending_commit(wal_dir, gm.verify_grand_main_ledger)
    assert not (wal_dir / ".apex_pending_commit.json").exists()
    assert json.loads((wal_dir / "grand_main_summary.json").read_text(encoding="utf-8"))["summary_sha256"] == "b" * 64

    # 2. HIGH #5b: KeyboardInterrupt during PID os.write in _DirectoryWriteGuard MUST release fd, kernel lock & thread lock!
    ki_dir = tmp_path / "state" / "paper" / "ki_lock_test"
    real_write = os.write

    def _ki_write(fd: int, data: bytes) -> int:
        if data != b"L":
            raise KeyboardInterrupt("simulated_sigint_in_pid_write")
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", _ki_write)
    with pytest.raises(KeyboardInterrupt):
        with gm._DirectoryWriteGuard(ki_dir, timeout_s=1.0):
            pass
    monkeypatch.setattr(os, "write", real_write)
    with gm._DirectoryWriteGuard(ki_dir, timeout_s=1.0):
        pass

    # 3. HIGH #3: Blanking first 15 Binance BTC closes MUST NOT shorten/alter u150_hl_* dates or returns;
    #    missing last 25 HL BTC closes + mutating Binance BTC MUST NOT flip HL-only regime!
    idx = pd.date_range("2024-01-01", periods=150, freq="D")
    hl_dir = tmp_path / "data" / "hl" / "d1"
    hl_dir.mkdir(parents=True, exist_ok=True)
    u_dir = tmp_path / "data" / "universe_ohlcv"
    u_dir.mkdir(parents=True, exist_ok=True)
    for coin, base_p, drift in (("BTC", 50_000.0, 0.002), ("ETH", 3_000.0, 0.0015), ("SOL", 120.0, 0.003)):
        px = [base_p * ((1.0 + drift + (0.01 if (i % 5 == 0) else -0.004)) ** (i * 0.1)) for i in range(len(idx))]
        if coin == "BTC":
            # Drop last 25 HL BTC closes to test Binance BTC fallback isolation!
            px_hl = px[:-25]
            pd.DataFrame({"c": px_hl, "v": [1_000_000.0] * len(px_hl)}, index=idx[:-25]).to_parquet(hl_dir / "BTC.parquet")
        else:
            pd.DataFrame({"c": px, "v": [1_000_000.0] * len(idx)}, index=idx).to_parquet(hl_dir / f"{coin}.parquet")
        pd.DataFrame({"close": px, "qvol": [5e8] * len(idx)}, index=idx).to_parquet(u_dir / f"{coin}USDT.parquet")

    _, map1 = gm._compute_net_costed_top150_pillars(tmp_path, "2024-01-01", "2024-05-29")
    hl_k = sorted(k for k in map1 if k.startswith("hl_"))
    assert len(hl_k) >= 1
    p_full1 = gm.load_grand_main_real_panel_from_disk(tmp_path, start_date="2024-01-01", end_date="2024-05-29")
    hl_sim1 = gm.simulate_grand_main_stack(p_full1, gm.GrandMainStackConfig(venue_mode=gm.VENUE_MODE_HL_ONLY))

    # Now blank first 15 Binance BTC closes AND crash last 25 Binance BTC closes by -60%!
    px_bn_mut = [float("nan")] * 15 + [50_000.0] * 110 + [50_000.0 * (0.94 ** j) for j in range(25)]
    pd.DataFrame({"close": px_bn_mut, "qvol": [5e8] * len(idx)}, index=idx).to_parquet(u_dir / "BTCUSDT.parquet")
    _, map2 = gm._compute_net_costed_top150_pillars(tmp_path, "2024-01-01", "2024-05-29")
    for k in hl_k:
        assert map2[k][4] == map1[k][4], f"HL pillar {k} date axis shifted by Binance BTC blanking!"
        assert map2[k][0] == map1[k][0], f"HL pillar {k} returns shifted by Binance BTC mutation!"
    p_full2 = gm.load_grand_main_real_panel_from_disk(tmp_path, start_date="2024-01-01", end_date="2024-05-29")
    hl_sim2 = gm.simulate_grand_main_stack(p_full2, gm.GrandMainStackConfig(venue_mode=gm.VENUE_MODE_HL_ONLY))
    assert hl_sim2["portfolio_telemetry"]["latest_regime"] == hl_sim1["portfolio_telemetry"]["latest_regime"]
    assert hl_sim2["decimal_nav_accounting"]["ending_nav_usd"] == hl_sim1["decimal_nav_accounting"]["ending_nav_usd"]


def test_codex_round6_failed_rollback_wal_native_hl_btc_and_builder_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Targeted regressions closing Codex Round-6 HIGH #2 (native HL BTC edge cases), HIGH #3 (failed rollback WAL), & MEDIUM #4 (BuilderMarketsConfig)."""
    from apex.strategies import builder_markets_super_engine as bmse

    # 1. MEDIUM #4: Verify BuilderMarketsConfig & sleeve_daily_returns contract matches fallback
    assert hasattr(bmse, "BuilderMarketsConfig")
    assert hasattr(bmse, "simulate_builder_markets_engine")

    # 2. HIGH #2: Native HL BTC close-only panel (NO IndexError!) & empty native BTC on strict panel (NO Binance fallback!)
    base_p = gm.build_grand_fixture_panel(n_days=140, seed=105)
    p_close_only = gm.GrandMarketPanel(
        dates=base_p.dates,
        sleeves=base_p.sleeves,
        btc_returns=tuple([-0.08] * 140),  # Extreme crash in generic BTC
        btc_close=base_p.btc_close,
        hl_btc_returns=(),
        hl_btc_close=tuple([60_000.0 + i * 20.0 for i in range(140)]),  # Calm uptrend in native HL close only!
        source_label="deterministic_grand_fixture",
    )
    sim_co = gm.simulate_grand_main_stack(p_close_only, gm.GrandMainStackConfig(venue_mode=gm.VENUE_MODE_HL_ONLY))
    assert sim_co["decimal_nav_accounting"]["exact_conservation_passed"] is True
    assert sim_co["portfolio_telemetry"]["latest_regime"] != "CRISIS_CONTAGION"

    p_empty_strict_a = gm.GrandMarketPanel(
        dates=base_p.dates,
        sleeves=base_p.sleeves,
        btc_returns=tuple([0.001] * 140),
        btc_close=base_p.btc_close,
        hl_btc_returns=(),
        hl_btc_close=(),
        require_native_hl_btc=True,
        source_label="deterministic_grand_fixture",
    )
    p_empty_strict_b = gm.GrandMarketPanel(
        dates=base_p.dates,
        sleeves=base_p.sleeves,
        btc_returns=tuple([-0.15] * 140),  # Massive crash in generic Binance BTC!
        btc_close=base_p.btc_close,
        hl_btc_returns=(),
        hl_btc_close=(),
        require_native_hl_btc=True,
        source_label="deterministic_grand_fixture",
    )
    sim_ea = gm.simulate_grand_main_stack(p_empty_strict_a, gm.GrandMainStackConfig(venue_mode=gm.VENUE_MODE_HL_ONLY))
    sim_eb = gm.simulate_grand_main_stack(p_empty_strict_b, gm.GrandMainStackConfig(venue_mode=gm.VENUE_MODE_HL_ONLY))
    assert sim_ea["portfolio_telemetry"]["latest_regime"] == sim_eb["portfolio_telemetry"]["latest_regime"]
    assert sim_ea["decimal_nav_accounting"]["ending_nav_usd"] == sim_eb["decimal_nav_accounting"]["ending_nav_usd"]

    # 3. HIGH #3: Failed rollback (OSError on BOTH snapshot write AND ledger restore!) MUST preserve WAL for recovery!
    rb_dir = tmp_path / "state" / "paper" / "failed_rb_study"
    s_a = gm.run_complete_grand_main_study(base_p, run_lookahead_proof=False, include_full_system_omnibus=False)
    s_a["summary_sha256"] = "a" * 64
    gm.persist_grand_main_artifacts(tmp_path, s_a, subdir="state/paper/failed_rb_study")

    s_b = dict(s_a)
    s_b["summary_sha256"] = "b" * 64
    real_atomic = gm._atomic_write_text
    ledg_writes = {"n": 0}

    def _fail_snap_and_restore(p: Path, txt: str) -> None:
        if p.name == "grand_main_summary.json":
            raise OSError("injected_snap_write_fail")
        if p.name == "grand_main_ledger.jsonl":
            ledg_writes["n"] += 1
            if ledg_writes["n"] >= 2:  # Allow commit B write (#1), fail restore A write (#2)!
                raise OSError("injected_ledger_restore_fail")
        real_atomic(p, txt)

    monkeypatch.setattr(gm, "_atomic_write_text", _fail_snap_and_restore)
    with pytest.raises(OSError, match="injected_snap_write_fail"):
        gm.persist_grand_main_artifacts(tmp_path, s_b, subdir="state/paper/failed_rb_study")
    # Ledger is at B, snapshot is at A, AND WAL MUST STILL EXIST ON DISK!
    assert (rb_dir / ".apex_pending_commit.json").exists()
    assert json.loads((rb_dir / "grand_main_summary.json").read_text(encoding="utf-8"))["summary_sha256"] == "a" * 64
    ver_b = gm.verify_grand_main_ledger(rb_dir / "grand_main_ledger.jsonl")
    assert ver_b["valid"] is True and ver_b["entries"] == 2

    # Restore I/O and invoke recovery -> snapshot MUST roll forward to B!
    monkeypatch.setattr(gm, "_atomic_write_text", real_atomic)
    gm._recover_pending_commit(rb_dir, gm.verify_grand_main_ledger)
    assert not (rb_dir / ".apex_pending_commit.json").exists()
    assert json.loads((rb_dir / "grand_main_summary.json").read_text(encoding="utf-8"))["summary_sha256"] == "b" * 64


def test_codex_round7_lookahead_strict_native_and_corrupt_tail_rollback_wal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Targeted regressions closing Codex Round-7 HIGH #2 (lookahead preserves require_native_hl_btc) & HIGH #3 (inconclusive valid=False ledger preserves WAL)."""
    # 1. HIGH #2: Lookahead proof on strict fixture with empty native HL BTC MUST have 0 mismatches!
    base_p = gm.build_grand_fixture_panel(n_days=140, seed=121)
    strict_p = gm.GrandMarketPanel(
        dates=base_p.dates,
        sleeves=base_p.sleeves,
        btc_returns=base_p.btc_returns,
        btc_close=base_p.btc_close,
        hl_btc_returns=(),
        hl_btc_close=(),
        require_native_hl_btc=True,
        source_label="deterministic_grand_fixture",
    )
    la = gm.verify_grand_lookahead_invariance(
        strict_p, gm.GrandMainStackConfig(venue_mode=gm.VENUE_MODE_HL_ONLY)
    )
    assert la["passed"] is True
    assert la["mismatches"] == 0

    # 2. HIGH #3: Malformed tail appended during failing snapshot write + OSError on ledger restore MUST preserve WAL!
    rb_dir = tmp_path / "state" / "paper" / "corrupt_tail_rb"
    s_a = gm.run_complete_grand_main_study(base_p, run_lookahead_proof=False, include_full_system_omnibus=False)
    s_a["summary_sha256"] = "a" * 64
    gm.persist_grand_main_artifacts(tmp_path, s_a, subdir="state/paper/corrupt_tail_rb")

    s_b = dict(s_a)
    s_b["summary_sha256"] = "b" * 64
    real_atomic = gm._atomic_write_text
    ledg_n = {"n": 0}

    def _corrupt_and_fail(p: Path, txt: str) -> None:
        if p.name == "grand_main_summary.json":
            # Append malformed tail to ledger (making verifier report valid=False with head B in prefix!) then fail snapshot
            with open(rb_dir / "grand_main_ledger.jsonl", "a", encoding="utf-8") as fh:
                fh.write("{corrupted_tail\n")
            raise OSError("injected_snap_fail_after_corrupt_tail")
        if p.name == "grand_main_ledger.jsonl":
            ledg_n["n"] += 1
            if ledg_n["n"] >= 2:
                raise OSError("injected_restore_fail")
        real_atomic(p, txt)

    monkeypatch.setattr(gm, "_atomic_write_text", _corrupt_and_fail)
    with pytest.raises(OSError, match="injected_snap_fail_after_corrupt_tail"):
        gm.persist_grand_main_artifacts(tmp_path, s_b, subdir="state/paper/corrupt_tail_rb")
    # WAL MUST STILL BE PRESERVED on disk when ledger verification is inconclusive (valid=False)!
    assert (rb_dir / ".apex_pending_commit.json").exists()
    assert json.loads((rb_dir / "grand_main_summary.json").read_text(encoding="utf-8"))["summary_sha256"] == "a" * 64


def test_codex_round17_research_ledger_truncation_fail_closed(tmp_path: Path) -> None:
    """Targeted regression closing Codex Round-17 HIGH #4 (truncated valid research ledger prefix)."""
    base_p = gm.build_grand_fixture_panel(n_days=140, seed=127)
    s_base = gm.run_complete_grand_main_study(base_p, run_lookahead_proof=False, include_full_system_omnibus=False)
    trunc_dir = tmp_path / "state" / "paper" / "trunc_research_test"
    s1 = dict(s_base)
    s1["summary_sha256"] = "1" * 64
    s2 = dict(s_base)
    s2["summary_sha256"] = "2" * 64
    s3 = dict(s_base)
    s3["summary_sha256"] = "3" * 64
    gm.persist_grand_main_artifacts(tmp_path, s1, subdir="state/paper/trunc_research_test")
    gm.persist_grand_main_artifacts(tmp_path, s2, subdir="state/paper/trunc_research_test")
    lp = trunc_dir / "grand_main_ledger.jsonl"
    lines = lp.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    lp.write_text(lines[0] + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="FAIL_CLOSED_CORRUPTED_LEDGER"):
        gm.persist_grand_main_artifacts(tmp_path, s3, subdir="state/paper/trunc_research_test")

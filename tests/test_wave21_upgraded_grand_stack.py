"""Wave 21 Upgraded Grand Main Stack + Total-System 12-Pillar & Flashloan/MEV Suite Tests.

Offline, deterministic institutional verification suite covering all 6 Wave 21 upgrades:
  1. Zombie-Carry Fix: consecutive missing/`None` bars > `max_closed_carry_days` (default 4)
     force-exit to 0.0 immediately, pay explicit sleeve + venue exit crossing friction,
     free standalone venue collateral floors, and maintain $0.00 Decimal NAV conservation.
  2. Real-Data HL Native Winners (`hl_native_pm_hype_hedge` + `hl_native_carry_unlock_netted`)
     and `data/etf_live/` + `data/live_multi_venue/` overlays: strict closed-bar enforcement,
     zero Binance contamination in HL-Only mode, zero synthesis when files are absent.
  3. Causal Hysteresis Admission Gate + 5d/8% Rebalance Cadence/Deadband: eliminates 90d
     gate whipsaw while preserving 0-mismatch bit-for-bit `prefix_sha256` lookahead invariance
     and ZERO-deadband immediate exits on structural breakdown or drawdown ratchets.
  4. Analytical `l2mm_post_only_maker_rebate_harvest` cap (`max_sleeve_vol_scale <= 1.5`,
     exact rational Fraction weight `<= 0.08 * max_allowed_gross` on every bar).
  5. Python 3.13 `builder_markets_super_engine._match_split_ratio` opcode-safe lookup table.
  6. Strictly Provenance-Separated `total_system_12pillar_suite` (144.73% Wave 15 MAX_PROP_50V,
     86.39% DYNAMIC_RATCHET_TOTAL, all 5 profiles, 12 pillars) and `flashloan_mev_suite`
     (all 6 vectors, 8/8 pre-flight safety gates, `APPROVED_FOR_PRIVATE_SIM`) inside
     `build_grand_main_summary()`, with strict RFC-8259 JSON (`allow_nan=False`) and
     AST pure-stdlib top-level verification.
"""
from __future__ import annotations

import ast
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
import json
from pathlib import Path
import random

import pandas as pd
import pytest

from apex.fund import apex_grand_combined_main_stack as GM
from apex.strategies import builder_markets_super_engine as BMSE
from apex.trials import REGISTRY_TRIALS


# ---------------------------------------------------------------------------
# 1. Constitutional Safety, Version & AST Pure-Stdlib Guard
# ---------------------------------------------------------------------------
def test_wave21_constitutional_constants_and_ast_stdlib_purity() -> None:
    assert GM.ENGINE_VERSION == "21.0.0"
    assert GM.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert GM.LIVE_ORDER_CAPABLE is False
    assert GM.FEE_SCHEDULE_VERIFIED is False
    assert GM.ADVISORY_ONLY is True
    assert GM.FIRM_REGISTRY_TRIALS == REGISTRY_TRIALS

    src = Path(GM.__file__).read_text(encoding="utf-8")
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

    panel = GM.build_grand_fixture_panel(n_days=140, seed=21)
    with pytest.raises(PermissionError):
        GM.build_grand_main_summary(panel, live=True)


# ---------------------------------------------------------------------------
# 2. Bug #1 Fix: Zombie-Carry Force-Exit After max_closed_carry_days
# ---------------------------------------------------------------------------
def test_wave21_zombie_carry_force_exits_after_max_closed_carry_days() -> None:
    """Frozen feed must carry for <= 4 days (weekend/holiday) and FORCE-EXIT to 0.0 on day 5+ with friction."""
    n = 150
    d0 = date(2025, 1, 1)
    dates = tuple((d0 + timedelta(days=i)).isoformat() for i in range(n))
    freeze_start = 105  # Active through bar 104, then frozen None forever from bar 105..149

    frozen_rets = tuple(
        None if i >= freeze_start else (0.0045 if (i % 3 != 0) else 0.0010)
        for i in range(n)
    )
    healthy_rets = tuple(0.0025 if (i % 2 == 0) else 0.0005 for i in range(n))

    sl_frozen = GM.GrandSleeveSeries(
        sleeve_id="frozen_feed_sleeve",
        label="Frozen Feed Sleeve",
        engine_id="test_frozen",
        wave_cohort="LIVE_CORE",
        pillar="SPOT_BASIS_DELIST_NOTICES",
        hl_only_eligible=False,
        daily_returns=frozen_rets,
        est_daily_turnover_cost_bp=4.0,
        venue_split=(("binance_cex", 1.0),),
    )
    sl_healthy = GM.GrandSleeveSeries(
        sleeve_id="healthy_peer_sleeve",
        label="Healthy Peer Sleeve",
        engine_id="test_healthy",
        wave_cohort="LIVE_CORE",
        pillar="LIVE_CORE_EARLY_NOV",
        hl_only_eligible=True,
        daily_returns=healthy_rets,
        est_daily_turnover_cost_bp=1.5,
        venue_split=(("hyperliquid_perp", 1.0),),
    )
    panel = GM.GrandMarketPanel(
        dates=dates,
        sleeves=(sl_frozen, sl_healthy),
        btc_returns=tuple(0.001 for _ in range(n)),
        source_label="deterministic_grand_fixture",
    )
    cfg = GM.GrandMainStackConfig(
        profile="DYNAMIC_RATCHET",
        venue_mode=GM.VENUE_MODE_SEPARATE,
        max_closed_carry_days=4,
        warmup_days=60,
        use_svi_put_hedge=False,
    )
    sim = GM.simulate_grand_main_stack(panel, cfg)

    # Exact $0.00 Decimal NAV conservation holds even with forced stale-exit crossing friction!
    assert sim["decimal_nav_accounting"]["exact_conservation_passed"] is True
    assert sim["decimal_nav_accounting"]["conservation_residual_usd"] == "0.00"
    assert sim["portfolio_telemetry"]["forced_stale_exits"] == 1
    assert sim["portfolio_telemetry"]["unresolved_mark_bars"] == 1

    rec_by_date = {r["d"]: r for r in sim["_prefix_records"]}
    # Active before freeze
    assert rec_by_date[dates[freeze_start - 1]]["w"].get("frozen_feed_sleeve", 0.0) > 0.0
    # Carried during short missing streak (days 1..4 of missing = indices freeze_start .. freeze_start + 3)
    for k in range(4):
        assert rec_by_date[dates[freeze_start + k]]["w"].get("frozen_feed_sleeve", 0.0) > 0.0
    # Day 5 of missing (streak == 5 > max_closed_carry_days=4) and ALL subsequent days: ZERO weight (no zombie carry!)
    for idx in range(freeze_start + 4, n - 1):
        assert rec_by_date[dates[idx]]["w"].get("frozen_feed_sleeve", 0.0) == 0.0

    # Verify extra sleeve exit friction was actually charged vs a zero-cost_mult run
    sim_zero_cost = GM.simulate_grand_main_stack(
        panel,
        GM.GrandMainStackConfig(
            profile="DYNAMIC_RATCHET",
            venue_mode=GM.VENUE_MODE_SEPARATE,
            max_closed_carry_days=4,
            warmup_days=60,
            use_svi_put_hedge=False,
            cost_mult=0.0,
        ),
    )
    assert Decimal(sim["decimal_nav_accounting"]["rebal_cost_usd"]) > Decimal(
        sim_zero_cost["decimal_nav_accounting"]["rebal_cost_usd"]
    )
    assert Decimal(sim_zero_cost["decimal_nav_accounting"]["rebal_cost_usd"]) == Decimal("0.00")


# ---------------------------------------------------------------------------
# 3. Bug #3 Fix: Causal Hysteresis Anti-Whipsaw + Bit-for-Bit Lookahead Proof
# ---------------------------------------------------------------------------
def test_wave21_causal_hysteresis_eliminates_whipsaw_and_preserves_lookahead() -> None:
    """A positive-SR sleeve with a brief 2-week dip stays active under hysteresis, while structural breakdown exits immediately."""
    n = 260
    d0 = date(2025, 1, 1)
    dates = tuple((d0 + timedelta(days=i)).isoformat() for i in range(n))
    rng = random.Random(2121)

    # Sleeve A: strong positive edge with a brief 14-day mild drawdown at bars 135..148 (normal mean reversion)
    dip_rets = []
    for i in range(n):
        if 135 <= i < 149:
            dip_rets.append(-0.0035 if i % 2 == 0 else -0.0010)
        else:
            dip_rets.append(round(0.0022 + rng.gauss(0.0, 0.0065), 6))

    # Sleeve B: positive early then genuine structural collapse from bar 150 onward
    collapse_rets = []
    for i in range(n):
        if i < 150:
            collapse_rets.append(round(0.0025 + rng.gauss(0.0, 0.0055), 6))
        else:
            collapse_rets.append(-0.0085 if i % 2 == 0 else -0.0055)

    sl_dip = GM.GrandSleeveSeries(
        sleeve_id="brief_dip_positive_sr",
        label="Brief Dip Positive SR",
        engine_id="test_dip",
        wave_cohort="WAVE6_7",
        pillar="WAVE6_7_QUANT_ALPHA",
        hl_only_eligible=True,
        daily_returns=tuple(dip_rets),
    )
    sl_collapse = GM.GrandSleeveSeries(
        sleeve_id="structural_breakdown_sleeve",
        label="Structural Breakdown Sleeve",
        engine_id="test_collapse",
        wave_cohort="WAVE6_7",
        pillar="MT5_MACRO_FX_GOLD",
        hl_only_eligible=True,
        daily_returns=tuple(collapse_rets),
    )
    panel = GM.GrandMarketPanel(
        dates=dates,
        sleeves=(sl_dip, sl_collapse),
        btc_returns=tuple(round(rng.gauss(0.0004, 0.018), 6) for _ in range(n)),
        source_label="deterministic_grand_fixture",
    )

    cfg_hyst = GM.GrandMainStackConfig(
        profile="DYNAMIC_RATCHET",
        venue_mode=GM.VENUE_MODE_HL_ONLY,
        use_hysteresis_gate=True,
        rebal_cadence_days=5,
        rebal_deadband=0.08,
        use_svi_put_hedge=False,
    )
    sim_h = GM.simulate_grand_main_stack(panel, cfg_hyst)
    rec_by_d = {r["d"]: r for r in sim_h["_prefix_records"]}

    # Brief dip sleeve stays active through the mild 2-week dip (zero whipsaw!)
    dip_active_days = sum(1 for i in range(135, 149) if rec_by_d[dates[i]]["w"].get("brief_dip_positive_sr", 0.0) > 0.0)
    assert dip_active_days >= 12

    # Structural breakdown sleeve gets quarantined to 0.0 cleanly once breakdown hits
    assert rec_by_d[dates[n - 2]]["w"].get("structural_breakdown_sleeve", 0.0) == 0.0

    # Bit-for-bit prefix_sha256 lookahead invariance MUST hold with hysteresis ON!
    la = GM.verify_grand_lookahead_invariance(panel, cfg_hyst, cutoff_idx=165, seed=909)
    assert la["passed"] is True
    assert la["mismatches"] == 0
    assert la["base_prefix_sha256_16"] == la["mutated_prefix_sha256_16"]


# ---------------------------------------------------------------------------
# 4. Bug #4 Fix: Analytical l2mm_post_only_maker_rebate_harvest Hard Cap
# ---------------------------------------------------------------------------
def test_wave21_analytical_l2mm_capped_strictly_at_8pct_and_1_5x_vol_scale() -> None:
    """Analytical daily-bar l2mm sleeve cannot hog > 8% of max_allowed_gross even with ultra-low vol and huge SR."""
    panel = GM.build_grand_fixture_panel(n_days=240, seed=42)
    # Replace l2mm with ultra-low-vol, super-high-Sharpe analytical returns to try to trigger risk-budget hogging
    upgraded_sleeves = []
    for sl in panel.sleeves:
        if sl.sleeve_id == "l2mm_post_only_maker_rebate_harvest":
            ultra_smooth = tuple(0.00055 if (i % 5 != 0) else 0.00030 for i in range(len(panel.dates)))
            upgraded_sleeves.append(
                GM.GrandSleeveSeries(
                    **{**sl.__dict__, "daily_returns": ultra_smooth, "max_sleeve_vol_scale": 5.0}
                )
            )
        else:
            upgraded_sleeves.append(sl)
    p_l2 = GM.GrandMarketPanel(
        dates=panel.dates,
        sleeves=tuple(upgraded_sleeves),
        btc_returns=panel.btc_returns,
        btc_close=panel.btc_close,
        source_label="deterministic_grand_fixture",
    )
    cfg = GM.GrandMainStackConfig(profile="DYNAMIC_RATCHET", venue_mode=GM.VENUE_MODE_SEPARATE)
    sim = GM.simulate_grand_main_stack(p_l2, cfg)

    vspec = GM.VENUE_SPECS[cfg.venue_mode]
    prof = GM.GRAND_PROFILES[cfg.profile]
    mpg = float(vspec["margin_rate_per_gross"]) * float(vspec["margin_offset_mult"])
    max_g = min(float(prof["max_gross_leverage"]), float(vspec["max_margin_util"]) / mpg)
    hard_l2_cap = Fraction(str(cfg.max_analytical_l2mm_weight)) * Fraction(str(max_g))

    for rec in sim["_prefix_records"]:
        w_l2 = rec["w"].get("l2mm_post_only_maker_rebate_harvest", 0.0)
        assert Fraction(str(w_l2)) <= hard_l2_cap + Fraction(1, 10**6), (
            f"Analytical l2mm breached 8% cap on {rec['d']}: {w_l2} > {float(hard_l2_cap)}"
        )
    assert sim["decimal_nav_accounting"]["exact_conservation_passed"] is True
    assert sim["portfolio_telemetry"]["max_standalone_venue_margin_util"] <= 0.80 + 1e-9


# ---------------------------------------------------------------------------
# 5. Bug #2 Fix: Real-Data HL Winners + data/etf_live & data/live_multi_venue Overlays
# ---------------------------------------------------------------------------
def test_wave21_hl_native_hype_hedge_carry_unlock_and_etf_live_overlays(tmp_path: Path) -> None:
    """Verify hl_native_pm_hype_hedge, hl_native_carry_unlock_netted, and etf_live/live_multi_venue overlays."""
    base = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    n_days = 100
    dates = tuple((base + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(n_days))

    # 1. Missing files MUST skip cleanly with warnings (NEVER synthesize!)
    unclosed_empty = [False]
    res_empty, warns_empty = GM._load_live_core_early_nov_sleeves(
        tmp_path,
        dates,
        now_ts=datetime(2026, 4, 15, 0, 0, tzinfo=timezone.utc).timestamp(),
        unclosed_flag=unclosed_empty,
    )
    sids_empty = {r[0] for r in res_empty}
    assert "hl_native_pm_hype_hedge" not in sids_empty
    assert "hl_native_carry_unlock_netted" not in sids_empty
    assert any("hl_native_pm_hype_hedge" in w for w in warns_empty)
    assert any("hl_native_carry_unlock_netted" in w for w in warns_empty)
    assert unclosed_empty[0] is False

    # 2. Populate realistic on-disk HL D1, HL live funding, unlocks, etf + etf_live + live_multi_venue
    hl_d1 = tmp_path / "data" / "hl" / "d1"
    hl_live_f = tmp_path / "data" / "hl" / "live" / "funding"
    unlocks_dir = tmp_path / "data" / "unlocks"
    etf_dir = tmp_path / "data" / "etf"
    etf_live_dir = tmp_path / "data" / "etf_live"
    lmv_etf_dir = tmp_path / "data" / "live_multi_venue" / "etf"
    for d in (hl_d1, hl_live_f, unlocks_dir, etf_dir, etf_live_dir, lmv_etf_dir):
        d.mkdir(parents=True, exist_ok=True)

    coins = ["BTC", "ETH", "SOL", "HYPE", "ARB", "OP", "SUI", "AVAX"]
    d_idx = pd.date_range("2026-01-01", periods=n_days, freq="D")
    u_idx = pd.date_range("2026-01-01", periods=n_days + 50, freq="D")
    rng = random.Random(2102)
    for c_i, coin in enumerate(coins):
        px = 100.0 + c_i * 25.0
        o_l, h_l, l_l, c_l, v_l = [], [], [], [], []
        for i in range(n_days):
            step = 1.0 + (0.003 if (c_i % 2 == 0) else -0.001) + rng.gauss(0.0, 0.012)
            # Trigger a +30% intraday HYPE rally on day 55 to exercise forced resize guard!
            px = max(1.0, px * step)
            hi = px * (1.30 if (coin == "HYPE" and i == 55) else 1.015)
            lo = px * 0.985
            o_l.append(px * 0.998)
            h_l.append(hi)
            l_l.append(lo)
            c_l.append(px)
            v_l.append(2_000_000.0 / max(1.0, px))
        pd.DataFrame({"o": o_l, "h": h_l, "l": l_l, "c": c_l, "v": v_l}, index=d_idx).to_parquet(
            hl_d1 / f"{coin}.parquet"
        )
        # Hourly HL funding (12%..28% ann on HYPE, cross-sectional spread across coins)
        hr_idx = pd.date_range("2026-01-01 00:00:00", periods=n_days * 24, freq="h")
        base_hr_rate = 0.000030 if coin == "HYPE" else (0.000010 * (c_i - 3))
        pd.DataFrame({"rate": [base_hr_rate] * len(hr_idx)}, index=hr_idx).to_parquet(
            hl_live_f / f"{coin}.parquet"
        )
        # Public unlock schedule with differentiated 30d cliff unlocks
        unlk = [1_000_000.0 * (1.0 + (0.15 if (c_i % 3 == 0 and k >= 60) else 0.002 * k)) for k in range(len(u_idx))]
        pd.DataFrame({"unlocked": unlk}, index=u_idx).to_parquet(unlocks_dir / f"{coin}.parquet")

    # ETF base ends at day 70; etf_live extends to day 90; live_multi_venue extends to day 99!
    for sym, drift in (("SPY", 0.001), ("QQQ", 0.0015), ("UUP", -0.0005), ("GLD", 0.0008), ("TLT", 0.0002)):
        rows_all = []
        p_e = 100.0
        for i in range(n_days):
            p_e *= 1.0 + drift + (0.003 if i % 4 == 0 else -0.001)
            rows_all.append({"time": dates[i], "close": f"{p_e:.4f}"})
        pd.DataFrame(rows_all[:70]).to_csv(etf_dir / f"{sym}_D1.csv", index=False)
        if sym != "UUP":
            pd.DataFrame(rows_all[50:90]).to_csv(etf_live_dir / f"{sym}_D1.csv", index=False)
        pd.DataFrame(rows_all[85:]).to_csv(lmv_etf_dir / f"{sym}_D1.csv", index=False)

    closed_now = datetime(2026, 4, 15, 0, 0, tzinfo=timezone.utc).timestamp()
    unclosed_ok = [False]
    res_ok, warns_ok = GM._load_live_core_early_nov_sleeves(
        tmp_path,
        dates,
        now_ts=closed_now,
        unclosed_flag=unclosed_ok,
    )
    by_sid = {r[0]: r for r in res_ok}
    assert unclosed_ok[0] is False, f"unexpected unclosed flag; warns={warns_ok}"

    # Verify hl_native_pm_hype_hedge
    assert "hl_native_pm_hype_hedge" in by_sid
    hype_row = by_sid["hl_native_pm_hype_hedge"]
    assert hype_row[3] is True  # hl_only_eligible
    assert hype_row[6] is True  # is_carry_funding_sleeve
    assert len(hype_row) == 8 and len(hype_row[4]) == len(hype_row[5]) == len(hype_row[7]) >= 80
    # Positive HYPE funding should deliver net positive carry return over 100 days
    assert sum(hype_row[5]) > 0.0
    assert sum(hype_row[7]) > 0.0

    # Verify hl_native_carry_unlock_netted
    assert "hl_native_carry_unlock_netted" in by_sid
    cu_row = by_sid["hl_native_carry_unlock_netted"]
    assert cu_row[3] is True  # hl_only_eligible
    assert cu_row[6] is True  # is_carry_funding_sleeve
    assert len(cu_row) == 8 and len(cu_row[4]) == len(cu_row[5]) == len(cu_row[7]) >= 40

    # Verify data/etf_live + data/live_multi_venue extended core_macro_etf_spillover cleanly to final date
    assert "core_macro_etf_spillover" in by_sid
    macro_row = by_sid["core_macro_etf_spillover"]
    assert macro_row[3] is False  # external ETF data -> never hl_only_eligible
    assert macro_row[4][-1] == dates[-1]

    # Unclosed future timestamp in live_multi_venue ETF MUST fail closed (unclosed_flag[0] == True)
    unclosed_early = [False]
    GM._load_live_core_early_nov_sleeves(
        tmp_path,
        dates,
        now_ts=datetime(2026, 4, 5, 12, 0, tzinfo=timezone.utc).timestamp(),
        unclosed_flag=unclosed_early,
    )
    assert unclosed_early[0] is True


# ---------------------------------------------------------------------------
# 6. Bug #5 Fix: Python 3.13 builder_markets_super_engine._match_split_ratio Safety
# ---------------------------------------------------------------------------
def test_wave21_builder_markets_split_ratio_python313_opcode_safety() -> None:
    """Verify precomputed _SPLIT_RATIO_LOOKUP matches canonical splits cleanly over repeated hot-loop calls."""
    assert hasattr(BMSE, "_SPLIT_RATIO_LOOKUP")
    assert len(BMSE._SPLIT_RATIO_LOOKUP) == len(BMSE.COMMON_SPLIT_RATIOS)
    for _ in range(500):
        assert BMSE._match_split_ratio(0.25, 0.09) == "4:1"
        assert BMSE._match_split_ratio(0.50, 0.09) == "2:1"
        assert BMSE._match_split_ratio(10.0, 0.09) == "1:10"
        assert BMSE._match_split_ratio(1.0, 0.09) is None
        assert BMSE._match_split_ratio(float("nan"), 0.09) is None


# ---------------------------------------------------------------------------
# 7. Bug #6 Fix: Provenance-Separated Total-System 12-Pillar + Flashloan/MEV Suites
# ---------------------------------------------------------------------------
def test_wave21_total_system_12pillar_and_flashloan_mev_suites_in_summary() -> None:
    """Verify build_grand_main_summary attaches both offline suites with strict provenance and RFC-8259 JSON."""
    panel = GM.build_grand_fixture_panel(n_days=220, seed=2121)
    summary = GM.build_grand_main_summary(
        panel,
        starting_capital_usd=Decimal("200000.00"),
        run_lookahead_proof=False,
        include_full_system_omnibus=False,
    )

    # Strict RFC-8259 JSON check (rejects NaN/Inf and normalizes -0.0)
    raw_json = GM.dumps_strict_json(summary)
    parsed = json.loads(raw_json)
    assert parsed["engine_version"] == "21.0.0"
    assert parsed["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert parsed["live_order_capable"] is False

    # A. Total-System 12-Pillar Suite (Wave 15 144.73% MAX_PROP_50V + 86.39% DYNAMIC_RATCHET_TOTAL)
    ts12 = parsed["total_system_12pillar_suite"]
    assert ts12["provenance_tier"] == "OFFLINE_CALIBRATED_12PILLAR_MODEL"
    assert ts12["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert ts12["live_order_capable"] is False
    assert ts12["is_live_data"] is False
    assert ts12["live_claims"] is False
    assert ts12["starting_capital_usd"] == "200000.00"

    expected_profiles = {"LP_10V", "BALANCED_20V", "DYNAMIC_RATCHET_TOTAL", "PROP_35V", "MAX_PROP_50V"}
    assert set(ts12["profiles"].keys()) == expected_profiles
    assert len(ts12["pillars"]) == 12

    mp50 = ts12["flagship_max_prop_50v"]
    assert mp50["cagr_pct"] == pytest.approx(144.73, abs=0.05)
    assert mp50["sharpe"] == pytest.approx(2.92, abs=0.02)
    assert mp50["max_drawdown_pct"] == pytest.approx(17.58, abs=0.05)
    assert Decimal(mp50["yr1_nav_usd"]) > Decimal("200000.00")
    assert Decimal(mp50["yr2_nav_usd"]) > Decimal(mp50["yr1_nav_usd"])
    assert Decimal(mp50["yr3_projected_nav_usd"]) > Decimal(mp50["yr2_nav_usd"])
    assert mp50["avg_enb"] >= 7.0
    assert mp50["avg_gross_leverage"] > 1.0
    assert mp50["all_7_crises_survived"] is True

    dyn = ts12["flagship_dynamic_ratchet"]
    assert dyn["cagr_pct"] == pytest.approx(86.39, abs=0.05)
    assert dyn["all_7_crises_survived"] is True

    # B. 6-Vector Flashloans & Atomic MEV Suite + 8-Gate Safety Verifier
    fl = parsed["flashloan_mev_suite"]
    assert fl["provenance_tier"] == "DRY_RUN_PLAN_ONLY_FLASHLOAN_MEV"
    assert fl["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert fl["live_order_capable"] is False
    assert fl["is_live_data"] is False
    assert fl["live_claims"] is False
    assert fl["vectors_count"] == 6
    assert len(fl["vectors"]) == 6
    for vec in fl["vectors"]:
        assert vec["vector_id"].startswith("V")
        assert isinstance(vec["gross_profit_usd"], (int, float))
        assert isinstance(vec["expected_net_profit_usd"], (int, float))
        assert isinstance(vec["prerequisites"], list) and len(vec["prerequisites"]) >= 2
    assert fl["safety_gates_total"] == 8
    assert fl["safety_gates_passed"] == 8
    assert fl["verdict"] == "APPROVED_FOR_PRIVATE_SIM"

    # Cryptographic summary integrity check passes with both new suites included
    ok_int, err_int = GM.verify_grand_summary_integrity(parsed)
    assert ok_int is True, err_int

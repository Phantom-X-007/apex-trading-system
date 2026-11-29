"""Synthetic-fixture verification suite for Wave 28-C (`apex/master_fund_compound_study.py`).

100% offline, zero `data/` dependency (runs cleanly on fresh Ubuntu CI).
Proves:
  1. Pure Lane A safety boundaries (`PAPER_SHADOW_ONLY`, `LIVE_ORDER_CAPABLE=False`, zero `apex.live`).
  2. Fail-closed exact `Decimal` validation (rejects float/bool/NaN/Inf/bad OHLC/bad weights).
  3. Exact `Decimal` math across Carry caps, ATR(20), MA200, gap-adjusted stops, H7 basis/funding
     & cap-pin wait guard, Weekend Fade leg return & causal stress filters, and 75/25 blending.
  4. `prefix_sha256` causality invariance (mutating future bars changes ZERO earlier outputs across
     Studies 1, 2, and 3, including mutating cutoff Sunday's own Monday exit bar).
  5. Exact `1x` vs `2x` cost monotonicity & paired A/B conservation.
  6. Exact CSCV PBO & firm-trial DSR (`apex.trials.REGISTRY_TRIALS`).
  7. Viewer-safe `apex.master_fund_ab.v1` schema, deterministic `snapshot_sha256`, and honest
     unsoftened `PASS`/`FAIL` verdicts.
"""
from __future__ import annotations

import ast
import json
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Dict, List, Tuple

import pytest

from apex import master_fund_compound_study as mcs
from apex.trials import REGISTRY_TRIALS

D = Decimal
ROOT = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------- synthetic fixture builders
def _make_synthetic_crypto_panel(n_days: int = 96) -> mcs.CryptoCompoundPanel:
    """Deterministic 9-coin synthetic panel with clear Binance carry signal, intraday wicks, & H7 spikes."""
    start_d = date(2025, 9, 1)
    dates = tuple((start_d + timedelta(days=i)).isoformat() for i in range(n_days))
    coins = ("BTC", "ETH", "SOL", "XRP", "DOGE", "AVAX", "LINK", "ARB", "OP")

    hl_ohlc: Dict[str, Dict[str, mcs.DailyOHLC]] = {c: {} for c in coins}
    hl_fund: Dict[str, Dict[str, Decimal]] = {c: {} for c in coins}
    bn_fund: Dict[str, Dict[str, Decimal]] = {c: {} for c in coins}
    bn_closes: Dict[str, Dict[str, Decimal]] = {c: {} for c in coins}
    hl_peak: Dict[str, Dict[str, Decimal]] = {c: {} for c in coins}
    hl_pin: Dict[str, Dict[str, bool]] = {c: {} for c in coins}
    btc_closes: Dict[str, Decimal] = {}

    px: Dict[str, Decimal] = {
        "BTC": D("60000"),
        "ETH": D("3000"),
        "SOL": D("150"),
        "XRP": D("1.2"),
        "DOGE": D("0.18"),
        "AVAX": D("30"),
        "LINK": D("16"),
        "ARB": D("0.90"),
        "OP": D("1.80"),
    }
    # Coins 0..2: negative BN funding (long carry), steady positive drift
    # Coins 6..8: crowded positive BN funding (short carry), negative drift + high HL funding earned by shorts
    # HL funding is intentionally noisier so Binance rank clearly dominates HL rank
    for i, d in enumerate(dates):
        in_stress = 55 <= i <= 65
        for ci, c in enumerate(coins):
            p0 = px[c]
            if ci <= 2:
                drift = D("0.0040") if not in_stress else D("-0.0060")
                bn_r = D("-0.0008")
                hl_r = D("-0.0005") if (i % 3 != 0) else D("0.0004")
            elif ci >= 6:
                drift = D("-0.0035") if not in_stress else D("-0.0110")
                bn_r = D("0.0012")
                hl_r = D("0.0014") if (i % 4 != 0) else D("-0.0002")
            else:
                drift = D("0.0005") if (i % 2 == 0) else D("-0.0004")
                bn_r = D("0.0001")
                hl_r = D("0.0001")

            # Add deterministic oscillation
            osc = D("0.0025") if ((i + ci) % 2 == 0) else D("-0.0020")
            ret = drift + osc
            p1 = (p0 * (D("1") + ret)).quantize(D("0.0001"))

            # Inject routine 11% intraday whipsaw wicks on alts (triggers legacy 10% stop, survives 4x ATR)
            if ci >= 2 and i % 11 == 0 and not in_stress:
                lo = (min(p0, p1) * D("0.885")).quantize(D("0.0001"))
                hi = (max(p0, p1) * D("1.115")).quantize(D("0.0001"))
            else:
                lo = (min(p0, p1) * D("0.985")).quantize(D("0.0001"))
                hi = (max(p0, p1) * D("1.015")).quantize(D("0.0001"))

            hl_ohlc[c][d] = mcs.DailyOHLC(open=p0, high=hi, low=lo, close=p1)
            # Small realistic cross-venue basis oscillation on SOL/LINK during H7 spike days
            bn_px = p1
            pk_h = D("0.0001")
            pin_acc = False
            if c == "LINK" and i in (36, 37, 38):
                # Extreme HL funding dislocation releasing profitably over days 37..39
                hl_r = D("0.0025") if i == 36 else (D("0.0018") if i == 37 else D("0.0002"))
                bn_r = D("0.0002")
                pk_h = D("0.0007") if i == 36 else D("0.0003")
                bn_px = (p1 * D("0.9960")).quantize(D("0.0001")) if i == 36 else p1
            elif c == "ARB" and i == 42:
                # Cap-pin accelerating bar -> H7 must WAIT, not enter
                hl_r = D("0.0050")
                bn_r = D("0.0001")
                pk_h = D("0.0050")
                pin_acc = True

            hl_fund[c][d] = hl_r
            bn_fund[c][d] = bn_r
            bn_closes[c][d] = bn_px
            hl_peak[c][d] = pk_h
            hl_pin[c][d] = pin_acc
            px[c] = p1
        btc_closes[d] = px["BTC"]

    return mcs.CryptoCompoundPanel(
        dates=dates,
        coins=coins,
        hl_ohlc=hl_ohlc,
        hl_funding=hl_fund,
        binance_funding=bn_fund,
        binance_closes=bn_closes,
        btc_closes=btc_closes,
        hl_hourly_peak_abs=hl_peak,
        hl_cap_pin_accelerating=hl_pin,
    )


def _utc_ms(d: date, hour: int = 0) -> int:
    return int(datetime(d.year, d.month, d.day, hour, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)


def _make_synthetic_xyz_panel(n_weeks: int = 12) -> mcs.XyzWeekendPanel:
    """Deterministic `xyz:` synthetic panel spanning 12 weekends (8 normal reversion + 2 cascade/shock blowups)."""
    # Start daily data 25 days before first Sunday so 30d/10d rolling windows are warm
    first_sun = date(2025, 10, 5)
    d_start = first_sun - timedelta(days=25)
    last_mon = first_sun + timedelta(days=7 * (n_weeks - 1) + 2)
    n_days = (last_mon - d_start).days + 1
    daily_dates = tuple((d_start + timedelta(days=i)).isoformat() for i in range(n_days))

    xyz_markets = ("xyz:SP500", "xyz:XYZ100", "xyz:NVDA", "xyz:AAPL", "xyz:TSLA", "xyz:GOLD")
    all_markets = xyz_markets
    daily_close: Dict[str, Dict[str, Decimal]] = {m: {} for m in all_markets}
    daily_usd: Dict[str, Dict[str, Decimal]] = {m: {} for m in all_markets}
    h4_close: Dict[str, Dict[int, Decimal]] = {m: {} for m in xyz_markets}
    hourly_fund: Dict[str, Dict[int, Decimal]] = {m: {} for m in xyz_markets}
    growth_mode = {m: True for m in all_markets}

    for mi, m in enumerate(all_markets):
        base_px = D("100") + D(mi * 25)
        p = base_px
        # Give xyz:TSLA higher daily vol (~2.1%) so a +5.6% move has z ~ 2.6 (< 4.0) and hits cascade gate cleanly
        amp = D("0.021") if m == "xyz:TSLA" else D("0.011")
        for i, d in enumerate(daily_dates):
            step = amp if ((i + mi) % 2 == 0) else -(amp - D("0.001"))
            p = (p * (D("1") + step)).quantize(D("0.0001"))
            daily_close[m][d] = p
            daily_usd[m][d] = D("5000000") + D(mi * 1000000)

    # Populate 4h bars and hourly funding for each weekend
    for wk in range(n_weeks):
        sun = first_sun + timedelta(days=7 * wk)
        sun0 = _utc_ms(sun, 0)
        ref_ms = sun0 - 28 * mcs._HOUR_MS
        late_ms = sun0 + 8 * mcs._HOUR_MS
        ent_ms = sun0 + 16 * mcs._HOUR_MS
        exit_ms = sun0 + 24 * mcs._HOUR_MS
        confirm_ms = exit_ms + 8 * mcs._HOUR_MS

        is_mild_loss = (wk == 1)     # Normal non-shock -0.6% fade loss so both books have positive finite MaxDD
        is_macro_shock = (wk == 3)   # Broad synchronized -4.5% crash that CONTINUES another -6% Monday!
        is_vol_outlier = (wk == 5)   # xyz:AAPL jumps +6.5% slowly (z > 5.0 -> vol_outlier gate)
        is_cascade_leg = (wk == 7)   # xyz:TSLA accelerates +4.5% in final 8h (z < 4.0 -> cascade gate)

        for mi, m in enumerate(xyz_markets):
            p_ref = D("100")
            if is_mild_loss:
                up = ((wk + mi) % 2 == 0)
                if up:
                    p_late = D("101.8")
                    p_ent = D("102.0")
                    p_exit = D("102.6")
                else:
                    p_late = D("98.2")
                    p_ent = D("98.0")
                    p_exit = D("97.4")
            elif is_macro_shock:
                # All 6 markets drop -4.5% over weekend -> Monday crashes another -6% (hurts unfiltered fade!)
                p_late = D("97.0")
                p_ent = D("95.5")
                p_exit = D("89.8")
            elif is_vol_outlier and m == "xyz:AAPL":
                p_late = D("105.5")
                p_ent = D("106.5")
                p_exit = D("110.0")
            elif is_cascade_leg and m == "xyz:TSLA":
                # Accelerating upward cascade: +1% early, +4.5% in final 8h -> continues up +5% Monday
                p_late = D("101.0")
                p_ent = D("105.6")
                p_exit = D("110.9")
            else:
                # Healthy weekend overreaction (+2.2% or -2.2%) that mean-reverts ~1.4% by Monday open
                up = ((wk + mi) % 2 == 0)
                if up:
                    p_late = D("102.0")
                    p_ent = D("102.2")
                    p_exit = D("100.7")
                else:
                    p_late = D("98.0")
                    p_ent = D("97.8")
                    p_exit = D("99.3")

            h4_close[m][ref_ms] = p_ref
            h4_close[m][late_ms] = p_late
            h4_close[m][ent_ms] = p_ent
            h4_close[m][exit_ms] = p_exit
            h4_close[m][confirm_ms] = p_exit

            # Normal small hourly funding except funding-stress test on xyz:GOLD in week 9
            for h_off in range(-20, 30):
                ts_h = sun0 + h_off * mcs._HOUR_MS
                rate = D("0.00001")
                if wk == 9 and m == "xyz:GOLD" and 17 <= h_off <= 20:
                    rate = D("0.0008")  # >= 5 bp/h extreme funding stress before entry
                hourly_fund[m][ts_h] = rate

    return mcs.XyzWeekendPanel(
        daily_dates=daily_dates,
        all_markets=all_markets,
        xyz_markets=xyz_markets,
        daily_close=daily_close,
        daily_usd_vol=daily_usd,
        h4_close=h4_close,
        hourly_funding=hourly_fund,
        growth_mode=growth_mode,
    )


# --------------------------------------------------------------------------- 1. Safety & Lane A tests
def test_safety_flags_and_zero_live_imports():
    assert mcs.PAPER_SHADOW_ONLY is True
    assert mcs.LIVE_ORDER_CAPABLE is False
    assert mcs.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert mcs.SCHEMA == "apex.master_fund_ab.v1"

    src = (ROOT / "apex" / "master_fund_compound_study.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported: List[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported.append(node.module)

    forbidden_prefixes = ("apex.live", "eth_account", "web3", "ccxt", "requests", "urllib", "socket", "subprocess")
    for mod in imported:
        assert not mod.startswith(forbidden_prefixes), f"Forbidden import detected: {mod}"
    assert "apex.trials" in imported


# --------------------------------------------------------------------------- 2. Fail-closed Decimal validation
def test_fail_closed_decimal_validation():
    with pytest.raises(mcs.CompoundStudyValidationError):
        mcs._require_decimal(0.15, "raw_float")
    with pytest.raises(mcs.CompoundStudyValidationError):
        mcs._require_decimal(True, "bool_val")
    with pytest.raises(mcs.CompoundStudyValidationError):
        mcs._require_decimal(D("NaN"), "nan_val")
    with pytest.raises(mcs.CompoundStudyValidationError):
        mcs._require_decimal(D("sNaN"), "snan_val")
    with pytest.raises(mcs.CompoundStudyValidationError):
        mcs._require_decimal(D("Infinity"), "inf_val")
    with pytest.raises(mcs.CompoundStudyValidationError):
        mcs.DailyOHLC(open=D("100"), high=D("95"), low=D("90"), close=D("98"))  # high < open
    with pytest.raises(mcs.CompoundStudyValidationError):
        mcs.DailyOHLC(open=D("100"), high=D("105"), low=D("102"), close=D("103"))  # low > open
    with pytest.raises(mcs.CompoundStudyValidationError):
        mcs.DailyOHLC(open=D("0"), high=D("10"), low=D("0"), close=D("5"))  # zero price
    with pytest.raises(mcs.CompoundStudyValidationError):
        mcs._blend_daily_returns(["2025-01-01"], {}, {}, w_crypto=D("0.70"), w_fade=D("0.25"))


# --------------------------------------------------------------------------- 3. Exact Decimal unit math
def test_exact_stop_fill_and_throttle_mechanics():
    bar_gap_down = mcs.DailyOHLC(open=D("85"), high=D("92"), low=D("82"), close=D("90"))
    # Long 10% stop with -15% overnight gap open -> fills at gap open -15% (never mid/trigger -10%!)
    fill_l = mcs.evaluate_stop_fill(D("0.10"), D("100"), bar_gap_down, D("0.10"))
    assert fill_l == D("-0.15")

    # Intraday stop without gap -> fills exactly at -0.10
    bar_intra = mcs.DailyOHLC(open=D("99"), high=D("101"), low=D("88"), close=D("98"))
    assert mcs.evaluate_stop_fill(D("0.10"), D("100"), bar_intra, D("0.10")) == D("-0.10")

    # Short 10% stop with +14% gap up -> fills at +0.14
    bar_gap_up = mcs.DailyOHLC(open=D("114"), high=D("118"), low=D("110"), close=D("112"))
    assert mcs.evaluate_stop_fill(D("-0.10"), D("100"), bar_gap_up, D("0.10")) == D("0.14")

    # Throttle regimes
    m_calm, b_calm = mcs.compute_throttle_multiplier(
        throttle_mode="REGIME_GATE", equity_dd=D("0.08"), btc_close=D("100"), btc_ma200=D("90"), box_stress_bp=D("35")
    )
    assert m_calm == D("1.00") and b_calm is False

    # Missing box_stress fails closed to 0.50x
    m_miss, b_miss = mcs.compute_throttle_multiplier(
        throttle_mode="REGIME_GATE", equity_dd=D("0"), btc_close=D("100"), btc_ma200=D("90"), box_stress_bp=None
    )
    assert m_miss == D("0.50") and b_miss is True

    # Dual trigger -> 0.25x crisis
    m_cris, b_cris = mcs.compute_throttle_multiplier(
        throttle_mode="REGIME_GATE", equity_dd=D("0"), btc_close=D("80"), btc_ma200=D("90"), box_stress_bp=D("110")
    )
    assert m_cris == D("0.25") and b_cris is True

    # Legacy DD throttle at 10% dd -> 1 - 0.10 / 0.25 = 0.60
    m_leg, b_leg = mcs.compute_throttle_multiplier(
        throttle_mode="LEGACY_DD", equity_dd=D("0.10"), btc_close=D("100"), btc_ma200=D("90"), box_stress_bp=D("35")
    )
    assert m_leg == D("0.60") and b_leg is True


def test_exact_carry_caps_and_h7_accounting():
    cfg = mcs.CarryConfig()
    w = mcs.enforce_carry_caps(
        {"BTC": D("0.30"), "SOL": D("0.40"), "AVAX": D("0.40"), "DOGE": D("-0.20"), "LINK": D("-0.20")},
        cfg,
    )
    assert max(abs(v) for v in w.values()) <= cfg.max_coin_weight + mcs.CAP_TOL
    assert sum(abs(v) for v in w.values()) <= cfg.max_gross + mcs.CAP_TOL
    assert abs(sum(w.values(), D("0"))) <= cfg.max_dollar_net + mcs.CAP_TOL
    alt_net = sum((v for c, v in w.items() if c not in mcs.MAJORS_FOR_ALT_NET), D("0"))
    assert abs(alt_net) <= cfg.max_alt_net + mcs.CAP_TOL

    # Hand-crafted 3-day H7 basis convergence & cap-pin guard verification
    dates = ("2026-01-01", "2026-01-02", "2026-01-03", "2026-01-04")
    btc_c = {d: D("50000") for d in dates}
    # Day 1: ARB pinned/accelerating -> blocked; SOL has 20 bp/day HL-BN spread -> enter short HL / long BN (-0.05)
    # Day 2: SOL HL drops 1% while BN flat (basis converges +1% for short HL!) + HL-BN funding = +0.0020 earned; spread stays 0.0005 -> hold
    # Day 3: spread drops to 0.0001 (< 0.0003 exit) -> exit flat
    panel = mcs.CryptoCompoundPanel(
        dates=dates,
        coins=("ARB", "SOL"),
        hl_ohlc={
            "ARB": {d: mcs.DailyOHLC(D("1"), D("1.02"), D("0.98"), D("1")) for d in dates},
            "SOL": {
                "2026-01-01": mcs.DailyOHLC(D("100"), D("101"), D("99"), D("100")),
                "2026-01-02": mcs.DailyOHLC(D("100"), D("100"), D("98"), D("99")),
                "2026-01-03": mcs.DailyOHLC(D("99"), D("99.5"), D("98.5"), D("99")),
                "2026-01-04": mcs.DailyOHLC(D("99"), D("99.5"), D("98.5"), D("99")),
            },
        },
        hl_funding={
            "ARB": {d: D("0.0050") for d in dates},
            "SOL": {"2026-01-01": D("0.0022"), "2026-01-02": D("0.0007"), "2026-01-03": D("0.0001"), "2026-01-04": D("0")},
        },
        binance_funding={
            "ARB": {d: D("0.0001") for d in dates},
            "SOL": {"2026-01-01": D("0.0002"), "2026-01-02": D("0.0002"), "2026-01-03": D("0"), "2026-01-04": D("0")},
        },
        binance_closes={
            "ARB": {d: D("1") for d in dates},
            "SOL": {"2026-01-01": D("100"), "2026-01-02": D("100"), "2026-01-03": D("100"), "2026-01-04": D("100")},
        },
        btc_closes=btc_c,
        hl_hourly_peak_abs={"ARB": {d: D("0.005") for d in dates}, "SOL": {d: D("0.0001") for d in dates}},
        hl_cap_pin_accelerating={"ARB": {d: True for d in dates}, "SOL": {d: False for d in dates}},
    )
    res = mcs.simulate_h7_basis_overlay(panel, throttle_mult_by_date={d: D("1") for d in dates}, cost_multiplier=D("1"))
    assert res["n_entries"] == 1
    assert res["n_cap_pin_blocks"] == 4
    # Day 1 entry fee: 0.05 * (4.5 + 5.0 + 4.0) / 10000 = 0.05 * 13.5 / 10000 = 0.0000675
    assert res["daily_returns"]["2026-01-01"] == D("-0.0000675")
    # Day 2: basis PnL = -0.05 * (-0.01 - 0) = +0.0005; funding PnL = -(-0.05) * (0.0007 - 0.0002) = +0.000025; no rebal
    assert res["daily_returns"]["2026-01-02"] == D("0.000525")
    # Day 3: basis 0, funding +0.05*0.0001 = +0.000005, exit fee -0.0000675 => -0.0000625
    assert res["daily_returns"]["2026-01-03"] == D("-0.0000625")


# --------------------------------------------------------------------------- 4. Study 2 filter & causality
def test_weekend_fade_filter_blocks_shock_cascade_and_funding_stress():
    xyz = _make_synthetic_xyz_panel(n_weeks=12)
    s2 = mcs.run_study_2_weekend_fade(xyz)
    flt = s2["books"]["FILTERED_WEEKEND_FADE_1X"]
    unf = s2["books"]["UNFILTERED_WEEKEND_FADE_1X"]

    assert flt["drop_counts"]["macro_shock_skip_weekends"] >= 1
    assert flt["drop_counts"]["vol_outlier"] >= 1
    assert flt["drop_counts"]["cascade_accelerating"] >= 1
    assert flt["drop_counts"]["funding_stress"] >= 1
    # Filtering protected worst weekend tail loss and raised Calmar on this synthetic panel!
    assert D(flt["full"]["worst_weekend_pct"]) > D(unf["full"]["worst_weekend_pct"])
    assert D(flt["full"]["calmar"]) > D(unf["full"]["calmar"])
    assert s2["causality_proof"]["ok"] is True
    assert s2["causality_proof"]["prefix_identical"] is True
    assert s2["causality_proof"]["full_changed"] is True


# --------------------------------------------------------------------------- 5. Causality, conservation, monotonicity, schema
def test_full_ab_report_causality_conservation_monotonicity_and_viewer_safe_schema():
    crypto = _make_synthetic_crypto_panel(n_days=96)
    xyz = _make_synthetic_xyz_panel(n_weeks=12)

    rep1 = mcs.build_master_fund_ab_report(crypto, xyz, atr_window=10, btc_ma_window=20)
    rep2 = mcs.build_master_fund_ab_report(crypto, xyz, atr_window=10, btc_ma_window=20)

    # Exact determinism
    assert rep1["snapshot_sha256"] == rep2["snapshot_sha256"]
    assert rep1["snapshot_sha256"] == mcs.compute_snapshot_sha256(rep1)

    # Schema & safety markers
    assert rep1["schema"] == "apex.master_fund_ab.v1"
    assert rep1["paper_shadow_only"] is True
    assert rep1["live_order_capable"] is False
    assert rep1["viewer_safe"] is True
    assert rep1["registry_trials"] == REGISTRY_TRIALS

    # All 3 causality prefix_sha256 proofs strictly invariant
    cp = rep1["causality_proofs"]
    assert cp["all_causal_invariant"] is True
    assert cp["study_1_crypto"]["ok"] is True
    assert cp["study_2_weekend_fade"]["ok"] is True
    assert cp["study_3_meta_portfolio"]["ok"] is True

    # Strict paired return conservation (0.75 * crypto + 0.25 * fade == meta)
    s1 = mcs.run_study_1_fused_crypto(crypto, atr_window=10, btc_ma_window=20)
    s2 = mcs.run_study_2_weekend_fade(xyz)
    dates = s1["_series"]["full_dates"]
    blended = mcs._blend_daily_returns(
        dates,
        s1["_series"]["upgraded_1x"]["daily_returns"],
        s2["_series"]["filtered_1x"]["daily_returns"],
    )
    with localcontext(mcs._CALC_CTX):
        for d in dates:
            expected = (
                mcs.W_CRYPTO * s1["_series"]["upgraded_1x"]["daily_returns"][d]
                + mcs.W_FADE * s2["_series"]["filtered_1x"]["daily_returns"].get(d, D("0"))
            )
            assert blended[d] == expected

    # 1x vs 2x cost monotonicity on regime-throttled crypto carry, H7 solo, and weekend fade
    bn_1x = s1["arms"]["ABLATION_BN_CARRY_ATR4X_REGIME_1X"]["full"]
    bn_2x = s1["arms"]["ABLATION_BN_CARRY_ATR4X_REGIME_2X"]["full"]
    assert D(bn_2x["fee_drag_bps"]) >= D(bn_1x["fee_drag_bps"])
    assert D(bn_2x["final_equity"]) <= D(bn_1x["final_equity"])

    up_1x = rep1["study_3_master_fund_ab"]["upgraded_master_fund"]["full_1x"]
    up_2x = rep1["study_3_master_fund_ab"]["upgraded_master_fund"]["full_2x"]
    assert D(up_2x["fee_drag_bps"]) > D(up_1x["fee_drag_bps"])
    assert D(up_2x["final_equity"]) < D(up_1x["final_equity"])

    s2_1x = rep1["study_2_filtered_weekend_fade"]["books"]["FILTERED_WEEKEND_FADE_1X"]
    s2_2x = rep1["study_2_filtered_weekend_fade"]["books"]["FILTERED_WEEKEND_FADE_2X"]
    assert D(s2_2x["total_fee_drag_bps"]) == D("2") * D(s2_1x["total_fee_drag_bps"])
    assert D(s2_2x["full"]["total_return_pct"]) < D(s2_1x["full"]["total_return_pct"])

    # Equity curve downsampling bounds & endpoint preservation
    eq_series = rep1["study_3_master_fund_ab"]["equity_series"]
    assert 2 <= len(eq_series) <= 180
    assert eq_series[0]["date"] == rep1["splits"]["full_start"]
    assert eq_series[-1]["date"] == rep1["splits"]["full_end"]

    # CSCV PBO bounds
    pbo_info = rep1["study_3_master_fund_ab"]["cscv_pbo"]["full_1x"]
    assert pbo_info["n_configs"] == 8
    assert pbo_info["n_combinations"] > 0
    assert D("0") <= D(pbo_info["pbo"]) <= D("1")

    # Honest bar verdicts integrity
    verdicts = rep1["study_3_master_fund_ab"]["verdicts"]
    assert len(verdicts["bars"]) == 10
    assert all(v in ("PASS", "FAIL") for v in verdicts["bars"].values())
    assert verdicts["bars_passed"] == sum(1 for v in verdicts["bars"].values() if v == "PASS")
    assert verdicts["overall_verdict"] == ("PASS" if verdicts["bars_passed"] == 10 else "FAIL")
    assert verdicts["owner_approval_required_for_live_edit"] is True

    # Viewer safety & strict RFC-8259 JSON (no NaN/Inf, no filesystem paths, no 0x hex addresses)
    raw_json = json.dumps(rep1, sort_keys=True, allow_nan=False)
    assert "C:\\" not in raw_json and "C:/" not in raw_json and "/Users/" not in raw_json
    assert not re.search(r"0x[0-9a-fA-F]{40}", raw_json)


def test_cscv_pbo_distinguishes_true_edge_from_noise():
    dates = [f"2025-01-{i:02d}" for i in range(1, 33)]
    # 1 clearly winning config vs 5 losing configs -> PBO must be 0.0000
    winning_cfg = {
        "winner": {d: D("0.010") if (idx % 3 != 0) else D("0.002") for idx, d in enumerate(dates)},
    }
    for j in range(5):
        winning_cfg[f"loser_{j}"] = {d: D("-0.008") if ((idx + j) % 2 == 0) else D("-0.002") for idx, d in enumerate(dates)}
    res_good = mcs.compute_cscv_pbo(dates, winning_cfg, max_splits=8)
    assert res_good["n_splits"] == 8
    assert res_good["n_combinations"] == 70
    assert D(res_good["pbo"]) == D("0.0000")

    # Anti-correlated regime-flipping overfit configs (positive in 1st half, negative in 2nd half & vice versa) -> high PBO
    overfit_cfg = {}
    for j in range(6):
        s_map = {}
        for idx, d in enumerate(dates):
            # Flip sign cleanly between alternating blocks so IS best loses OOS
            blk = idx // 4
            val = D("0.015") if ((blk + j) % 2 == 0) else D("-0.015")
            s_map[d] = val
        overfit_cfg[f"flip_{j}"] = s_map
    res_bad = mcs.compute_cscv_pbo(dates, overfit_cfg, max_splits=8)
    assert D(res_bad["pbo"]) >= D("0.5000")


def test_dsr_always_le_psr_and_uses_registry_trials():
    dates = [f"2025-02-{i:02d}" for i in range(1, 29)]
    rets = {d: D("0.006") if i % 3 != 0 else D("-0.002") for i, d in enumerate(dates)}
    m = mcs.compute_return_metrics(dates, rets)
    assert m["registry_trials"] == REGISTRY_TRIALS
    assert D(m["dsr"]) <= D(m["psr"])
    assert D(m["sharpe"]) > D("0")

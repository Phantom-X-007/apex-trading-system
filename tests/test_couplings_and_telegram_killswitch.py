"""Comprehensive offline test suite for Wave 23-D:
  - All 15 Master Strategy Cross-Desk Couplings (`apex/master_couplings_engine.py`)
  - Track F #1 `carry_sameday` Phase-A coverage gate & 25% shortfall tracker
  - Causal `prefix_sha256` lookahead-shuffling proof
  - Audit A9 Zero-Trust Phone/Telegram Kill-Switch Bot (`apex/telegram_killswitch_bot.py`)
"""
from __future__ import annotations

import ast
import json
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

import pytest

import apex.master_couplings_engine as mce
import apex.telegram_killswitch_bot as tg

D = Decimal
T0_MS = mce.SAMPLE_DECISION_TS_MS  # 2026-11-29T00:00:00Z
T0_S = 1_795_910_400
OWNER_CHAT = 900_123_456
ATTACKER_CHAT = 666_777_888
ROOT = Path(__file__).resolve().parents[1]


def _make_update(
    update_id: int,
    text: str,
    *,
    chat_id: Any = OWNER_CHAT,
    date_s: int = T0_S - 2,
    user_id: int | None = 111_222,
    kind: str = "message",
) -> dict[str, Any]:
    msg: dict[str, Any] = {"chat": {"id": chat_id}, "date": date_s, "text": text}
    if user_id is not None:
        msg["from"] = {"id": user_id}
    return {"update_id": update_id, kind: msg}


def _make_carry_day(
    day_idx: int,
    *,
    n_universe: int = 20,
    n_covered: int = 20,
    invert_order: bool = False,
    scored_bp: Decimal | None = D("100"),
    executed_bp: Decimal | None = D("92"),
    fill_delay_hours: Decimal | None = D("0.25"),
    missed_monday: bool = False,
    maker_frac: Decimal | None = D("0.85"),
    obs_ts_ms: int | None = None,
) -> mce.CarrySamedayDayRecord:
    month = 10 if day_idx < 31 else 11
    day_num = (day_idx + 1) if day_idx < 31 else (day_idx - 30)
    day_utc = f"2026-{month:02d}-{day_num:02d}"
    coins = tuple(f"COIN{i:02d}" for i in range(n_universe))
    pred: dict[str, Decimal] = {}
    sett: dict[str, Decimal] = {}
    for i, c in enumerate(coins):
        s_val = D(i + 1) * D("0.001")
        sett[c] = s_val
        if i < n_covered:
            p_val = (D(n_universe - i) * D("0.001")) if invert_order else (s_val + D("0.00001"))
            pred[c] = p_val
    return mce.CarrySamedayDayRecord(
        day_utc=day_utc,
        obs_ts_ms=(T0_MS - (35 - day_idx) * 86_400_000) if obs_ts_ms is None else obs_ts_ms,
        universe_coins=coins,
        predicted_7d_by_coin=pred,
        settled_7d_by_coin=sett,
        scored_return_bp=scored_bp,
        executed_return_bp=executed_bp,
        fill_delay_hours=fill_delay_hours,
        missed_monday=missed_monday,
        maker_fill_fraction=maker_frac,
    )


# ===========================================================================
# 1. Lane A Purity, Flags & Static AST Boundaries (6 tests)
# ===========================================================================
def test_01_couplings_module_lane_a_flags():
    assert mce.PAPER_SHADOW_ONLY is True
    assert mce.LIVE_ORDER_CAPABLE is False
    assert mce.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert mce.PROHIBITS_PRICE_PUSHING is True


def test_02_telegram_module_lane_a_flags_and_per_trade_default_off():
    assert tg.PAPER_SHADOW_ONLY is True
    assert tg.LIVE_ORDER_CAPABLE is False
    assert tg.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert tg.PER_TRADE_APPROVAL_DEFAULT is False


def test_03_all_15_coupling_ids_registered():
    assert len(mce.ALL_COUPLING_IDS) == 15
    assert len(set(mce.ALL_COUPLING_IDS)) == 15
    expected = (
        "C01_SHIELD_X_PERPS",
        "C02_ROC_RESET_X_CARRY",
        "C03_WHALE_X_ROC_RESET",
        "C04_TWAP_X_FADE_VETO",
        "C05_WEATHER_X_ENERGY_XYZ",
        "C06_DISTRESS_X_CARRY",
        "C07_SHIELD_M1_M3_CONFLUENCE",
        "C08_M2_INVERSE_FACTORY_BLACKLIST",
        "C09_RATE_X_CARRY",
        "C10_BOX_STRESS_X_ALL",
        "C11_O2_CASCADE_VETO_X_FADE",
        "C12_G2_X_M5_HIGH_CONVICTION_SHORT",
        "C13_S3_X_ROC_RESET",
        "C14_O1_X_MEME_COLLAPSE_LIQ",
        "C15_G1_X_S1_THERMAL_OVERNIGHT",
    )
    assert mce.ALL_COUPLING_IDS == expected


def test_04_zero_forbidden_live_or_signing_imports_in_both_modules():
    forbidden_roots = {
        "ccxt",
        "hyperliquid",
        "web3",
        "eth_account",
        "solana",
        "solders",
        "ecdsa",
        "keyring",
        "nacl",
        "mnemonic",
        "coincurve",
    }
    for rel in ("apex/master_couplings_engine.py", "apex/telegram_killswitch_bot.py"):
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("apex.live"), (rel, alias.name)
                    assert alias.name.split(".")[0] not in forbidden_roots, (rel, alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("apex.live"), (rel, node.module)
                assert node.module.split(".")[0] not in forbidden_roots, (rel, node.module)


def test_05_couplings_engine_has_no_wall_clock_or_network_imports():
    tree = ast.parse((ROOT / "apex/master_couplings_engine.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in {"urllib", "http", "socket", "requests", "time", "datetime"}
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in {"urllib", "http", "socket", "requests", "time", "datetime"}


def test_06_managed_halt_targets_cover_10_desks_and_11_zero_cap_bots():
    # Wave 44-B: meme_jito_bot joined (the supervisor's FLEET has always had 11); was pinned at 10 / 20.
    assert len(tg.APEX_DESKS) == 10
    assert len(tg.ZERO_CAP_BOTS) == 11
    assert len(tg.MANAGED_HALT_TARGETS) == 21


# ===========================================================================
# 2. All 15 Cross-Desk Couplings Individually (53 tests)
# ===========================================================================
# --- C01_SHIELD_X_PERPS ---
def test_07_c01_rot_triggers_hl_meme_perp_short():
    inp = mce.ShieldPerpsInput(
        symbol="KIMCHI",
        obs_ts_ms=T0_MS - 1_000,
        perp_listed_on_hl=True,
        shield_score=D("15"),
        top10_holder_pct=D("68"),
        cluster_share_pct=D("55"),
        fdv_to_real_liq=D("22"),
        whales_distributing=True,
        dev_to_cex_inflow_usd=D("500000"),
    )
    dec = mce.evaluate_c01_shield_x_perps(inp, decision_ts_ms=T0_MS)
    assert dec.active is True
    assert dec.direction == "SHORT"
    assert dec.action == "SHORT_HL_MEME_PERP"
    assert D("0.50") <= dec.size_multiplier <= D("1.00")
    assert "SHIELD_SCORE_ROT" in dec.reason_codes


def test_08_c01_clean_meme_no_action():
    inp = mce.ShieldPerpsInput(
        symbol="CLEAN",
        obs_ts_ms=T0_MS - 1_000,
        perp_listed_on_hl=True,
        shield_score=D("88"),
        top10_holder_pct=D("18"),
        cluster_share_pct=D("12"),
        fdv_to_real_liq=D("4"),
    )
    dec = mce.evaluate_c01_shield_x_perps(inp, decision_ts_ms=T0_MS)
    assert dec.active is False
    assert dec.direction == "FLAT"
    assert dec.size_multiplier == D("0")


def test_09_c01_not_perp_listed_no_action():
    inp = mce.ShieldPerpsInput(
        symbol="RUGONLY",
        obs_ts_ms=T0_MS - 1_000,
        perp_listed_on_hl=False,
        shield_score=D("5"),
        top10_holder_pct=D("85"),
        cluster_share_pct=D("80"),
        fdv_to_real_liq=D("40"),
    )
    dec = mce.evaluate_c01_shield_x_perps(inp, decision_ts_ms=T0_MS)
    assert dec.active is False
    assert dec.size_multiplier == D("0")
    assert "NOT_PERP_LISTED_ON_HL" in dec.reason_codes


def test_10_c01_crowded_negative_funding_haircuts_short_size():
    base = mce.ShieldPerpsInput(
        symbol="KIMCHI",
        obs_ts_ms=T0_MS - 1_000,
        perp_listed_on_hl=True,
        shield_score=D("15"),
        top10_holder_pct=D("68"),
        cluster_share_pct=D("55"),
        fdv_to_real_liq=D("22"),
        hl_funding_rate_hourly_bp=D("0"),
    )
    crowded = mce.ShieldPerpsInput(
        symbol="KIMCHI",
        obs_ts_ms=T0_MS - 1_000,
        perp_listed_on_hl=True,
        shield_score=D("15"),
        top10_holder_pct=D("68"),
        cluster_share_pct=D("55"),
        fdv_to_real_liq=D("22"),
        hl_funding_rate_hourly_bp=D("-40"),
    )
    d1 = mce.evaluate_c01_shield_x_perps(base, decision_ts_ms=T0_MS)
    d2 = mce.evaluate_c01_shield_x_perps(crowded, decision_ts_ms=T0_MS)
    assert d2.size_multiplier < d1.size_multiplier
    assert "CROWDED_SHORT_FUNDING_HAIRCUT" in d2.reason_codes


def test_11_c01_stale_telemetry_fails_closed():
    inp = mce.ShieldPerpsInput(
        symbol="KIMCHI",
        obs_ts_ms=T0_MS - 400_000,
        perp_listed_on_hl=True,
        shield_score=D("15"),
        top10_holder_pct=D("68"),
        cluster_share_pct=D("55"),
        fdv_to_real_liq=D("22"),
    )
    with pytest.raises(mce.CouplingValidationError) as exc:
        mce.evaluate_c01_shield_x_perps(inp, decision_ts_ms=T0_MS)
    assert exc.value.code == "STALE_TELEMETRY"


# --- C02_ROC_RESET_X_CARRY ---
def test_12_c02_uptrend_roc_reset_allows_full_carry_long():
    inp = mce.RocResetCarryInput(
        symbol="SOL",
        obs_ts_ms=T0_MS - 1_000,
        carry_side="LONG",
        close=D("200"),
        ma200=D("160"),
        ma200_slope=D("0.05"),
        roc50=D("0.01"),
        roc_peak_60d=D("0.20"),
    )
    dec = mce.evaluate_c02_roc_reset_x_carry(inp, decision_ts_ms=T0_MS)
    assert dec.active is True
    assert dec.veto is False
    assert dec.size_multiplier == D("1")
    assert dec.action == "ALLOW_CARRY_LONG_ROC_RESET"


def test_13_c02_uptrend_non_reset_allows_reduced_long():
    inp = mce.RocResetCarryInput(
        symbol="SOL",
        obs_ts_ms=T0_MS - 1_000,
        carry_side="LONG",
        close=D("200"),
        ma200=D("160"),
        ma200_slope=D("0.05"),
        roc50=D("0.18"),
        roc_peak_60d=D("0.20"),
    )
    dec = mce.evaluate_c02_roc_reset_x_carry(inp, decision_ts_ms=T0_MS)
    assert dec.veto is False
    assert dec.size_multiplier == D("0.75")
    assert dec.action == "ALLOW_CARRY_LONG_TREND_OK"


def test_14_c02_below_ma200_blocks_carry_long():
    inp = mce.RocResetCarryInput(
        symbol="FALLING",
        obs_ts_ms=T0_MS - 1_000,
        carry_side="LONG",
        close=D("85"),
        ma200=D("100"),
        ma200_slope=D("-0.02"),
        roc50=D("-0.12"),
        roc_peak_60d=D("0.05"),
    )
    dec = mce.evaluate_c02_roc_reset_x_carry(inp, decision_ts_ms=T0_MS)
    assert dec.veto is True
    assert dec.risk_reduction is True
    assert dec.size_multiplier == D("0")
    assert "CLOSE_BELOW_MA200" in dec.reason_codes


def test_15_c02_btc_regime_below_ma200_blocks_carry_long():
    inp = mce.RocResetCarryInput(
        symbol="SOL",
        obs_ts_ms=T0_MS - 1_000,
        carry_side="LONG",
        close=D("200"),
        ma200=D("160"),
        ma200_slope=D("0.05"),
        roc50=D("0.01"),
        roc_peak_60d=D("0.20"),
        btc_above_rising_ma200=False,
    )
    dec = mce.evaluate_c02_roc_reset_x_carry(inp, decision_ts_ms=T0_MS)
    assert dec.veto is True
    assert dec.size_multiplier == D("0")
    assert "BTC_REGIME_BELOW_RISING_MA200" in dec.reason_codes


def test_16_c02_short_carry_leg_exempt_from_long_trend_gate():
    inp = mce.RocResetCarryInput(
        symbol="FALLING",
        obs_ts_ms=T0_MS - 1_000,
        carry_side="SHORT",
        close=D("85"),
        ma200=D("100"),
        ma200_slope=D("-0.02"),
        roc50=D("-0.12"),
        roc_peak_60d=D("0.05"),
        btc_above_rising_ma200=False,
    )
    dec = mce.evaluate_c02_roc_reset_x_carry(inp, decision_ts_ms=T0_MS)
    assert dec.veto is False
    assert dec.direction == "SHORT"
    assert dec.size_multiplier == D("1")


# --- C03_WHALE_X_ROC_RESET ---
def test_17_c03_whale_confluence_allows_and_boosts_strong():
    normal = mce.WhaleRocResetInput(
        symbol="BTC",
        obs_ts_ms=T0_MS - 1_000,
        roc_reset_signal=True,
        vetted_wallet_count=5,
        net_whale_long_usd=D("3000000"),
        gross_whale_usd=D("10000000"),
    )
    strong = mce.WhaleRocResetInput(
        symbol="BTC",
        obs_ts_ms=T0_MS - 1_000,
        roc_reset_signal=True,
        vetted_wallet_count=5,
        net_whale_long_usd=D("6000000"),
        gross_whale_usd=D("10000000"),
    )
    d_norm = mce.evaluate_c03_whale_x_roc_reset(normal, decision_ts_ms=T0_MS)
    d_str = mce.evaluate_c03_whale_x_roc_reset(strong, decision_ts_ms=T0_MS)
    assert d_norm.size_multiplier == D("1")
    assert d_str.size_multiplier == D("1.25")


def test_18_c03_whales_net_short_vetoes_trend_entry():
    inp = mce.WhaleRocResetInput(
        symbol="BTC",
        obs_ts_ms=T0_MS - 1_000,
        roc_reset_signal=True,
        vetted_wallet_count=6,
        net_whale_long_usd=D("-2000000"),
        gross_whale_usd=D("10000000"),
    )
    dec = mce.evaluate_c03_whale_x_roc_reset(inp, decision_ts_ms=T0_MS)
    assert dec.veto is True
    assert dec.risk_reduction is True
    assert dec.size_multiplier == D("0")


def test_19_c03_stale_or_thin_whale_crowd_fails_closed():
    inp = mce.WhaleRocResetInput(
        symbol="BTC",
        obs_ts_ms=T0_MS - 1_000,
        roc_reset_signal=True,
        vetted_wallet_count=2,
        net_whale_long_usd=D("5000000"),
        gross_whale_usd=D("6000000"),
        stale_wallet_fraction=D("0.65"),
    )
    dec = mce.evaluate_c03_whale_x_roc_reset(inp, decision_ts_ms=T0_MS)
    assert dec.veto is True
    assert "INSUFFICIENT_VETTED_WALLETS" in dec.reason_codes
    assert "WHALE_CROWD_STALE_OVER_50PCT" in dec.reason_codes


def test_20_c03_inconsistent_whale_book_rejected():
    inp = mce.WhaleRocResetInput(
        symbol="BTC",
        obs_ts_ms=T0_MS - 1_000,
        roc_reset_signal=True,
        vetted_wallet_count=5,
        net_whale_long_usd=D("12000000"),
        gross_whale_usd=D("10000000"),
    )
    with pytest.raises(mce.CouplingValidationError) as exc:
        mce.evaluate_c03_whale_x_roc_reset(inp, decision_ts_ms=T0_MS)
    assert exc.value.code == "INCONSISTENT_WHALE_BOOK"


# --- C04_TWAP_X_FADE_VETO ---
def test_21_c04_opposing_buy_twap_hard_vetoes_short_fade():
    inp = mce.TwapFadeVetoInput(
        symbol="ETH",
        obs_ts_ms=T0_MS - 1_000,
        fade_direction="SHORT",
        twap_active=True,
        twap_direction="BUY",
        twap_remaining_notional_usd=D("500000"),
        twap_remaining_minutes=D("30"),
    )
    dec = mce.evaluate_c04_twap_x_fade_veto(inp, decision_ts_ms=T0_MS)
    assert dec.veto is True
    assert dec.risk_reduction is True
    assert dec.size_multiplier == D("0")
    assert dec.action == "VETO_FADE_WORKING_TWAP"


def test_22_c04_opposing_sell_twap_hard_vetoes_long_fade():
    inp = mce.TwapFadeVetoInput(
        symbol="ETH",
        obs_ts_ms=T0_MS - 1_000,
        fade_direction="LONG",
        twap_active=True,
        twap_direction="SELL",
        twap_remaining_notional_usd=D("250000"),
        twap_remaining_minutes=D("15"),
    )
    dec = mce.evaluate_c04_twap_x_fade_veto(inp, decision_ts_ms=T0_MS)
    assert dec.veto is True
    assert dec.size_multiplier == D("0")


def test_23_c04_aligned_twap_allows_fade():
    inp = mce.TwapFadeVetoInput(
        symbol="ETH",
        obs_ts_ms=T0_MS - 1_000,
        fade_direction="LONG",
        twap_active=True,
        twap_direction="BUY",
        twap_remaining_notional_usd=D("500000"),
        twap_remaining_minutes=D("30"),
    )
    dec = mce.evaluate_c04_twap_x_fade_veto(inp, decision_ts_ms=T0_MS)
    assert dec.veto is False
    assert dec.size_multiplier == D("1")
    assert dec.action == "ALLOW_FADE_TWAP_ALIGNED"


def test_24_c04_aborted_or_dust_twap_does_not_veto():
    aborted = mce.TwapFadeVetoInput(
        symbol="ETH",
        obs_ts_ms=T0_MS - 1_000,
        fade_direction="SHORT",
        twap_active=True,
        twap_direction="BUY",
        twap_remaining_notional_usd=D("500000"),
        twap_remaining_minutes=D("30"),
        twap_aborted=True,
    )
    dust = mce.TwapFadeVetoInput(
        symbol="ETH",
        obs_ts_ms=T0_MS - 1_000,
        fade_direction="SHORT",
        twap_active=True,
        twap_direction="BUY",
        twap_remaining_notional_usd=D("5000"),
        twap_remaining_minutes=D("30"),
    )
    assert mce.evaluate_c04_twap_x_fade_veto(aborted, decision_ts_ms=T0_MS).veto is False
    assert mce.evaluate_c04_twap_x_fade_veto(dust, decision_ts_ms=T0_MS).veto is False


# --- C05_WEATHER_X_ENERGY_XYZ ---
def test_25_c05_extreme_heat_and_cold_emit_xyz_energy_long_bias():
    heat = mce.WeatherEnergyInput(
        symbol="xyz:NG",
        obs_ts_ms=T0_MS - 1_000,
        weather_recorder_healthy=True,
        ensemble_anomaly_c=D("6.8"),
        ensemble_agreement_frac=D("0.85"),
    )
    cold = mce.WeatherEnergyInput(
        symbol="xyz:CL",
        obs_ts_ms=T0_MS - 1_000,
        weather_recorder_healthy=True,
        ensemble_anomaly_c=D("-7.2"),
        ensemble_agreement_frac=D("0.82"),
    )
    dh = mce.evaluate_c05_weather_x_energy_xyz(heat, decision_ts_ms=T0_MS)
    dc = mce.evaluate_c05_weather_x_energy_xyz(cold, decision_ts_ms=T0_MS)
    assert dh.active is True and dh.direction == "LONG" and "EXTREME_HEAT_CDD_ENERGY_BIAS" in dh.reason_codes
    assert dc.active is True and dc.direction == "LONG" and "EXTREME_COLD_HDD_ENERGY_BIAS" in dc.reason_codes


def test_26_c05_unhealthy_recorder_or_non_xyz_fails_closed():
    unhealthy = mce.WeatherEnergyInput(
        symbol="xyz:NG",
        obs_ts_ms=T0_MS - 1_000,
        weather_recorder_healthy=False,
        ensemble_anomaly_c=D("8.0"),
        ensemble_agreement_frac=D("0.90"),
    )
    non_xyz = mce.WeatherEnergyInput(
        symbol="BTC",
        obs_ts_ms=T0_MS - 1_000,
        weather_recorder_healthy=True,
        ensemble_anomaly_c=D("8.0"),
        ensemble_agreement_frac=D("0.90"),
    )
    d1 = mce.evaluate_c05_weather_x_energy_xyz(unhealthy, decision_ts_ms=T0_MS)
    d2 = mce.evaluate_c05_weather_x_energy_xyz(non_xyz, decision_ts_ms=T0_MS)
    assert d1.veto is True and d1.size_multiplier == D("0")
    assert d2.veto is True and d2.size_multiplier == D("0")


def test_27_c05_low_ensemble_agreement_no_action():
    inp = mce.WeatherEnergyInput(
        symbol="xyz:NG",
        obs_ts_ms=T0_MS - 1_000,
        weather_recorder_healthy=True,
        ensemble_anomaly_c=D("7.0"),
        ensemble_agreement_frac=D("0.55"),
    )
    dec = mce.evaluate_c05_weather_x_energy_xyz(inp, decision_ts_ms=T0_MS)
    assert dec.active is False and dec.size_multiplier == D("0")


# --- C06_DISTRESS_X_CARRY ---
def test_28_c06_depeg_plus_extreme_positive_funding_pairs_delta_neutral():
    inp = mce.DistressCarryInput(
        symbol="USDe",
        obs_ts_ms=T0_MS - 1_000,
        spot_price_usd=D("0.94"),
        redemption_credible=True,
        redemption_days=D("7"),
        perp_funding_ann_pct=D("45.0"),
    )
    dec = mce.evaluate_c06_distress_x_carry(inp, decision_ts_ms=T0_MS)
    assert dec.active is True
    assert dec.action == "PAIRED_DEPEG_BUY_AND_SHORT_PERP_CARRY"
    assert dec.size_multiplier == D("1")


def test_29_c06_depeg_plus_extreme_negative_funding_caps_directional_size():
    inp = mce.DistressCarryInput(
        symbol="USDe",
        obs_ts_ms=T0_MS - 1_000,
        spot_price_usd=D("0.94"),
        redemption_credible=True,
        redemption_days=D("7"),
        perp_funding_ann_pct=D("-60.0"),
    )
    dec = mce.evaluate_c06_distress_x_carry(inp, decision_ts_ms=T0_MS)
    assert dec.active is True
    assert dec.action == "PAIRED_DEPEG_BUY_AND_LONG_FUNDING_CAPPED"
    assert dec.size_multiplier == D("0.5")


def test_30_c06_uncredible_redemption_hard_vetoed():
    inp = mce.DistressCarryInput(
        symbol="UST_CLONE",
        obs_ts_ms=T0_MS - 1_000,
        spot_price_usd=D("0.85"),
        redemption_credible=False,
        redemption_days=D("3"),
        perp_funding_ann_pct=D("80.0"),
    )
    dec = mce.evaluate_c06_distress_x_carry(inp, decision_ts_ms=T0_MS)
    assert dec.veto is True and dec.risk_reduction is True and dec.size_multiplier == D("0")


def test_31_c06_no_depeg_or_slow_redemption_no_action():
    no_depeg = mce.DistressCarryInput(
        symbol="USDe",
        obs_ts_ms=T0_MS - 1_000,
        spot_price_usd=D("0.985"),
        redemption_credible=True,
        redemption_days=D("3"),
        perp_funding_ann_pct=D("40.0"),
    )
    too_slow = mce.DistressCarryInput(
        symbol="USDe",
        obs_ts_ms=T0_MS - 1_000,
        spot_price_usd=D("0.94"),
        redemption_credible=True,
        redemption_days=D("30"),
        perp_funding_ann_pct=D("40.0"),
    )
    assert mce.evaluate_c06_distress_x_carry(no_depeg, decision_ts_ms=T0_MS).active is False
    assert mce.evaluate_c06_distress_x_carry(too_slow, decision_ts_ms=T0_MS).active is False


# --- C07_SHIELD_M1_M3_CONFLUENCE ---
def test_32_c07_same_slot_m1_m3_confluence_gives_exact_2x_size():
    inp = mce.ShieldM1M3Input(
        token_mint="MintGood1",
        obs_ts_ms=T0_MS - 100,
        m1_sniper_entry=True,
        m1_entry_slot=500_000,
        m3_smart_wallet_buy=True,
        m3_buy_slot=500_000,
        m3_wallet_vetted=True,
        shield_instant_pass=True,
        base_size_sol=D("0.35"),
    )
    dec = mce.evaluate_c07_shield_m1_m3_confluence(inp, decision_ts_ms=T0_MS)
    assert dec.active is True
    assert dec.size_multiplier == D("2")
    assert dec.metrics["effective_size_sol"] == D("0.7000")
    assert dec.action == "SIZE_2X_SAME_SLOT_CONFLUENCE"


def test_33_c07_different_slot_or_unvetted_m3_stays_1x():
    diff_slot = mce.ShieldM1M3Input(
        token_mint="MintGood2",
        obs_ts_ms=T0_MS - 100,
        m1_sniper_entry=True,
        m1_entry_slot=500_000,
        m3_smart_wallet_buy=True,
        m3_buy_slot=500_001,
        m3_wallet_vetted=True,
        shield_instant_pass=True,
    )
    unvetted = mce.ShieldM1M3Input(
        token_mint="MintGood3",
        obs_ts_ms=T0_MS - 100,
        m1_sniper_entry=True,
        m1_entry_slot=500_000,
        m3_smart_wallet_buy=True,
        m3_buy_slot=500_000,
        m3_wallet_vetted=False,
        shield_instant_pass=True,
    )
    assert mce.evaluate_c07_shield_m1_m3_confluence(diff_slot, decision_ts_ms=T0_MS).size_multiplier == D("1")
    assert mce.evaluate_c07_shield_m1_m3_confluence(unvetted, decision_ts_ms=T0_MS).size_multiplier == D("1")


def test_34_c07_shield_exit_trigger_overrides_same_slot_confluence():
    inp = mce.ShieldM1M3Input(
        token_mint="MintRugAfterEntry",
        obs_ts_ms=T0_MS - 100,
        m1_sniper_entry=True,
        m1_entry_slot=500_000,
        m3_smart_wallet_buy=True,
        m3_buy_slot=500_000,
        m3_wallet_vetted=True,
        shield_instant_pass=True,
        shield_exit_trigger=True,
    )
    dec = mce.evaluate_c07_shield_m1_m3_confluence(inp, decision_ts_ms=T0_MS)
    assert dec.action == "FORCE_EXIT_SHIELD_OVERRIDE"
    assert dec.direction == "EXIT"
    assert dec.size_multiplier == D("0")
    assert dec.veto is True and dec.risk_reduction is True


def test_35_c07_dev_or_top5_sell_and_shield_fail_override():
    dev_sold = mce.ShieldM1M3Input(
        token_mint="MintDevDump",
        obs_ts_ms=T0_MS - 100,
        m1_sniper_entry=True,
        m1_entry_slot=500_000,
        m3_smart_wallet_buy=True,
        m3_buy_slot=500_000,
        m3_wallet_vetted=True,
        shield_instant_pass=True,
        dev_or_top5_sold=True,
    )
    shield_fail = mce.ShieldM1M3Input(
        token_mint="MintBadInstant",
        obs_ts_ms=T0_MS - 100,
        m1_sniper_entry=True,
        m1_entry_slot=500_000,
        m3_smart_wallet_buy=True,
        m3_buy_slot=500_000,
        m3_wallet_vetted=True,
        shield_instant_pass=False,
    )
    d1 = mce.evaluate_c07_shield_m1_m3_confluence(dev_sold, decision_ts_ms=T0_MS)
    d2 = mce.evaluate_c07_shield_m1_m3_confluence(shield_fail, decision_ts_ms=T0_MS)
    assert d1.direction == "EXIT" and d1.size_multiplier == D("0")
    assert d2.direction == "VETO" and d2.size_multiplier == D("0")


# --- C08_M2_INVERSE_FACTORY_BLACKLIST ---
def test_36_c08_factory_signature_exports_hard_never_buy_blacklist_to_m1_m3_m4():
    inp = mce.M2InverseBlacklistInput(
        token_mint="MintFactory99",
        deployer_id="FactoryWallet43",
        obs_ts_ms=T0_MS - 500,
        known_factory_network=True,
        deployer_launches_30d=35,
        same_block_bundle_buys=3,
        bundle_supply_pct=D("28"),
        m2_latency_beats_dump=False,
    )
    dec = mce.evaluate_c08_m2_inverse_factory_blacklist(inp, decision_ts_ms=T0_MS)
    assert dec.active is True
    assert dec.direction == "BLACKLIST"
    assert dec.veto is True and dec.risk_reduction is True
    assert dec.size_multiplier == D("0")
    assert dec.metrics["blacklisted_modules"] == ["M1", "M3", "M4"]
    assert dec.metrics["m2_latency_war_eligible"] is False


def test_37_c08_bundle_threshold_and_m2_latency_eligibility():
    inp = mce.M2InverseBlacklistInput(
        token_mint="MintBundle1",
        deployer_id="FreshDeployer",
        obs_ts_ms=T0_MS - 500,
        known_factory_network=False,
        deployer_launches_30d=2,
        same_block_bundle_buys=2,
        bundle_supply_pct=D("15"),
        m2_latency_beats_dump=True,
    )
    dec = mce.evaluate_c08_m2_inverse_factory_blacklist(inp, decision_ts_ms=T0_MS)
    assert dec.direction == "BLACKLIST"
    assert dec.metrics["m2_latency_war_eligible"] is True


def test_38_c08_clean_deployer_allowed():
    inp = mce.M2InverseBlacklistInput(
        token_mint="MintClean99",
        deployer_id="OrganicDev",
        obs_ts_ms=T0_MS - 500,
        known_factory_network=False,
        deployer_launches_30d=3,
        same_block_bundle_buys=0,
        bundle_supply_pct=D("0"),
    )
    dec = mce.evaluate_c08_m2_inverse_factory_blacklist(inp, decision_ts_ms=T0_MS)
    assert dec.active is False and dec.veto is False and dec.size_multiplier == D("1")


# --- C09_RATE_X_CARRY ---
def test_39_c09_european_box_carry_allowed_when_spread_ge_2pct_and_capped_50pct():
    inp = mce.RateCarryInput(
        symbol="carry_sameday",
        obs_ts_ms=T0_MS - 1_000,
        carry_net_yield_ann_pct=D("15.00"),
        box_borrow_rate_ann_pct=D("4.50"),
        sleeve_equity_usd=D("100000"),
        requested_borrow_usd=D("80000"),  # exceeds 50% cap -> capped to 50,000
        exercise_style="EUROPEAN",
        sleeve_proven_passed=True,
    )
    dec = mce.evaluate_c09_rate_x_carry(inp, decision_ts_ms=T0_MS)
    assert dec.veto is False
    assert dec.action == "ALLOW_BOX_FINANCED_CARRY"
    assert dec.metrics["approved_borrow_usd"] == D("50000.0000")
    assert dec.size_multiplier == D("1.5000")
    assert "CAPPED_AT_50PCT_EQUITY_R3" in dec.reason_codes


def test_40_c09_spread_below_2pct_auto_cuts_box_financing_to_zero():
    inp = mce.RateCarryInput(
        symbol="carry_sameday",
        obs_ts_ms=T0_MS - 1_000,
        carry_net_yield_ann_pct=D("6.49"),
        box_borrow_rate_ann_pct=D("4.50"),  # 1.99% < 2.00%
        sleeve_equity_usd=D("100000"),
        requested_borrow_usd=D("40000"),
        exercise_style="EUROPEAN",
        sleeve_proven_passed=True,
    )
    dec = mce.evaluate_c09_rate_x_carry(inp, decision_ts_ms=T0_MS)
    assert dec.veto is True and dec.risk_reduction is True
    assert dec.metrics["approved_borrow_usd"] == D("0")
    assert dec.size_multiplier == D("1")
    assert "CARRY_MINUS_BOX_BELOW_2PCT_AUTO_CUT" in dec.reason_codes


def test_41_c09_american_option_fails_closed():
    inp = mce.RateCarryInput(
        symbol="carry_sameday",
        obs_ts_ms=T0_MS - 1_000,
        carry_net_yield_ann_pct=D("20.00"),
        box_borrow_rate_ann_pct=D("4.50"),
        sleeve_equity_usd=D("100000"),
        requested_borrow_usd=D("40000"),
        exercise_style="AMERICAN",
    )
    with pytest.raises(mce.CouplingValidationError) as exc:
        mce.evaluate_c09_rate_x_carry(inp, decision_ts_ms=T0_MS)
    assert exc.value.code == "AMERICAN_OPTION_REJECTED"


def test_42_c09_unproven_sleeve_denied_box_leverage():
    inp = mce.RateCarryInput(
        symbol="experimental_carry",
        obs_ts_ms=T0_MS - 1_000,
        carry_net_yield_ann_pct=D("20.00"),
        box_borrow_rate_ann_pct=D("4.50"),
        sleeve_equity_usd=D("100000"),
        requested_borrow_usd=D("40000"),
        sleeve_proven_passed=False,
    )
    dec = mce.evaluate_c09_rate_x_carry(inp, decision_ts_ms=T0_MS)
    assert dec.veto is True and dec.metrics["approved_borrow_usd"] == D("0")


# --- C10_BOX_STRESS_X_ALL ---
def test_43_c10_normal_below_100bp_keeps_full_leverage():
    for bp in (D("0.35"), D("0.99")):
        inp = mce.BoxStressAllInput(
            obs_ts_ms=T0_MS - 1_000,
            box_rate_ann_pct=D("4.50") + bp,
            tbill_rate_ann_pct=D("4.50"),
        )
        dec = mce.evaluate_c10_box_stress_x_all(inp, decision_ts_ms=T0_MS)
        assert dec.active is False
        assert dec.size_multiplier == D("1")
        assert dec.metrics["regime"] == "NORMAL"


def test_44_c10_stress_spike_ge_100bp_smoothly_monotonically_cuts_leverage():
    spreads_pct = [D("1.00"), D("1.15"), D("1.30"), D("1.50"), D("1.80"), D("2.20"), D("3.00")]
    mults = []
    for sp in spreads_pct:
        inp = mce.BoxStressAllInput(
            obs_ts_ms=T0_MS - 1_000,
            box_rate_ann_pct=D("4.50") + sp,
            tbill_rate_ann_pct=D("4.50"),
        )
        dec = mce.evaluate_c10_box_stress_x_all(inp, decision_ts_ms=T0_MS)
        assert dec.active is True
        assert dec.risk_reduction is True
        assert dec.metrics["lend_into_spike"] is True
        assert dec.metrics["new_borrowing_blocked"] is True
        assert len(dec.metrics["sleeve_multipliers"]) == 10
        mults.append(dec.size_multiplier)
    assert mults[0] == D("0.7500")
    assert mults[2] == D("0.6000")  # Oct 2008 130 bp
    assert mults[-1] == D("0.2000")  # Floor
    for a, b in zip(mults, mults[1:]):
        assert a >= b


# --- C11_O2_CASCADE_VETO_X_FADE ---
def test_45_c11_down_move_into_dense_long_liq_cluster_hard_vetoes_long_fade():
    inp = mce.O2CascadeFadeVetoInput(
        symbol="ETH",
        obs_ts_ms=T0_MS - 1_000,
        fade_direction="LONG",
        move_direction="DOWN",
        nearest_cluster_side="LONG_LIQ",
        cluster_distance_pct=D("1.10"),
        cluster_notional_usd=D("15000000"),
        market_open_interest_usd=D("250000000"),
    )
    dec = mce.evaluate_c11_o2_cascade_veto_x_fade(inp, decision_ts_ms=T0_MS)
    assert dec.veto is True and dec.risk_reduction is True
    assert dec.size_multiplier == D("0")
    assert "C244_CASCADES_CONTINUE_VETO" in dec.reason_codes


def test_46_c11_up_move_into_dense_short_liq_cluster_hard_vetoes_short_fade():
    inp = mce.O2CascadeFadeVetoInput(
        symbol="BTC",
        obs_ts_ms=T0_MS - 1_000,
        fade_direction="SHORT",
        move_direction="UP",
        nearest_cluster_side="SHORT_LIQ",
        cluster_distance_pct=D("0.80"),
        cluster_notional_usd=D("40000000"),
        market_open_interest_usd=D("500000000"),
    )
    dec = mce.evaluate_c11_o2_cascade_veto_x_fade(inp, decision_ts_ms=T0_MS)
    assert dec.veto is True and dec.size_multiplier == D("0")


def test_47_c11_sparse_or_distant_cluster_allows_fade():
    distant = mce.O2CascadeFadeVetoInput(
        symbol="ETH",
        obs_ts_ms=T0_MS - 1_000,
        fade_direction="LONG",
        move_direction="DOWN",
        nearest_cluster_side="LONG_LIQ",
        cluster_distance_pct=D("6.00"),
        cluster_notional_usd=D("15000000"),
        market_open_interest_usd=D("250000000"),
    )
    sparse = mce.O2CascadeFadeVetoInput(
        symbol="ETH",
        obs_ts_ms=T0_MS - 1_000,
        fade_direction="LONG",
        move_direction="DOWN",
        nearest_cluster_side="LONG_LIQ",
        cluster_distance_pct=D("1.00"),
        cluster_notional_usd=D("200000"),
        market_open_interest_usd=D("250000000"),
    )
    assert mce.evaluate_c11_o2_cascade_veto_x_fade(distant, decision_ts_ms=T0_MS).veto is False
    assert mce.evaluate_c11_o2_cascade_veto_x_fade(sparse, decision_ts_ms=T0_MS).veto is False


# --- C12_G2_X_M5_HIGH_CONVICTION_SHORT ---
def test_48_c12_rot_plus_unlock_inflow_emits_high_conviction_short():
    inp = mce.G2M5ShortInput(
        symbol="ALTROT",
        obs_ts_ms=T0_MS - 1_000,
        perp_listed_on_hl=True,
        m5_rot_score=D("82"),
        g2_unlock_cex_inflow_usd=D("3000000"),
        circulating_mcap_usd=D("150000000"),
        g2_protocol_fee_change_30d_pct=D("-40"),
    )
    dec = mce.evaluate_c12_g2_x_m5_high_conviction_short(inp, decision_ts_ms=T0_MS)
    assert dec.active is True
    assert dec.action == "HIGH_CONVICTION_ALT_MEME_SHORT"
    assert dec.direction == "SHORT"
    assert dec.size_multiplier == D("1.50")
    assert dec.conviction == D("0.98")


def test_49_c12_single_leg_and_unlisted():
    single = mce.G2M5ShortInput(
        symbol="ALTROT",
        obs_ts_ms=T0_MS - 1_000,
        perp_listed_on_hl=True,
        m5_rot_score=D("75"),
        g2_unlock_cex_inflow_usd=D("0"),
        circulating_mcap_usd=D("150000000"),
    )
    unlisted = mce.G2M5ShortInput(
        symbol="ALTROT",
        obs_ts_ms=T0_MS - 1_000,
        perp_listed_on_hl=False,
        m5_rot_score=D("85"),
        g2_unlock_cex_inflow_usd=D("5000000"),
        circulating_mcap_usd=D("150000000"),
    )
    assert mce.evaluate_c12_g2_x_m5_high_conviction_short(single, decision_ts_ms=T0_MS).size_multiplier == D("0.75")
    assert mce.evaluate_c12_g2_x_m5_high_conviction_short(unlisted, decision_ts_ms=T0_MS).active is False


# --- C13_S3_X_ROC_RESET ---
def test_50_c13_optimal_drift_session_allows_trend_entry():
    inp = mce.S3RocResetInput(
        symbol="BTC",
        obs_ts_ms=T0_MS - 1_000,
        roc_reset_signal=True,
        current_session="US_CLOSE_FUNDING",
        session_net_drift_bp=D("5.5"),
        session_t_stat=D("2.30"),
        random_session_control_bp=D("1.0"),
    )
    dec = mce.evaluate_c13_s3_x_roc_reset(inp, decision_ts_ms=T0_MS)
    assert dec.veto is False and dec.direction == "LONG" and dec.size_multiplier == D("1")


def test_51_c13_adverse_or_below_control_session_defers_entry():
    inp = mce.S3RocResetInput(
        symbol="BTC",
        obs_ts_ms=T0_MS - 1_000,
        roc_reset_signal=True,
        current_session="US_CASH",
        session_net_drift_bp=D("1.0"),
        session_t_stat=D("0.80"),
        random_session_control_bp=D("1.5"),
    )
    dec = mce.evaluate_c13_s3_x_roc_reset(inp, decision_ts_ms=T0_MS)
    assert dec.veto is True and dec.risk_reduction is True and dec.size_multiplier == D("0")
    assert "BELOW_RANDOM_SESSION_CONTROL" in dec.reason_codes


# --- C14_O1_X_MEME_COLLAPSE_LIQ ---
def test_52_c14_meme_collapse_routes_simultaneously_to_meme_exit_and_o1_liq():
    inp = mce.O1MemeCollapseInput(
        token_mint="MintCrash1",
        symbol="WIF",
        obs_ts_ms=T0_MS - 500,
        drawdown_from_peak_pct=D("45"),
        liquidity_drain_pct=D("50"),
        dev_dump_detected=True,
        listed_on_lending_protocols=("kamino", "drift"),
        min_health_factor=D("0.94"),
    )
    dec = mce.evaluate_c14_o1_x_meme_collapse_liq(inp, decision_ts_ms=T0_MS)
    assert dec.active is True
    assert dec.action == "ROUTE_MEME_EXIT_AND_O1_LIQ"
    assert dec.direction == "EXIT"
    assert dec.size_multiplier == D("0")
    assert dec.metrics["routes"]["meme_desk"] == "FORCE_EXIT_MEME"
    assert dec.metrics["routes"]["o1_liq_desk"] == "O1_LIQUIDATE_NOW"


def test_53_c14_collapse_near_liq_watch_and_non_lending_exit_only():
    watch = mce.O1MemeCollapseInput(
        token_mint="MintCrash2",
        symbol="BONK",
        obs_ts_ms=T0_MS - 500,
        drawdown_from_peak_pct=D("38"),
        liquidity_drain_pct=D("20"),
        dev_dump_detected=False,
        listed_on_lending_protocols=("marginfi",),
        min_health_factor=D("1.08"),
    )
    no_lend = mce.O1MemeCollapseInput(
        token_mint="MintCrash3",
        symbol="SHITCOIN",
        obs_ts_ms=T0_MS - 500,
        drawdown_from_peak_pct=D("60"),
        liquidity_drain_pct=D("50"),
        dev_dump_detected=True,
        listed_on_lending_protocols=(),
    )
    d1 = mce.evaluate_c14_o1_x_meme_collapse_liq(watch, decision_ts_ms=T0_MS)
    d2 = mce.evaluate_c14_o1_x_meme_collapse_liq(no_lend, decision_ts_ms=T0_MS)
    assert d1.metrics["routes"]["o1_liq_desk"] == "O1_HIGH_PRIORITY_WATCH"
    assert d2.action == "ROUTE_MEME_EXIT_ONLY"
    assert d2.metrics["routes"]["meme_desk"] == "FORCE_EXIT_MEME"


def test_54_c14_healthy_meme_no_action():
    inp = mce.O1MemeCollapseInput(
        token_mint="MintHealthy",
        symbol="WIF",
        obs_ts_ms=T0_MS - 500,
        drawdown_from_peak_pct=D("12"),
        liquidity_drain_pct=D("5"),
        dev_dump_detected=False,
        listed_on_lending_protocols=("kamino",),
        min_health_factor=D("1.80"),
    )
    dec = mce.evaluate_c14_o1_x_meme_collapse_liq(inp, decision_ts_ms=T0_MS)
    assert dec.active is False and dec.metrics["routes"]["meme_desk"] == "HOLD"


# --- C15_G1_X_S1_THERMAL_OVERNIGHT ---
def test_55_c15_cold_roof_and_hot_roof_in_overnight_session():
    cold = mce.G1S1ThermalOvernightInput(
        symbol="xyz:NVDA",
        obs_ts_ms=T0_MS - 7_200_000,
        publication_ts_ms=T0_MS - 3_600_000,
        earnings_ts_ms=T0_MS + 86_400_000 * 3,
        claimed_utilization_pct=D("100"),
        observed_thermal_utilization_pct=D("30"),
        is_overnight_session=True,
    )
    hot = mce.G1S1ThermalOvernightInput(
        symbol="xyz:MSFT",
        obs_ts_ms=T0_MS - 7_200_000,
        publication_ts_ms=T0_MS - 3_600_000,
        earnings_ts_ms=T0_MS + 86_400_000 * 3,
        claimed_utilization_pct=D("40"),
        observed_thermal_utilization_pct=D("85"),
        is_overnight_session=True,
    )
    dc = mce.evaluate_c15_g1_x_s1_thermal_overnight(cold, decision_ts_ms=T0_MS)
    dh = mce.evaluate_c15_g1_x_s1_thermal_overnight(hot, decision_ts_ms=T0_MS)
    assert dc.direction == "SHORT" and dc.action == "ENTER_OVERNIGHT_THERMAL"
    assert dh.direction == "LONG" and dh.action == "ENTER_OVERNIGHT_THERMAL"


def test_56_c15_cash_hours_vetoes_and_waits_for_overnight():
    inp = mce.G1S1ThermalOvernightInput(
        symbol="xyz:NVDA",
        obs_ts_ms=T0_MS - 7_200_000,
        publication_ts_ms=T0_MS - 3_600_000,
        earnings_ts_ms=T0_MS + 86_400_000 * 3,
        claimed_utilization_pct=D("100"),
        observed_thermal_utilization_pct=D("20"),
        is_overnight_session=False,
    )
    dec = mce.evaluate_c15_g1_x_s1_thermal_overnight(inp, decision_ts_ms=T0_MS)
    assert dec.veto is True and dec.action == "WAIT_FOR_OVERNIGHT_SESSION" and dec.size_multiplier == D("0")


def test_57_c15_excessive_overnight_funding_drag_vetoes_long():
    inp = mce.G1S1ThermalOvernightInput(
        symbol="xyz:MSFT",
        obs_ts_ms=T0_MS - 7_200_000,
        publication_ts_ms=T0_MS - 3_600_000,
        earnings_ts_ms=T0_MS + 86_400_000 * 3,
        claimed_utilization_pct=D("40"),
        observed_thermal_utilization_pct=D("90"),
        is_overnight_session=True,
        overnight_funding_drag_bp=D("25.0"),
    )
    dec = mce.evaluate_c15_g1_x_s1_thermal_overnight(inp, decision_ts_ms=T0_MS)
    assert dec.veto is True and dec.action == "VETO_OVERNIGHT_FUNDING_DRAG"


def test_58_c15_point_in_time_post_earnings_or_future_pub_raises_causality_error():
    post_earnings = mce.G1S1ThermalOvernightInput(
        symbol="xyz:NVDA",
        obs_ts_ms=T0_MS - 7_200_000,
        publication_ts_ms=T0_MS - 3_600_000,
        earnings_ts_ms=T0_MS,  # decision_ts_ms >= earnings_ts_ms!
        claimed_utilization_pct=D("100"),
        observed_thermal_utilization_pct=D("20"),
        is_overnight_session=True,
    )
    future_pub = mce.G1S1ThermalOvernightInput(
        symbol="xyz:NVDA",
        obs_ts_ms=T0_MS - 7_200_000,
        publication_ts_ms=T0_MS + 1_000,  # published after decision!
        earnings_ts_ms=T0_MS + 86_400_000,
        claimed_utilization_pct=D("100"),
        observed_thermal_utilization_pct=D("20"),
        is_overnight_session=True,
    )
    with pytest.raises(mce.CausalityViolationError):
        mce.evaluate_c15_g1_x_s1_thermal_overnight(post_earnings, decision_ts_ms=T0_MS)
    with pytest.raises(mce.CausalityViolationError):
        mce.evaluate_c15_g1_x_s1_thermal_overnight(future_pub, decision_ts_ms=T0_MS)


# ===========================================================================
# 3. Combined 15-Coupling Snapshot, C10 Overlay, Fail-Closed & Causality (10 tests)
# ===========================================================================
def test_59_combined_all_15_couplings_deterministic_snapshot_sha256():
    inp = mce.build_offline_sample_inputs(T0_MS)
    s1 = mce.evaluate_all_couplings(inp, decision_ts_ms=T0_MS)
    s2 = mce.evaluate_all_couplings(inp, decision_ts_ms=T0_MS)
    assert s1["evaluated_count"] == 15
    assert s1["total_supported_couplings"] == 15
    assert s1["snapshot_sha256"] == s2["snapshot_sha256"]
    assert len(s1["snapshot_sha256"]) == 64


def test_60_c10_stress_overlay_scales_entries_without_blocking_risk_reductions():
    inp = mce.build_offline_sample_inputs(T0_MS)
    inp["C10_BOX_STRESS_X_ALL"] = mce.BoxStressAllInput(
        obs_ts_ms=T0_MS - 1_000,
        box_rate_ann_pct=D("6.00"),  # 150 bp over 4.50% T-bill -> 0.50x
        tbill_rate_ann_pct=D("4.50"),
    )
    snap = mce.evaluate_all_couplings(inp, decision_ts_ms=T0_MS)
    assert snap["box_stress_multiplier"] == "0.5"
    # Active entry (C07 2x confluence) scaled to 2 * 0.5 = 1
    assert snap["decisions"]["C07_SHIELD_M1_M3_CONFLUENCE"]["effective_size_multiplier"] == "1"
    assert snap["decisions"]["C07_SHIELD_M1_M3_CONFLUENCE"]["c10_overlay_applied"] is True
    # Risk reductions / vetoes / exits stay intact
    assert "C04_TWAP_X_FADE_VETO" in snap["active_vetoes"]
    assert "C14_O1_X_MEME_COLLAPSE_LIQ" in snap["active_exits"]
    assert "C10_BOX_STRESS_X_ALL" in snap["risk_reductions"]


def test_61_unknown_coupling_or_wrong_type_fails_closed():
    with pytest.raises(mce.CouplingValidationError) as e1:
        mce.evaluate_all_couplings({"C99_FAKE": None}, decision_ts_ms=T0_MS)
    assert e1.value.code == "UNKNOWN_COUPLING_ID"

    with pytest.raises(mce.CouplingValidationError) as e2:
        mce.evaluate_all_couplings({"C01_SHIELD_X_PERPS": "not_an_input"}, decision_ts_ms=T0_MS)
    assert e2.value.code == "WRONG_INPUT_TYPE"


def test_62_raw_float_bool_nan_inf_fail_closed():
    for bad in (15.5, True, Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity"), "NaN"):
        inp = mce.ShieldPerpsInput(
            symbol="KIMCHI",
            obs_ts_ms=T0_MS - 1_000,
            perp_listed_on_hl=True,
            shield_score=bad,  # type: ignore[arg-type]
            top10_holder_pct=D("50"),
            cluster_share_pct=D("40"),
            fdv_to_real_liq=D("20"),
        )
        with pytest.raises(mce.CouplingValidationError):
            mce.evaluate_c01_shield_x_perps(inp, decision_ts_ms=T0_MS)


def test_63_future_observation_raises_causality_violation():
    inp = mce.TwapFadeVetoInput(
        symbol="ETH",
        obs_ts_ms=T0_MS + 1,
        fade_direction="SHORT",
        twap_active=True,
        twap_direction="BUY",
        twap_remaining_notional_usd=D("500000"),
        twap_remaining_minutes=D("30"),
    )
    with pytest.raises(mce.CausalityViolationError):
        mce.evaluate_c04_twap_x_fade_veto(inp, decision_ts_ms=T0_MS)


def test_64_prove_causality_prefix_sha256_invariance():
    frames = [
        (T0_MS, mce.build_offline_sample_inputs(T0_MS)),
        (T0_MS + 60_000, mce.build_offline_sample_inputs(T0_MS + 60_000)),
        (T0_MS + 120_000, mce.build_offline_sample_inputs(T0_MS + 120_000)),
        (T0_MS + 180_000, mce.build_offline_sample_inputs(T0_MS + 180_000)),
    ]
    proof = mce.prove_causality(frames, split_index=2)
    assert proof["causal_ok"] is True
    assert proof["suffix_perturbed"] is True
    assert proof["prefix_sha256"] == proof["prefix_sha256_perturbed"]
    assert len(proof["prefix_sha256"]) == 64


def test_65_carry_sameday_28_clean_days_pass_and_beat_home_pc_shortfall():
    days = [_make_carry_day(i, scored_bp=D("100"), executed_bp=D("93"), fill_delay_hours=D("0.20")) for i in range(28)]
    rep = mce.evaluate_carry_sameday_readiness(days, decision_ts_ms=T0_MS)
    assert rep["phase_a_status"] == "PASS"
    assert rep["phase_a_window_passed_days"] == 28
    assert rep["ready_for_owner_go"] is True
    assert rep["requires_owner_approval"] is True
    assert rep["shortfall"]["beats_home_pc_shortfall"] is True
    assert Decimal(rep["shortfall"]["shortfall_frac"]) == D("0.07")
    assert Decimal(rep["shortfall"]["shortfall_improvement_vs_home_pc"]) == D("0.18")
    assert len(rep["report_sha256"]) == 64


def test_66_carry_sameday_under_28_days_is_collecting():
    days = [_make_carry_day(i) for i in range(14)]
    rep = mce.evaluate_carry_sameday_readiness(days, decision_ts_ms=T0_MS)
    assert rep["phase_a_status"] == "COLLECTING"
    assert rep["ready_for_owner_go"] is False
    assert "PHASE_A_COLLECTING" in rep["readiness_blockers"]


def test_67_carry_sameday_single_bad_day_voids_phase_a():
    # Bad rank correlation on day 10
    days_rc = [_make_carry_day(i, invert_order=(i == 10)) for i in range(28)]
    r1 = mce.evaluate_carry_sameday_readiness(days_rc, decision_ts_ms=T0_MS)
    assert r1["phase_a_status"] == "FAIL_VOID"
    assert r1["ready_for_owner_go"] is False
    assert len(r1["phase_a_failed_days"]) == 1

    # Coverage < 90% (17/20 = 85%) on day 5
    days_cov = [_make_carry_day(i, n_covered=(17 if i == 5 else 20)) for i in range(28)]
    r2 = mce.evaluate_carry_sameday_readiness(days_cov, decision_ts_ms=T0_MS)
    assert r2["phase_a_status"] == "FAIL_VOID"

    # Fewer than 15 coins on day 3
    days_thin = [_make_carry_day(i, n_universe=(12 if i == 3 else 20), n_covered=(12 if i == 3 else 20)) for i in range(28)]
    r3 = mce.evaluate_carry_sameday_readiness(days_thin, decision_ts_ms=T0_MS)
    assert r3["phase_a_status"] == "FAIL_VOID"


def test_68_carry_sameday_home_pc_shortfall_and_missed_monday_block_readiness():
    days = [
        _make_carry_day(
            i,
            scored_bp=D("100"),
            executed_bp=D("75"),  # 25% home-PC shortfall
            fill_delay_hours=D("8.5"),
            missed_monday=(i == 7),
        )
        for i in range(28)
    ]
    rep = mce.evaluate_carry_sameday_readiness(days, decision_ts_ms=T0_MS)
    assert rep["phase_a_status"] == "PASS"
    assert rep["ready_for_owner_go"] is False
    assert rep["shortfall"]["beats_home_pc_shortfall"] is False
    assert "SHORTFALL_ABOVE_TARGET" in rep["readiness_blockers"]
    assert "MISSED_MONDAY_REBALANCE" in rep["readiness_blockers"]
    assert "FILL_DELAY_EXCEEDS_SERVER_TARGET" in rep["readiness_blockers"]


def test_69_carry_sameday_future_record_raises_causality_violation():
    days = [_make_carry_day(0, obs_ts_ms=T0_MS + 5_000)]
    with pytest.raises(mce.CausalityViolationError):
        mce.evaluate_carry_sameday_readiness(days, decision_ts_ms=T0_MS)


# ===========================================================================
# 4. Audit A9 Zero-Trust Phone/Telegram Kill-Switch Bot (26 tests)
# ===========================================================================
def test_70_config_rejects_wildcard_empty_zero_bool_str_chat_ids(tmp_path: Path):
    for bad in (None, "", "*", "900123456", 0, True, False, 12.34, ["*"]):
        with pytest.raises(tg.KillSwitchConfigError) as exc:
            tg.KillSwitchConfig(root=tmp_path, owner_chat_id=bad)  # type: ignore[arg-type]
        assert exc.value.code == "INVALID_OWNER_CHAT_ID"


def test_71_unauth_sender_gets_auth_denied_zero_leak_and_no_replay_poison(tmp_path: Path):
    bot = tg.TelegramKillSwitchBot(tg.KillSwitchConfig(root=tmp_path, owner_chat_id=OWNER_CHAT))
    # Attacker tries high update_id=999999 with /halt all and /status
    r_att1 = bot.handle_update(_make_update(999_999, "/status", chat_id=ATTACKER_CHAT), now_s=T0_S)
    r_att2 = bot.handle_update(_make_update(999_998, "/halt all", chat_id=ATTACKER_CHAT), now_s=T0_S)
    assert r_att1.code == "AUTH_DENIED" and r_att1.authorized is False and r_att1.reply_text is None
    assert r_att2.code == "AUTH_DENIED" and r_att2.authorized is False and r_att2.reply_text is None
    assert not (tmp_path / "state" / "paper" / "GLOBAL_HALT").exists()

    # Owner with lower update_id=10 MUST still succeed (attacker could not poison last_update_id)
    r_own = bot.handle_update(_make_update(10, "/status", chat_id=OWNER_CHAT), now_s=T0_S)
    assert r_own.ok is True and r_own.code == "STATUS_OK"


def test_72_owner_user_id_mismatch_denied(tmp_path: Path):
    bot = tg.TelegramKillSwitchBot(
        tg.KillSwitchConfig(root=tmp_path, owner_chat_id=OWNER_CHAT, owner_user_id=777)
    )
    res = bot.handle_update(_make_update(1, "/status", chat_id=OWNER_CHAT, user_id=888), now_s=T0_S)
    assert res.code == "AUTH_DENIED" and res.authorized is False and res.reply_text is None


def test_73_edited_message_and_channel_post_rejected(tmp_path: Path):
    bot = tg.TelegramKillSwitchBot(tg.KillSwitchConfig(root=tmp_path, owner_chat_id=OWNER_CHAT))
    r1 = bot.handle_update(_make_update(1, "/halt all", kind="edited_message"), now_s=T0_S)
    r2 = bot.handle_update(_make_update(2, "/halt all", kind="channel_post"), now_s=T0_S)
    assert r1.code == "UNSUPPORTED_UPDATE_TYPE"
    assert r2.code == "UNSUPPORTED_UPDATE_TYPE"
    assert not (tmp_path / "state" / "paper" / "GLOBAL_HALT").exists()


def test_74_stale_and_future_messages_rejected(tmp_path: Path):
    bot = tg.TelegramKillSwitchBot(tg.KillSwitchConfig(root=tmp_path, owner_chat_id=OWNER_CHAT, max_message_age_s=120))
    # Non-/halt commands still fail closed on stale / future message dates
    stale_status = bot.handle_update(_make_update(1, "/status", date_s=T0_S - 121), now_s=T0_S)
    future_status = bot.handle_update(_make_update(2, "/status", date_s=T0_S + 45), now_s=T0_S)
    assert stale_status.code == "STALE_MESSAGE" and stale_status.ok is False
    assert future_status.code == "FUTURE_MESSAGE" and future_status.ok is False
    assert not (tmp_path / "state" / "paper" / "GLOBAL_HALT").exists()

    # Authenticated owner /halt bypasses freshness refusal (risk reduction never blocked by clock skew/queue delay)
    # while recording age_s and preserving update_id replay protection.
    stale_halt = bot.handle_update(_make_update(3, "/halt all", date_s=T0_S - 121), now_s=T0_S)
    assert stale_halt.ok is True and stale_halt.code == "GLOBAL_HALT_WRITTEN"
    assert stale_halt.details["age_s"] == 121
    assert "121s" in (stale_halt.reply_text or "")
    assert (tmp_path / "state" / "paper" / "GLOBAL_HALT").is_file()

    # W62 H-1: a replayed /halt halts again (harmless re-assertion, audited); replay protection holds for every other command
    replay_halt = bot.handle_update(_make_update(3, "/halt all", date_s=T0_S - 121), now_s=T0_S)
    assert replay_halt.ok is True and replay_halt.code == "GLOBAL_HALT_WRITTEN"
    assert (tmp_path / "state" / "paper" / "GLOBAL_HALT").is_file()
    replay_status = bot.handle_update(_make_update(3, "/status"), now_s=T0_S)
    assert replay_status.ok is False and replay_status.code == "REPLAY_UPDATE_ID"

    future_halt = bot.handle_update(_make_update(4, "/halt all", date_s=T0_S + 45), now_s=T0_S)
    assert future_halt.ok is True and future_halt.code == "GLOBAL_HALT_WRITTEN"
    assert future_halt.details["age_s"] == -45


def test_75_anti_replay_rejects_duplicate_and_lower_update_ids_durably(tmp_path: Path):
    cfg = tg.KillSwitchConfig(root=tmp_path, owner_chat_id=OWNER_CHAT)
    bot1 = tg.TelegramKillSwitchBot(cfg)
    assert bot1.handle_update(_make_update(50, "/status"), now_s=T0_S).ok is True
    assert bot1.handle_update(_make_update(50, "/status"), now_s=T0_S).code == "REPLAY_UPDATE_ID"
    assert bot1.handle_update(_make_update(49, "/status"), now_s=T0_S).code == "REPLAY_UPDATE_ID"
    # W62 H-1: a lower-id /halt is never swallowed (it only re-asserts HALT) and never rolls the watermark back
    assert bot1.handle_update(_make_update(49, "/halt all"), now_s=T0_S).code == "GLOBAL_HALT_WRITTEN"
    replay_file = tmp_path / "state" / "paper" / "telegram_killswitch" / "replay_state.json"
    assert json.loads(replay_file.read_text(encoding="utf-8"))["last_update_id"] == 50

    # Restart bot (new instance reads durable replay_state.json from disk)
    bot2 = tg.TelegramKillSwitchBot(cfg)
    assert bot2.handle_update(_make_update(50, "/status"), now_s=T0_S).code == "REPLAY_UPDATE_ID"
    assert bot2.handle_update(_make_update(50, "/halt all"), now_s=T0_S).code == "GLOBAL_HALT_WRITTEN"
    assert bot2.handle_update(_make_update(51, "/status"), now_s=T0_S).ok is True
    assert bot2.handle_update(_make_update(51, "/status"), now_s=T0_S).code == "REPLAY_UPDATE_ID"


def test_76_corrupt_replay_state_blocks_status_but_never_blocks_fresh_halt(tmp_path: Path):
    cfg = tg.KillSwitchConfig(root=tmp_path, owner_chat_id=OWNER_CHAT)
    bot = tg.TelegramKillSwitchBot(cfg)
    replay_file = tmp_path / "state" / "paper" / "telegram_killswitch" / "replay_state.json"
    replay_file.parent.mkdir(parents=True, exist_ok=True)
    replay_file.write_text("{CORRUPT JSON", encoding="utf-8")

    # Non-halt command fails closed
    r_status = bot.handle_update(_make_update(10, "/status"), now_s=T0_S)
    assert r_status.ok is False and r_status.code == "REPLAY_STATE_CORRUPT"

    # Pure risk-reduction /halt all is NEVER blocked once auth + freshness pass
    r_halt = bot.handle_update(_make_update(11, "/halt all"), now_s=T0_S)
    assert r_halt.ok is True and r_halt.code == "GLOBAL_HALT_WRITTEN"
    assert (tmp_path / "state" / "paper" / "GLOBAL_HALT").is_file()


def test_77_halt_all_writes_global_halt_and_propagates_to_all_20_targets_preserving_existing(tmp_path: Path):
    # Pre-seed an existing breaker HALT on mev_bot to prove it is preserved untouched
    mev_halt = tmp_path / "state" / "paper" / "mev_bot" / "HALT"
    mev_halt.parent.mkdir(parents=True, exist_ok=True)
    mev_halt.write_text('{"reason":"EXISTING_BREAKER_HALT"}\n', encoding="utf-8")

    bot = tg.TelegramKillSwitchBot(tg.KillSwitchConfig(root=tmp_path, owner_chat_id=OWNER_CHAT))
    res = bot.handle_update(_make_update(1, "/halt all"), now_s=T0_S)
    assert res.ok is True
    assert res.code == "GLOBAL_HALT_WRITTEN"
    assert (tmp_path / "state" / "paper" / "GLOBAL_HALT").is_file()
    for rel in tg.MANAGED_HALT_TARGETS.values():
        assert (tmp_path / "state" / "paper" / rel).is_file(), rel
    # Existing breaker HALT preserved intact
    assert "EXISTING_BREAKER_HALT" in mev_halt.read_text(encoding="utf-8")
    # Mainnet ARMED never created
    assert not (tmp_path / "state" / "mainnet" / "ARMED").exists()


def test_78_bare_halt_command_triggers_global_halt(tmp_path: Path):
    bot = tg.TelegramKillSwitchBot(tg.KillSwitchConfig(root=tmp_path, owner_chat_id=OWNER_CHAT))
    res = bot.handle_update(_make_update(1, "/halt@ApexKillBot"), now_s=T0_S)
    assert res.ok is True and res.code == "GLOBAL_HALT_WRITTEN"
    assert (tmp_path / "state" / "paper" / "GLOBAL_HALT").is_file()


def test_79_halt_single_desk_and_single_bot_are_isolated(tmp_path: Path):
    bot = tg.TelegramKillSwitchBot(tg.KillSwitchConfig(root=tmp_path, owner_chat_id=OWNER_CHAT))
    r1 = bot.handle_update(_make_update(1, "/halt meme"), now_s=T0_S)
    r2 = bot.handle_update(_make_update(2, "/halt sol_jito_bot"), now_s=T0_S)
    assert r1.ok is True and r1.code == "DESK_HALT_WRITTEN"
    assert r2.ok is True and r2.code == "DESK_HALT_WRITTEN"
    assert (tmp_path / "state" / "paper" / "desks" / "meme" / "HALT").is_file()
    assert (tmp_path / "state" / "paper" / "sol_jito_bot" / "HALT").is_file()
    assert not (tmp_path / "state" / "paper" / "GLOBAL_HALT").exists()
    assert not (tmp_path / "state" / "paper" / "desks" / "carry" / "HALT").exists()


def test_80_halt_rejects_path_traversal_and_unknown_desks(tmp_path: Path):
    bot = tg.TelegramKillSwitchBot(tg.KillSwitchConfig(root=tmp_path, owner_chat_id=OWNER_CHAT))
    bad_targets = [
        "../mainnet",
        "../../etc/passwd",
        "mainnet/ARMED",
        "..",
        "meme/../carry",
        "desks\\meme",
        "meme\x00evil",
        "unknown_desk",
        "ARMED",
    ]
    for i, target in enumerate(bad_targets, start=1):
        res = bot.handle_update(_make_update(i, f"/halt {target}"), now_s=T0_S)
        assert res.ok is False and res.code == "INVALID_DESK_ID", target
    assert not (tmp_path / "state" / "mainnet").exists()


def test_81_safe_paper_path_forbids_armed_and_traversal(tmp_path: Path):
    with pytest.raises(tg.KillSwitchError) as e1:
        tg._safe_paper_path(tmp_path, "ARMED")
    assert e1.value.code == "FORBIDDEN_ARMED_PATH"

    with pytest.raises(tg.KillSwitchError) as e2:
        tg._safe_paper_path(tmp_path, "../mainnet/ARMED")
    assert e2.value.code == "PATH_TRAVERSAL_BLOCKED"


def test_82_forbidden_arm_and_unhalt_commands_are_refused(tmp_path: Path):
    bot = tg.TelegramKillSwitchBot(tg.KillSwitchConfig(root=tmp_path, owner_chat_id=OWNER_CHAT))
    bot.handle_update(_make_update(1, "/halt all"), now_s=T0_S)

    r_arm = bot.handle_update(_make_update(2, "/arm mainnet"), now_s=T0_S)
    r_unhalt = bot.handle_update(_make_update(3, "/unhalt"), now_s=T0_S)
    assert r_arm.ok is False and r_arm.code == "COMMAND_FORBIDDEN_NEVER_ARMS_MAINNET"
    assert r_unhalt.ok is False and r_unhalt.code == "UNHALT_REQUIRES_LOCAL_OPERATOR"
    assert not (tmp_path / "state" / "mainnet" / "ARMED").exists()
    assert (tmp_path / "state" / "paper" / "GLOBAL_HALT").is_file()


def test_83_status_summarizes_10_desks_halt_posture_pnl_and_rolling_gas(tmp_path: Path):
    carry_st = tmp_path / "state" / "paper" / "desks" / "carry" / "status.json"
    carry_st.parent.mkdir(parents=True, exist_ok=True)
    carry_st.write_text(json.dumps({"state": "SHADOW", "pnl_usd": "412.50"}), encoding="utf-8")

    meme_st = tmp_path / "state" / "paper" / "desks" / "meme" / "status.json"
    meme_st.parent.mkdir(parents=True, exist_ok=True)
    meme_st.write_text(json.dumps({"state": "SHADOW", "pnl_usd": "-12.25"}), encoding="utf-8")

    mev_br = tmp_path / "state" / "paper" / "mev_bot" / "breaker_state.json"
    mev_br.parent.mkdir(parents=True, exist_ok=True)
    mev_br.write_text(json.dumps({"rolling_revert_gas_usd_1h": "1.75"}), encoding="utf-8")

    sui_br = tmp_path / "state" / "paper" / "sui_mev_bot" / "breaker_state.json"
    sui_br.parent.mkdir(parents=True, exist_ok=True)
    sui_br.write_text(json.dumps({"rolling_revert_gas_usd_1h": "0.50"}), encoding="utf-8")

    # Corrupt one desk file to verify resilient status rendering
    rate_st = tmp_path / "state" / "paper" / "desks" / "rate" / "status.json"
    rate_st.parent.mkdir(parents=True, exist_ok=True)
    rate_st.write_text("{corrupt", encoding="utf-8")

    bot = tg.TelegramKillSwitchBot(tg.KillSwitchConfig(root=tmp_path, owner_chat_id=OWNER_CHAT))
    res = bot.handle_update(_make_update(1, "/status"), now_s=T0_S)
    assert res.ok is True and res.code == "STATUS_OK"
    assert res.reply_text is not None
    assert "GLOBAL_HALT: INACTIVE" in res.reply_text
    assert "$400.25" in res.reply_text
    assert "$2.25" in res.reply_text
    assert res.details["reported_pnl_usd_sum"] == "400.25"
    assert res.details["rolling_gas_burn_usd_1h"] == "2.25"
    assert res.details["desks"]["rate"]["state"] == "TELEMETRY_ERR"
    for desk in tg.APEX_DESKS:
        assert desk in res.reply_text


def test_84_secret_token_and_0x_address_redaction_everywhere(tmp_path: Path):
    fake_tg_tok = "123456789:" + "A" * 35
    fake_addr = "0x" + "1a2b" * 10
    fake_priv = "0x" + "de" * 32
    fake_bearer = "Bearer " + "z" * 24
    fake_rpc = "https://mainnet.alchemy.com/v2/" + "secretpath1234567890"
    raw = f"tok={fake_tg_tok} addr={fake_addr} pk={fake_priv} {fake_bearer} rpc={fake_rpc}"

    cleaned = tg.scrub_sensitive_text(raw, extra_secrets=(fake_tg_tok,))
    assert fake_tg_tok not in cleaned
    assert fake_addr not in cleaned
    assert fake_priv not in cleaned
    assert "z" * 24 not in cleaned
    assert "secretpath1234567890" not in cleaned
    assert "0x[REDACTED_ADDR]" in cleaned

    # Also verify status.json containing an address gets scrubbed in /status reply
    trend_st = tmp_path / "state" / "paper" / "desks" / "trend" / "status.json"
    trend_st.parent.mkdir(parents=True, exist_ok=True)
    trend_st.write_text(json.dumps({"state": f"WALLET_{fake_addr}", "pnl_usd": "10.00"}), encoding="utf-8")

    bot = tg.TelegramKillSwitchBot(tg.KillSwitchConfig(root=tmp_path, owner_chat_id=OWNER_CHAT, bot_token=fake_tg_tok))
    res = bot.handle_update(_make_update(1, "/status"), now_s=T0_S)
    assert res.reply_text is not None
    assert fake_addr not in res.reply_text
    assert fake_tg_tok not in res.reply_text


def test_85_tap_approval_valid_within_ttl_and_rejects_replay(tmp_path: Path):
    bot = tg.TelegramKillSwitchBot(tg.KillSwitchConfig(root=tmp_path, owner_chat_id=OWNER_CHAT))
    bot.register_tap_request(
        request_id="tap_ok_01",
        desk_id="carry",
        notional_usd=D("25000"),
        summary="High-size carry shift",
        created_at_s=T0_S - 20,
        ttl_s=60,
    )
    r1 = bot.handle_update(_make_update(1, "/approve_tap tap_ok_01"), now_s=T0_S)
    assert r1.ok is True and r1.code == "TAP_APPROVED"

    # Replaying /approve_tap on already decided request fails closed
    r2 = bot.handle_update(_make_update(2, "/approve_tap tap_ok_01"), now_s=T0_S)
    assert r2.ok is False and r2.code == "TAP_ALREADY_DECIDED"


def test_86_tap_approval_fails_closed_on_expired_unknown_and_bad_syntax(tmp_path: Path):
    bot = tg.TelegramKillSwitchBot(tg.KillSwitchConfig(root=tmp_path, owner_chat_id=OWNER_CHAT))
    bot.register_tap_request(
        request_id="tap_exp_01",
        desk_id="meme",
        notional_usd=D("12000"),
        summary="Expired tap",
        created_at_s=T0_S - 61,
        ttl_s=60,
    )
    r_exp = bot.handle_update(_make_update(1, "/approve_tap tap_exp_01"), now_s=T0_S)
    r_unk = bot.handle_update(_make_update(2, "/approve_tap tap_missing"), now_s=T0_S)
    r_bad = bot.handle_update(_make_update(3, "/approve_tap ../bad"), now_s=T0_S)
    assert r_exp.ok is False and r_exp.code == "TAP_EXPIRED"
    assert r_unk.ok is False and r_unk.code == "TAP_NOT_FOUND"
    assert r_bad.ok is False and r_bad.code == "INVALID_REQUEST_ID"


def test_87_tap_approval_blocked_when_halt_active_but_reject_still_works(tmp_path: Path):
    bot = tg.TelegramKillSwitchBot(tg.KillSwitchConfig(root=tmp_path, owner_chat_id=OWNER_CHAT))
    bot.register_tap_request(
        request_id="tap_halt_01",
        desk_id="carry",
        notional_usd=D("20000"),
        summary="Carry tap",
        created_at_s=T0_S - 5,
        ttl_s=60,
    )
    bot.handle_update(_make_update(1, "/halt carry"), now_s=T0_S)
    r_app = bot.handle_update(_make_update(2, "/approve_tap tap_halt_01"), now_s=T0_S)
    assert r_app.ok is False and r_app.code == "TAP_BLOCKED_BY_HALT"

    # Rejecting a tap is risk-reducing and succeeds even while halted
    r_rej = bot.handle_update(_make_update(3, "/reject_tap tap_halt_01"), now_s=T0_S)
    assert r_rej.ok is True and r_rej.code == "TAP_REJECTED"


def test_88_injectable_transport_poll_once_replies_only_to_owner(tmp_path: Path):
    calls: list[tuple[str, dict[str, Any]]] = []
    updates = [
        _make_update(10, "/status", chat_id=ATTACKER_CHAT),
        _make_update(11, "/halt meme", chat_id=OWNER_CHAT),
    ]

    def fake_transport(method: str, payload: Mapping[str, Any], _timeout: float) -> Mapping[str, Any]:
        calls.append((method, dict(payload)))
        if method == "getUpdates":
            return {"ok": True, "result": updates}
        if method == "sendMessage":
            return {"ok": True, "result": {"message_id": 1}}
        raise AssertionError(method)

    bot = tg.TelegramKillSwitchBot(tg.KillSwitchConfig(root=tmp_path, owner_chat_id=OWNER_CHAT), transport=fake_transport)
    results = bot.poll_once(now_s=T0_S)
    assert [r.code for r in results] == ["AUTH_DENIED", "DESK_HALT_WRITTEN"]
    sent = [p for m, p in calls if m == "sendMessage"]
    assert len(sent) == 1
    assert sent[0]["chat_id"] == OWNER_CHAT


def test_89_transport_error_scrubs_bot_token(tmp_path: Path):
    secret_tok = "987654321:" + "B" * 35

    def failing_transport(_method: str, _payload: Mapping[str, Any], _timeout: float) -> Mapping[str, Any]:
        raise RuntimeError(f"POST https://api.telegram.org/bot{secret_tok}/getUpdates failed")

    bot = tg.TelegramKillSwitchBot(
        tg.KillSwitchConfig(root=tmp_path, owner_chat_id=OWNER_CHAT, bot_token=secret_tok),
        transport=failing_transport,
    )
    with pytest.raises(tg.KillSwitchError) as exc:
        bot.poll_once(now_s=T0_S)
    assert exc.value.code == "POLL_FAILED"
    assert secret_tok not in str(exc.value)


def test_90_cli_check_config_and_dry_run_sim(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    rc_ok = tg.main(["--check-config", "--root", str(tmp_path), "--owner-chat-id", str(OWNER_CHAT)])
    assert rc_ok == 0
    out_ok = json.loads(capsys.readouterr().out)
    assert out_ok["ok"] is True
    assert out_ok["config"]["per_trade_approval_enabled"] is False

    rc_bad = tg.main(["--check-config", "--root", str(tmp_path), "--owner-chat-id", "*"])
    assert rc_bad == 2
    out_bad = json.loads(capsys.readouterr().out)
    assert out_bad["ok"] is False and out_bad["code"] == "INVALID_OWNER_CHAT_ID"

    rc_sim = tg.main(["--dry-run-sim"])
    assert rc_sim == 0
    out_sim = json.loads(capsys.readouterr().out)
    assert out_sim["global_halt_written"] is True
    assert out_sim["all_managed_targets_halted"] is True
    assert out_sim["mainnet_armed_touched"] is False
    assert out_sim["codes"] == [
        "AUTH_DENIED",
        "STALE_MESSAGE",
        "STATUS_OK",
        "INVALID_DESK_ID",
        "DESK_HALT_WRITTEN",
        "REPLAY_UPDATE_ID",
        "GLOBAL_HALT_WRITTEN",
        "COMMAND_FORBIDDEN_NEVER_ARMS_MAINNET",
        "TAP_EXPIRED",
    ]


def test_91_couplings_cli_offline_sample_runs_cleanly(capsys: pytest.CaptureFixture[str]):
    rc = mce.main(["--offline-sample", "--prove-causality"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["snapshot"]["evaluated_count"] == 15
    assert payload["causality"]["causal_ok"] is True
    assert payload["causality"]["suffix_perturbed"] is True

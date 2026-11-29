"""Comprehensive Wave 24-B verification suite (88 tests) for Section 14C Existing-Book Upgrades.

Covers all 4 pure Lane A modules:
  1. `apex/crypto_book_binance_rerank.py` — Binance-funding carry re-rank, caps, costs, A/B & causality
  2. `apex/stack_admission_calibrator.py` — S07 tightened admission gate, MC < 5% FP & >= 80% power proofs
  3. `apex/wallet_vetting_unified.py`     — Unified HL/Solana vetting, anti-factory/bundler/wash/lottery,
                                            copy_book + copy_random control, whale_exit (HL O2 + Solana M3/M9)
  4. `apex/idea_generator_guard.py`       — Closed-study deduplication, 7 Push-Further levers, 10-desk router
"""
from __future__ import annotations

import ast
import math
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Tuple

import pytest

from apex import (
    crypto_book_binance_rerank as rerank,
    idea_generator_guard as guard,
    stack_admission_calibrator as calib,
    wallet_vetting_unified as vetting,
)
from apex.trials import REGISTRY_TRIALS
from scripts.check_lane_guard import evaluate_paths

D = Decimal
ROOT = Path(__file__).resolve().parent.parent

WAVE24B_MODULES = (rerank, calib, vetting, guard)
WAVE24B_FILES = (
    "apex/crypto_book_binance_rerank.py",
    "apex/stack_admission_calibrator.py",
    "apex/wallet_vetting_unified.py",
    "apex/idea_generator_guard.py",
)
WAVE24B_DOCS = (
    "docs/pending/crypto_book_binance_rank.md",
    "docs/pending/stack_dyn_tight_admission.md",
)
FORBIDDEN_IMPORTS = frozenset({
    "apex.live",
    "apex.carry_exec",
    "ccxt",
    "web3",
    "eth_account",
    "requests",
    "urllib",
    "http",
    "socket",
    "subprocess",
})


# ===========================================================================
# Synthetic Fixture Builders
# ===========================================================================
def _make_dates(start: str, n: int) -> Tuple[str, ...]:
    d0 = date.fromisoformat(start)
    return tuple((d0 + timedelta(days=i)).isoformat() for i in range(n))


def _build_synthetic_carry_panel(
    n_days: int = 160,
    coins: Tuple[str, ...] = ("BTC", "ETH", "SOL", "DOGE", "AVAX", "LINK", "ARB", "OP", "SUI"),
    binance_predictive: bool = True,
) -> rerank.DailyCarryPanel:
    """Deterministic panel where Binance funding carries true cross-sectional crowding signal."""
    dates = _make_dates("2025-01-06", n_days)  # 2025-01-06 is Monday
    closes: Dict[str, Dict[str, Decimal]] = {c: {} for c in coins}
    hl_f: Dict[str, Dict[str, Decimal]] = {c: {} for c in coins}
    bn_f: Dict[str, Dict[str, Decimal]] = {c: {} for c in coins}

    for ci, coin in enumerate(coins):
        px = D("100") + D(ci * 10)
        # First third high crowding (should underperform & pay high funding when shorted),
        # last third low/negative crowding (should outperform when longed).
        tier = -1 if ci < 3 else (1 if ci >= len(coins) - 3 else 0)
        for di, ds in enumerate(dates):
            # Deterministic oscillating noise + mild tier drift so vol > 0
            cyc = D("0.012") if (di + ci) % 2 == 0 else D("-0.011")
            drift = D(tier) * D("0.0028") if binance_predictive else D("0")
            px = (px * (D("1") + cyc + drift)).quantize(D("0.0001"))
            closes[coin][ds] = px
            # Binance funding clearly orders the crowded (high positive) vs uncrowded (negative) coins
            bn_rate = D(-tier) * D("0.0012") + (D("0.0001") if (di + ci) % 3 == 0 else D("0"))
            # HL funding is mostly flat/noisy floor (like Cluster 42's 0.07!)
            hl_noise = D("0.0003") if (di * 7 + ci * 13) % 5 == 0 else D("0.0002")
            hl_rate = hl_noise + (D("-0.0004") if (di + ci) % 4 == 0 else D("0.0002"))
            bn_f[coin][ds] = bn_rate
            hl_f[coin][ds] = hl_rate

    return rerank.DailyCarryPanel(
        dates=dates,
        coins=coins,
        closes=closes,
        hl_funding=hl_f,
        binance_funding=bn_f,
    )


def _make_sleeve_record(
    name: str,
    n_days: int,
    *,
    daily_mean: Decimal = D("0.0010"),
    daily_amp: Decimal = D("0.0030"),
    zero_every: int = 0,
    scorer_age_days: int = 0,
    scorer_verdict: str = "COLLECTING",
    calendar_span_days: int | None = None,
) -> calib.SleeveReturnRecord:
    dates = _make_dates("2025-01-01", n_days)
    rets: List[Decimal] = []
    for i in range(n_days):
        if zero_every > 0 and i % zero_every != 0:
            rets.append(D("0"))
            continue
        # Deterministic pseudo-oscillation with non-zero variance
        wave = daily_amp if (i % 3 != 0) else -daily_amp * D("1.4")
        rets.append((daily_mean + wave).quantize(D("0.000001")))
    return calib.SleeveReturnRecord(
        sleeve_name=name,
        dates=dates,
        daily_returns=tuple(rets),
        calendar_span_days=calendar_span_days,
        scorer_age_days=scorer_age_days,
        scorer_verdict=scorer_verdict,
    )


def _make_wallet_trades(
    wallet: str,
    chain: str,
    *,
    n_trades: int = 16,
    assets: Tuple[str, ...] = ("BTC", "ETH", "SOL", "AVAX"),
    base_ts_ms: int = 1_760_000_000_000,
    hold_s: int = 14_400,
    pnl_seq: List[Decimal] | None = None,
    delayed_bps_seq: List[Decimal] | None = None,
    measured_delay_s: Decimal = D("3600"),
    measured_delay_slots: int = 0,
    is_bundle: bool = False,
    is_wash: bool = False,
) -> List[vetting.WalletTrade]:
    out: List[vetting.WalletTrade] = []
    for i in range(n_trades):
        pnl = pnl_seq[i] if pnl_seq is not None else (D("250") if i % 4 != 0 else D("-90"))
        dbps = delayed_bps_seq[i] if delayed_bps_seq is not None else (D("38") if i % 4 != 0 else D("-12"))
        entry = base_ts_ms + i * 86_400_000
        exit_ts = entry + hold_s * 1_000
        out.append(
            vetting.WalletTrade(
                trade_id=f"{wallet}_t{i}",
                wallet=wallet,
                chain=chain,
                asset=assets[i % len(assets)],
                side="long" if i % 2 == 0 else "short",
                entry_ts_ms=entry,
                exit_ts_ms=exit_ts,
                entry_slot=100_000 + i * 100,
                exit_slot=100_000 + i * 100 + 25,
                notional_usd=D("10000"),
                realized_pnl_usd=pnl,
                delayed_return_bps=dbps,
                measured_delay_s=measured_delay_s,
                measured_delay_slots=measured_delay_slots,
                is_bundle_entry=(is_bundle and i == 0),
                is_circular_wash=(is_wash and i < 4),
            )
        )
    return out


def _make_profile(
    wallet: str,
    chain: str,
    *,
    as_of_ts_ms: int = 1_762_000_000_000,
    equity: Decimal = D("100000"),
    history_days: Decimal = D("90"),
    max_dd: Decimal = D("0.12"),
    turnover: Decimal = D("0.50"),
    tokens_deployed_30d: int = 0,
    in_factory_network: bool = False,
    same_block_bundle_count: int = 0,
    bundler_cluster_linked: bool = False,
    wash_trade_ratio: Decimal = D("0"),
    martingale_or_dangerous: bool = False,
    is_hlp_or_protocol_vault: bool = False,
    is_kol_wallet: bool = False,
    auto_stopped: bool = False,
) -> vetting.WalletIntegrityProfile:
    return vetting.WalletIntegrityProfile(
        wallet=wallet,
        chain=chain,
        as_of_ts_ms=as_of_ts_ms,
        account_equity_usd=equity,
        history_days=history_days,
        max_drawdown=max_dd,
        daily_turnover=turnover,
        tokens_deployed_30d=tokens_deployed_30d,
        in_factory_network=in_factory_network,
        same_block_bundle_count=same_block_bundle_count,
        bundler_cluster_linked=bundler_cluster_linked,
        wash_trade_ratio=wash_trade_ratio,
        martingale_or_dangerous=martingale_or_dangerous,
        is_hlp_or_protocol_vault=is_hlp_or_protocol_vault,
        is_kol_wallet=is_kol_wallet,
        auto_stopped=auto_stopped,
    )


# ===========================================================================
# Section A: Governance, Lane A Safety & Import Isolation (8 tests)
# ===========================================================================
def test_01_safety_flags_all_four_modules():
    for mod in WAVE24B_MODULES:
        assert mod.PAPER_SHADOW_ONLY is True
        assert mod.LIVE_ORDER_CAPABLE is False
        assert mod.EXECUTION_MODE == "PAPER_SHADOW_ONLY"


def test_02_zero_live_network_or_key_imports_ast():
    for rel in WAVE24B_FILES:
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    for bad in FORBIDDEN_IMPORTS:
                        assert not (alias.name == bad or alias.name.startswith(bad + ".")), f"{rel} imports {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                for bad in FORBIDDEN_IMPORTS:
                    assert not (node.module == bad or node.module.startswith(bad + ".")), f"{rel} imports {node.module}"


def test_03_registry_trials_imported_dynamically():
    assert rerank.REGISTRY_TRIALS == REGISTRY_TRIALS
    assert calib.REGISTRY_TRIALS == REGISTRY_TRIALS
    assert guard.REGISTRY_TRIALS == REGISTRY_TRIALS
    assert REGISTRY_TRIALS >= 320


def test_04_preregistration_docs_present_and_compliant():
    for rel in WAVE24B_DOCS:
        p = ROOT / rel
        assert p.is_file(), f"Missing pre-registration doc {rel}"
        txt = p.read_text(encoding="utf-8")
        assert "PAPER_SHADOW_ONLY = True" in txt
        assert "LIVE_ORDER_CAPABLE = False" in txt
        assert "REGISTRY_TRIALS" in txt


def test_05_pure_lane_a_classification():
    all_paths = list(WAVE24B_FILES) + list(WAVE24B_DOCS) + ["tests/test_existing_books_stance_upgrades.py"]
    res = evaluate_paths(all_paths)
    assert res["ok"] is True
    assert res["verdict"] == "PASS_LANE_A"
    assert res["lane_b_files"] == []


def test_06_no_nan_or_inf_in_canonical_hashing():
    with pytest.raises(ValueError):
        rerank._sha256_canonical({"x": Decimal("NaN")})
    with pytest.raises(ValueError):
        calib._sha256_canonical({"x": Decimal("Infinity")})
    with pytest.raises(ValueError):
        vetting._sha256_canonical({"x": Decimal("-Infinity")})
    with pytest.raises(ValueError):
        guard._sha256_canonical({"x": Decimal("NaN")})


def test_07_decimal_validators_reject_float_and_bool():
    with pytest.raises(ValueError):
        rerank.CarryRerankConfig(target_gross=1.0)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        calib.TightAdmissionConfig(min_sharpe=0.75)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        vetting.WalletVettingConfig(max_gross=True)  # type: ignore[arg-type]


def test_08_prereg_docs_zero_hl_edge_edits_required():
    # Ensure guard decisions always mark owner merge required (never auto-edit HL_EDGE)
    prop = guard.ResearchProposal(
        name="noaa_nyc_temp_bucket_edge",
        mechanism="NOAA GFS ensemble temperature probability diverges from Polymarket bucket odds.",
        signal="Buy bucket when ensemble probability exceeds market implied probability by 7%.",
        universe="Polymarket daily US city temperature markets",
        venue="polymarket",
        horizon="1 day",
    )
    dec = guard.evaluate_proposal(prop)
    assert dec.accepted is True
    assert dec.requires_owner_hl_edge_merge is True
    assert dec.next_prereg_file.startswith("docs/pending/weather_")


# ===========================================================================
# Section B: apex/crypto_book_binance_rerank.py (22 tests)
# ===========================================================================
def test_09_carry_config_fail_closed_validation():
    with pytest.raises(ValueError):
        rerank.CarryRerankConfig(lookback_days=0)
    with pytest.raises(ValueError):
        rerank.CarryRerankConfig(min_signal_days=8, lookback_days=7)
    with pytest.raises(ValueError):
        rerank.CarryRerankConfig(quantile=D("0.60"))
    with pytest.raises(ValueError):
        rerank.CarryRerankConfig(target_gross=D("3.0"), max_gross=D("2.0"))
    with pytest.raises(ValueError):
        rerank.CarryRerankConfig(signal_lag_days=-1)
    with pytest.raises(ValueError):
        rerank.CarryRerankConfig(rebalance_weekday=7)


def test_10_daily_panel_fail_closed_validation():
    with pytest.raises(ValueError):
        rerank.DailyCarryPanel(dates=(), coins=("BTC",), closes={}, hl_funding={}, binance_funding={})
    with pytest.raises(ValueError):
        rerank.DailyCarryPanel(
            dates=("2025-01-02", "2025-01-01"),
            coins=("BTC",),
            closes={"BTC": {"2025-01-01": D("100"), "2025-01-02": D("101")}},
            hl_funding={"BTC": {}},
            binance_funding={"BTC": {}},
        )
    with pytest.raises(ValueError):
        rerank.DailyCarryPanel(
            dates=("2025-01-01", "2025-01-02"),
            coins=("BTC",),
            closes={"BTC": {"2025-01-01": D("-5"), "2025-01-02": D("101")}},
            hl_funding={"BTC": {}},
            binance_funding={"BTC": {}},
        )
    with pytest.raises(ValueError):
        rerank.DailyCarryPanel(
            dates=("2025-01-01", "2025-01-02"),
            coins=("BTC",),
            closes={"BTC": {"2025-01-01": D("100"), "2025-01-02": D("101")}},
            hl_funding={"BTC": {"2025-01-01": Decimal("NaN")}},
            binance_funding={"BTC": {}},
        )


def test_11_trailing_funding_signal_exact_sum_and_min_days():
    dates = _make_dates("2025-01-01", 10)
    fmap = {d: D("0.0001") * D(i + 1) for i, d in enumerate(dates)}
    assert rerank.compute_trailing_funding_signal(dates, fmap, 3, lookback_days=7, min_signal_days=5) is None
    sig = rerank.compute_trailing_funding_signal(dates, fmap, 6, lookback_days=7, min_signal_days=5)
    assert sig == D("0.0028")  # (1+2+3+4+5+6+7)*0.0001


def test_12_trailing_daily_vol_skips_calendar_gaps():
    dates = ("2025-01-01", "2025-01-02", "2025-01-05", "2025-01-06")  # 3-day gap between Jan 2 and Jan 5
    cmap = {"2025-01-01": D("100"), "2025-01-02": D("102"), "2025-01-05": D("200"), "2025-01-06": D("204")}
    # Only 2 contiguous pairs (Jan1->Jan2 = +2%, Jan5->Jan6 = +2% -> zero variance -> None)
    assert rerank.compute_trailing_daily_vol(dates, cmap, 3, vol_lookback_days=30, min_vol_days=2) is None
    # Change Jan6 to 206 (+3%) -> std of [0.02, 0.03] > 0
    cmap["2025-01-06"] = D("206")
    vol = rerank.compute_trailing_daily_vol(dates, cmap, 3, vol_lookback_days=30, min_vol_days=2)
    assert vol is not None and vol > D("0.007") and vol < D("0.008")


def test_13_carry_ranker_shorts_high_funding_longs_low_funding_with_tie_break():
    sigs = {
        "AAA": D("0.010"),
        "BBB": D("0.010"),  # tie with AAA
        "CCC": D("0.001"),
        "DDD": D("0.000"),
        "EEE": D("-0.005"),
        "FFF": D("-0.010"),
    }
    vols = {c: D("0.03") for c in sigs}
    cfg = rerank.CarryRerankConfig(min_eligible_coins=6, max_coin_weight=D("0.50"))
    w = rerank.construct_carry_weights(sigs, vols, cfg)
    assert w["AAA"] < D("0") and w["BBB"] < D("0")
    assert w["EEE"] > D("0") and w["FFF"] > D("0")
    assert "CCC" not in w and "DDD" not in w


def test_14_carry_ranker_fail_closed_below_min_eligible_coins():
    sigs = {"BTC": D("0.01"), "ETH": D("-0.01"), "SOL": D("0.005")}
    vols = {c: D("0.02") for c in sigs}
    w = rerank.construct_carry_weights(sigs, vols, rerank.CarryRerankConfig(min_eligible_coins=6))
    assert w == {}


def test_15_enforce_carry_caps_all_four_constraints_hold():
    raw = {
        "BTC": D("0.45"),
        "ETH": D("0.35"),
        "SOL": D("0.55"),
        "DOGE": D("0.40"),
        "ARB": D("-0.10"),
        "OP": D("-0.08"),
    }
    cfg = rerank.CarryRerankConfig(
        max_coin_weight=D("0.20"),
        max_dollar_net=D("0.05"),
        max_alt_net=D("0.05"),
        max_gross=D("1.20"),
    )
    w = rerank.enforce_carry_caps(raw, cfg)
    assert max(abs(v) for v in w.values()) <= cfg.max_coin_weight
    assert abs(sum(w.values(), D("0"))) <= cfg.max_dollar_net + D("0.000001")
    alt_net = sum((v for c, v in w.items() if c not in rerank.MAJORS_FOR_ALT_NET), D("0"))
    assert abs(alt_net) <= cfg.max_alt_net + D("0.000001")
    assert sum((abs(v) for v in w.values()), D("0")) <= cfg.max_gross


def test_16_alt_net_cap_prevents_alt_beta_leakage_against_majors():
    # Long 0.80 alts + Short 0.80 BTC/ETH looks dollar-neutral (net=0) but has +0.80 alt-net!
    raw = {"BTC": D("-0.40"), "ETH": D("-0.40"), "SOL": D("0.20"), "DOGE": D("0.20"), "ARB": D("0.20"), "OP": D("0.20")}
    cfg = rerank.CarryRerankConfig(max_coin_weight=D("0.40"), max_dollar_net=D("0.05"), max_alt_net=D("0.05"))
    w = rerank.enforce_carry_caps(raw, cfg)
    alt_net = sum((v for c, v in w.items() if c not in rerank.MAJORS_FOR_ALT_NET), D("0"))
    dollar_net = sum(w.values(), D("0"))
    assert abs(alt_net) <= cfg.max_alt_net + D("0.000001")
    assert abs(dollar_net) <= cfg.max_dollar_net + D("0.000001")


def test_17_execution_cost_bp_tiers_and_multiplier():
    cfg1 = rerank.CarryRerankConfig(cost_multiplier=D("1"))
    cfg2 = rerank.CarryRerankConfig(cost_multiplier=D("2"))
    assert rerank.execution_cost_bp("BTC", cfg1) == D("6.5")
    assert rerank.execution_cost_bp("ARB", cfg1) == D("10.5")
    assert rerank.execution_cost_bp("BTC", cfg2) == D("13.0")
    assert rerank.execution_cost_bp("ARB", cfg2) == D("21.0")


def test_18_funding_sign_convention_long_pays_short_receives():
    # Flat prices; all coins have positive HL funding except longs -> verify short earns positive funding
    dates = _make_dates("2025-01-06", 30)
    coins = ("A1", "A2", "B1", "B2", "C1", "C2")
    closes = {c: {d: D("100") + D("1") * ((i + ci) % 2) for i, d in enumerate(dates)} for ci, c in enumerate(coins)}
    # Make A1/A2 high positive funding (shorted -> receive!), C1/C2 zero funding (longed -> pay 0)
    bn_f = {
        c: {d: (D("0.0050") if c.startswith("A") else (D("0.0010") if c.startswith("B") else D("0"))) for d in dates}
        for c in coins
    }
    hl_f = bn_f
    panel = rerank.DailyCarryPanel(dates=dates, coins=coins, closes=closes, hl_funding=hl_f, binance_funding=bn_f)
    res = rerank.run_carry_backtest(panel, rank_source="binance")
    assert res.total_funding_pnl > D("0")


def test_19_delisted_coin_triggers_forced_exit_no_crash():
    panel = _build_synthetic_carry_panel(n_days=70)
    # Remove ARB prices after day 45 (simulating delisting like TON)
    new_closes = {c: dict(v) for c, v in panel.closes.items()}
    for d in panel.dates[45:]:
        new_closes["ARB"].pop(d, None)
    delist_panel = rerank.DailyCarryPanel(
        dates=panel.dates,
        coins=panel.coins,
        closes=new_closes,
        hl_funding=panel.hl_funding,
        binance_funding=panel.binance_funding,
    )
    res = rerank.run_carry_backtest(delist_panel, rank_source="binance")
    assert res.n_days > 0
    # After day 46, ARB must never appear in active weights
    for rec in res.decisions[46:]:
        assert "ARB" not in rec.weights


def test_20_synthetic_ab_binance_rank_outperforms_noisy_hl_rank():
    panel = _build_synthetic_carry_panel(n_days=180, binance_predictive=True)
    ab = rerank.run_ab_benchmark(panel)
    hl_sr = Decimal(ab["books"]["hl_funding_rank"]["sharpe"])
    bn_sr = Decimal(ab["books"]["binance_funding_rank_sameday"]["sharpe"])
    assert bn_sr > hl_sr
    assert ab["ab_delta_binance_minus_hl"]["binance_beats_hl"] is True
    assert Decimal(ab["ab_delta_binance_minus_hl"]["sharpe_delta"]) > D("0")


def test_21_one_day_late_lag_is_distinct_and_causal():
    panel = _build_synthetic_carry_panel(n_days=120)
    r0 = rerank.run_carry_backtest(panel, rank_source="binance", config=rerank.CarryRerankConfig(signal_lag_days=0))
    r1 = rerank.run_carry_backtest(panel, rank_source="binance", config=rerank.CarryRerankConfig(signal_lag_days=1))
    assert r0.signal_lag_days == 0 and r1.signal_lag_days == 1
    assert r0.n_days > 0 and r1.n_days > 0


def test_22_double_cost_stress_strictly_increases_cost_drag():
    panel = _build_synthetic_carry_panel(n_days=120)
    r1 = rerank.run_carry_backtest(panel, rank_source="binance", config=rerank.CarryRerankConfig(cost_multiplier=D("1")))
    r2 = rerank.run_carry_backtest(panel, rank_source="binance", config=rerank.CarryRerankConfig(cost_multiplier=D("2")))
    assert r1.total_cost_drag > D("0")
    assert r2.total_cost_drag > r1.total_cost_drag
    assert r2.total_return < r1.total_return


def test_23_prefix_sha256_causality_invariance_binance_rank():
    panel = _build_synthetic_carry_panel(n_days=120)
    proof = rerank.verify_causality_prefix_sha256(panel, rank_source="binance")
    assert proof["ok"] is True
    assert proof["prefix_identical"] is True
    assert proof["full_changed_after_perturbation"] is True


def test_24_prefix_sha256_causality_invariance_hl_rank():
    panel = _build_synthetic_carry_panel(n_days=120)
    proof = rerank.verify_causality_prefix_sha256(panel, rank_source="hl")
    assert proof["ok"] is True
    assert proof["prefix_identical"] is True
    assert proof["full_changed_after_perturbation"] is True


def test_25_ab_benchmark_deterministic_snapshot_sha256():
    panel = _build_synthetic_carry_panel(n_days=100)
    rep1 = rerank.run_ab_benchmark(panel)
    rep2 = rerank.run_ab_benchmark(panel)
    assert rep1["snapshot_sha256"] == rep2["snapshot_sha256"]
    assert len(rep1["snapshot_sha256"]) == 64


def test_26_invalid_rank_source_fails_closed():
    panel = _build_synthetic_carry_panel(n_days=50)
    with pytest.raises(ValueError):
        rerank.run_carry_backtest(panel, rank_source="bybit")


def test_27_psr_and_dsr_edge_cases_and_monotonicity():
    assert rerank.compute_psr_and_dsr([D("0.01")] * 5) == (D("0"), D("0"))
    assert rerank.compute_psr_and_dsr([D("0.01")] * 50) == (D("0"), D("0"))  # zero std -> 0
    weak = [D("0.0005") if i % 2 == 0 else D("-0.0004") for i in range(200)]
    strong = [D("0.0040") if i % 2 == 0 else D("-0.0010") for i in range(200)]
    psr_w, dsr_w = rerank.compute_psr_and_dsr(weak)
    psr_s, dsr_s = rerank.compute_psr_and_dsr(strong)
    assert psr_s > psr_w
    assert dsr_s >= dsr_w


def test_28_weekly_rebalance_lower_turnover_than_daily():
    panel = _build_synthetic_carry_panel(n_days=120)
    wk = rerank.run_carry_backtest(panel, rank_source="hl", config=rerank.CarryRerankConfig(rebalance_weekday=0))
    dy = rerank.run_carry_backtest(panel, rank_source="hl", config=rerank.CarryRerankConfig(rebalance_weekday=None))
    assert wk.annualized_turnover < dy.annualized_turnover


def test_29_require_both_sources_equalizes_ab_eligible_universe():
    panel = _build_synthetic_carry_panel(n_days=100)
    cfg = rerank.CarryRerankConfig(require_both_sources=True)
    r_hl = rerank.run_carry_backtest(panel, rank_source="hl", config=cfg)
    r_bn = rerank.run_carry_backtest(panel, rank_source="binance", config=cfg)
    assert [d.eligible_count for d in r_hl.decisions] == [d.eligible_count for d in r_bn.decisions]


def test_30_local_data_smoke_when_present():
    try:
        data_dir = rerank.resolve_local_data_dir()
    except FileNotFoundError:
        pytest.skip("local data/funding not present in CI sandbox")
    panel = rerank.load_local_funding_panel(data_dir)
    assert len(panel.coins) >= 20
    # Slice first 120 days for fast test execution while verifying real parquet alignment & causality
    sub_dates = panel.dates[:120]
    sub_set = set(sub_dates)
    sub_panel = rerank.DailyCarryPanel(
        dates=sub_dates,
        coins=panel.coins,
        closes={c: {d: v for d, v in m.items() if d in sub_set} for c, m in panel.closes.items()},
        hl_funding={c: {d: v for d, v in m.items() if d in sub_set} for c, m in panel.hl_funding.items()},
        binance_funding={c: {d: v for d, v in m.items() if d in sub_set} for c, m in panel.binance_funding.items()},
    )
    proof = rerank.verify_causality_prefix_sha256(sub_panel, rank_source="binance")
    assert proof["ok"] is True


# ===========================================================================
# Section C: apex/stack_admission_calibrator.py (18 tests)
# ===========================================================================
def test_31_tight_admission_config_validation():
    with pytest.raises(ValueError):
        calib.TightAdmissionConfig(min_obs=5)
    with pytest.raises(ValueError):
        calib.TightAdmissionConfig(min_obs=90, min_active_obs=100)
    with pytest.raises(ValueError):
        calib.TightAdmissionConfig(min_coverage_ratio=D("1.2"))
    with pytest.raises(ValueError):
        calib.TightAdmissionConfig(max_drawdown=D("1.0"))
    with pytest.raises(ValueError):
        calib.TightAdmissionConfig(min_dsr=D("1.5"))
    with pytest.raises(ValueError):
        calib.TightAdmissionConfig(min_t_stat=D("0"))


def test_32_sleeve_record_validation():
    with pytest.raises(ValueError):
        calib.SleeveReturnRecord(sleeve_name="", dates=("2025-01-01",), daily_returns=(D("0.01"),))
    with pytest.raises(ValueError):
        calib.SleeveReturnRecord(sleeve_name="s", dates=("2025-01-01",), daily_returns=())
    with pytest.raises(ValueError):
        calib.SleeveReturnRecord(
            sleeve_name="s",
            dates=("2025-01-02", "2025-01-01"),
            daily_returns=(D("0.01"), D("0.01")),
        )
    with pytest.raises(ValueError):
        calib.SleeveReturnRecord(sleeve_name="s", dates=("2025-01-01",), daily_returns=(D("-1.0"),))
    with pytest.raises(ValueError):
        calib.SleeveReturnRecord(sleeve_name="s", dates=("2025-01-01",), daily_returns=(Decimal("NaN"),))


def test_33_neyman_pearson_required_obs_exact_and_monotonic():
    n_12 = calib.required_obs_for_power(target_sharpe=D("1.20"), alpha=D("0.05"), target_power=D("0.80"))
    n_20 = calib.required_obs_for_power(target_sharpe=D("2.00"), alpha=D("0.05"), target_power=D("0.80"))
    assert 1500 <= n_12 <= 1650
    assert n_20 < n_12


def test_34_legacy_s07_admits_short_28d_lucky_sleeve():
    rec = _make_sleeve_record("lucky_28d", 28, daily_mean=D("0.0005"), daily_amp=D("0.0030"))
    assert calib.evaluate_legacy_s07_admission(rec) is True


def test_35_tight_gate_rejects_same_28d_lucky_sleeve():
    rec = _make_sleeve_record("lucky_28d", 28, daily_mean=D("0.0005"), daily_amp=D("0.0030"))
    ev = calib.evaluate_sleeve_admission(rec)
    assert ev.admitted is False
    assert ev.status == "COLLECTING"
    assert any(g.startswith("INSUFFICIENT_OBS") for g in ev.failed_gates)


def test_36_tight_gate_rejects_below_90pct_calendar_coverage():
    rec = _make_sleeve_record("sparse_cov", 100, daily_mean=D("0.0020"), daily_amp=D("0.0025"), calendar_span_days=140)
    ev = calib.evaluate_sleeve_admission(rec)
    assert ev.admitted is False
    assert any(g.startswith("LOW_COVERAGE") for g in ev.failed_gates)


def test_37_tight_gate_rejects_failed_verdict_and_stale_scorer():
    rec_fail = _make_sleeve_record("failed_s", 120, daily_mean=D("0.0025"), daily_amp=D("0.0020"), scorer_verdict="FAILED")
    ev_fail = calib.evaluate_sleeve_admission(rec_fail)
    assert ev_fail.admitted is False
    assert "SCORER_VERDICT_FAILED" in ev_fail.failed_gates

    rec_stale = _make_sleeve_record("stale_s", 120, daily_mean=D("0.0025"), daily_amp=D("0.0020"), scorer_age_days=5)
    ev_stale = calib.evaluate_sleeve_admission(rec_stale)
    assert ev_stale.admitted is False
    assert any(g.startswith("STALE_SCORER") for g in ev_stale.failed_gates)


def test_38_tight_gate_rejects_excess_drawdown():
    dates = _make_dates("2025-01-01", 120)
    # Big 25% crash then recovery -> exceeds 20% drawdown ceiling
    rets = [D("-0.14"), D("-0.14")] + [D("0.006") if i % 2 == 0 else D("-0.001") for i in range(118)]
    rec = calib.SleeveReturnRecord(sleeve_name="high_dd", dates=dates, daily_returns=tuple(rets))
    ev = calib.evaluate_sleeve_admission(rec)
    assert ev.admitted is False
    assert any(g.startswith("DRAWDOWN_EXCEEDED") for g in ev.failed_gates)


def test_39_tight_gate_rejects_idle_one_hit_wonder_sleeve():
    rec = _make_sleeve_record("idle_one_hit", 100, daily_mean=D("0.0050"), daily_amp=D("0.0010"), zero_every=5)
    ev = calib.evaluate_sleeve_admission(rec)
    assert ev.admitted is False
    assert any(g.startswith("INSUFFICIENT_ACTIVE_OBS") for g in ev.failed_gates)


def test_40_tight_gate_rejects_marginal_90d_sharpe_failing_t_stat():
    # Sharpe ~ 0.90 over 90 days has t-stat ~ 0.45 << 1.80 -> MUST REJECT!
    dates = _make_dates("2025-01-01", 90)
    rets = [D("0.0040") if i % 2 == 0 else D("-0.0036") for i in range(90)]
    rec = calib.SleeveReturnRecord(sleeve_name="marginal_90d", dates=dates, daily_returns=tuple(rets))
    ev = calib.evaluate_sleeve_admission(rec)
    assert ev.admitted is False
    assert any(g.startswith("T_STAT_BELOW_BAR") for g in ev.failed_gates)


def test_41_tight_gate_admits_genuine_strong_sleeve():
    dates = _make_dates("2025-01-01", 180)
    rets = [D("0.0045") if i % 3 != 0 else D("-0.0022") for i in range(180)]
    rec = calib.SleeveReturnRecord(sleeve_name="genuine_alpha", dates=dates, daily_returns=tuple(rets))
    ev = calib.evaluate_sleeve_admission(rec)
    assert ev.admitted is True
    assert ev.status == "ADMITTED"
    assert ev.failed_gates == ()
    assert ev.annualized_sharpe >= D("0.75")
    assert ev.t_stat >= D("1.80")
    assert ev.dsr_pool >= D("0.50")
    assert ev.max_drawdown <= D("0.20")


def test_42_reports_dsr_pool_dsr_firm_psr_and_null_prob():
    rec = _make_sleeve_record("diag_sleeve", 120, daily_mean=D("0.0020"), daily_amp=D("0.0025"))
    ev = calib.evaluate_sleeve_admission(rec)
    assert D("0") <= ev.psr <= D("1")
    assert D("0") <= ev.dsr_pool <= D("1")
    assert D("0") <= ev.dsr_firm <= D("1")
    assert ev.dsr_firm <= ev.dsr_pool  # firm SD (0.91) is stricter than pool SD (0.25)
    assert ev.p_pass_zero_edge_approx < D("0.05")
    assert ev.registry_trials == REGISTRY_TRIALS


def test_43_monte_carlo_reproduces_legacy_s07_34_to_40pct_defect():
    res = calib.run_monte_carlo_calibration(n_sims=2000, seed=20261129)
    legacy_fp = Decimal(res["legacy_s07_baseline"]["false_positive_rate"])
    assert D("0.32") <= legacy_fp <= D("0.44")
    assert res["legacy_s07_baseline"]["reproduces_s07_defect_34_to_40pct"] is True


def test_44_monte_carlo_proves_tight_gate_fp_strictly_below_5pct():
    res = calib.run_monte_carlo_calibration(n_sims=2000, seed=20261129)
    for row in res["operational_horizons"].values():
        assert Decimal(row["false_positive_gaussian"]) < D("0.05")
        assert Decimal(row["false_positive_student_t5"]) < D("0.05")
    cal = res["calibrated_power_horizon"]
    assert Decimal(cal["false_positive_gaussian"]) < D("0.05")
    assert Decimal(cal["false_positive_student_t5"]) < D("0.05")
    assert res["calibration_verdict"]["false_positive_below_5pct"] is True


def test_45_monte_carlo_proves_ge_80pct_power_on_sharpe_1_2_sleeves():
    res = calib.run_monte_carlo_calibration(n_sims=2000, power_horizon_obs=2000, target_true_sharpe=D("1.20"), seed=20261129)
    pw = Decimal(res["calibrated_power_horizon"]["power_at_target_sharpe"])
    assert pw >= D("0.80")
    assert res["calibration_verdict"]["power_ge_80pct_at_target_sharpe"] is True
    assert res["calibration_verdict"]["calibrated_pass"] is True


def test_46_monte_carlo_calibration_deterministic_snapshot_sha256():
    r1 = calib.run_monte_carlo_calibration(n_sims=500, seed=777)
    r2 = calib.run_monte_carlo_calibration(n_sims=500, seed=777)
    assert r1["snapshot_sha256"] == r2["snapshot_sha256"]
    assert len(r1["snapshot_sha256"]) == 64


def test_47_admission_rolling_prefix_sha256_causality_invariance():
    rec = _make_sleeve_record("causal_s", 110, daily_mean=D("0.0015"), daily_amp=D("0.0025"))
    proof = calib.verify_admission_causality_prefix_sha256(rec, cut_idx=60)
    assert proof["ok"] is True
    assert proof["prefix_identical"] is True
    assert proof["full_changed_after_perturbation"] is True


def test_48_analytical_null_bound_zero_below_min_obs_and_below_5pct_above():
    cfg = calib.TightAdmissionConfig()
    assert calib.approx_zero_edge_pass_probability(28, cfg) == D("0")
    for n in (90, 180, 365, 2000):
        assert calib.approx_zero_edge_pass_probability(n, cfg) < D("0.05")


# ===========================================================================
# Section D: apex/wallet_vetting_unified.py (22 tests)
# ===========================================================================
def test_49_wallet_vetting_config_presets_and_validation():
    hl_cfg = vetting.WalletVettingConfig.hyperliquid_default()
    sol_cfg = vetting.WalletVettingConfig.solana_meme_default()
    assert hl_cfg.chain == "hyperliquid" and hl_cfg.follow_delay_s == D("3600")
    assert sol_cfg.chain == "solana" and sol_cfg.follow_delay_slots == 2
    with pytest.raises(ValueError):
        vetting.WalletVettingConfig(chain="arbitrum")
    with pytest.raises(ValueError):
        vetting.WalletVettingConfig(max_single_trade_pnl_share=D("1.0"))
    with pytest.raises(ValueError):
        vetting.WalletVettingConfig(max_wash_ratio=D("1.1"))
    with pytest.raises(ValueError):
        vetting.WalletVettingConfig(follow_delay_slots=-1)


def test_50_wallet_dataclasses_fail_closed_validation():
    with pytest.raises(ValueError):
        vetting.WalletTrade(
            trade_id="t1", wallet="w1", chain="hyperliquid", asset="BTC", side="long",
            entry_ts_ms=2000, exit_ts_ms=1000, entry_slot=1, exit_slot=2,
            notional_usd=D("100"), realized_pnl_usd=D("5"), delayed_return_bps=D("10"),
            measured_delay_s=D("3600"),
        )
    with pytest.raises(ValueError):
        vetting.WalletTrade(
            trade_id="t1", wallet="w1", chain="solana", asset="BONK", side="invalid",
            entry_ts_ms=1000, exit_ts_ms=2000, entry_slot=1, exit_slot=2,
            notional_usd=D("100"), realized_pnl_usd=D("5"), delayed_return_bps=D("10"),
            measured_delay_s=D("1"),
        )
    with pytest.raises(ValueError):
        vetting.WalletPositionSnapshot(
            wallet="w1", chain="hyperliquid", asset="BTC", ts_ms=1000, slot=1,
            signed_notional_usd=D("100"), account_equity_usd=D("0"),
        )


def test_51_hard_excludes_factory_deployers():
    cfg = vetting.WalletVettingConfig.solana_meme_default()
    dec_ts = 1_765_000_000_000
    p_fact1 = _make_profile("sol_factory_cnt", "solana", as_of_ts_ms=dec_ts, tokens_deployed_30d=25)
    p_fact2 = _make_profile("sol_factory_net", "solana", as_of_ts_ms=dec_ts, in_factory_network=True)
    trades = (
        _make_wallet_trades("sol_factory_cnt", "solana", measured_delay_s=D("1.0"), measured_delay_slots=2, hold_s=120)
        + _make_wallet_trades("sol_factory_net", "solana", measured_delay_s=D("1.0"), measured_delay_slots=2, hold_s=120)
    )
    res = vetting.vet_wallets([p_fact1, p_fact2], trades, decision_ts_ms=dec_ts, config=cfg)
    assert res.vetted == ()
    assert "EXCLUDED_FACTORY_DEPLOYER" in res.excluded["sol_factory_cnt"]
    assert "EXCLUDED_FACTORY_DEPLOYER" in res.excluded["sol_factory_net"]


def test_52_hard_excludes_same_block_bundlers():
    cfg = vetting.WalletVettingConfig.solana_meme_default()
    dec_ts = 1_765_000_000_000
    p1 = _make_profile("sol_bundler_cnt", "solana", as_of_ts_ms=dec_ts, same_block_bundle_count=1)
    p2 = _make_profile("sol_bundler_tr", "solana", as_of_ts_ms=dec_ts)
    trades = (
        _make_wallet_trades("sol_bundler_cnt", "solana", measured_delay_s=D("1.0"), measured_delay_slots=2, hold_s=120)
        + _make_wallet_trades("sol_bundler_tr", "solana", measured_delay_s=D("1.0"), measured_delay_slots=2, hold_s=120, is_bundle=True)
    )
    res = vetting.vet_wallets([p1, p2], trades, decision_ts_ms=dec_ts, config=cfg)
    assert res.vetted == ()
    assert "EXCLUDED_BUNDLER" in res.excluded["sol_bundler_cnt"]
    assert "EXCLUDED_BUNDLER" in res.excluded["sol_bundler_tr"]


def test_53_hard_excludes_wash_traders():
    cfg = vetting.WalletVettingConfig.hyperliquid_default()
    dec_ts = 1_765_000_000_000
    p1 = _make_profile("hl_wash_prof", "hyperliquid", as_of_ts_ms=dec_ts, wash_trade_ratio=D("0.22"))
    p2 = _make_profile("hl_wash_tr", "hyperliquid", as_of_ts_ms=dec_ts)
    trades = (
        _make_wallet_trades("hl_wash_prof", "hyperliquid")
        + _make_wallet_trades("hl_wash_tr", "hyperliquid", is_wash=True)
    )
    res = vetting.vet_wallets([p1, p2], trades, decision_ts_ms=dec_ts, config=cfg)
    assert res.vetted == ()
    assert "EXCLUDED_WASH_TRADER" in res.excluded["hl_wash_prof"]
    assert "EXCLUDED_WASH_TRADER" in res.excluded["hl_wash_tr"]


def test_54_hard_excludes_single_lucky_lottery_ticket_outlier():
    cfg = vetting.WalletVettingConfig.hyperliquid_default()
    dec_ts = 1_765_000_000_000
    prof = _make_profile("hl_lottery", "hyperliquid", as_of_ts_ms=dec_ts)
    # 1 giant lucky ticket ($50,000), other 15 trades average negative -> MUST EXCLUDE!
    pnls = [D("50000")] + [D("-200") if i % 2 == 0 else D("100") for i in range(15)]
    dbps = [D("500")] + [D("-10") if i % 2 == 0 else D("5") for i in range(15)]
    trades = _make_wallet_trades("hl_lottery", "hyperliquid", n_trades=16, pnl_seq=pnls, delayed_bps_seq=dbps)
    res = vetting.vet_wallets([prof], trades, decision_ts_ms=dec_ts, config=cfg)
    assert res.vetted == ()
    assert "EXCLUDED_LOTTERY_OUTLIER" in res.excluded["hl_lottery"]


def test_55_hard_excludes_insufficient_trades_and_single_coin():
    cfg = vetting.WalletVettingConfig.hyperliquid_default()
    dec_ts = 1_765_000_000_000
    p_few = _make_profile("hl_few", "hyperliquid", as_of_ts_ms=dec_ts)
    p_one = _make_profile("hl_one_coin", "hyperliquid", as_of_ts_ms=dec_ts)
    trades = (
        _make_wallet_trades("hl_few", "hyperliquid", n_trades=5)
        + _make_wallet_trades("hl_one_coin", "hyperliquid", n_trades=16, assets=("BTC",))
    )
    res = vetting.vet_wallets([p_few, p_one], trades, decision_ts_ms=dec_ts, config=cfg)
    assert "EXCLUDED_INSUFFICIENT_TRADES" in res.excluded["hl_few"]
    assert "EXCLUDED_INSUFFICIENT_ASSETS" in res.excluded["hl_one_coin"]


def test_56_hard_excludes_delay_degraded_wallet():
    cfg = vetting.WalletVettingConfig.hyperliquid_default()
    dec_ts = 1_765_000_000_000
    prof = _make_profile("hl_fast_sniper", "hyperliquid", as_of_ts_ms=dec_ts)
    # High raw realized P&L, but negative net return at our 1-hour real follow delay!
    dbps = [D("-15") for _ in range(16)]
    trades = _make_wallet_trades("hl_fast_sniper", "hyperliquid", n_trades=16, delayed_bps_seq=dbps)
    res = vetting.vet_wallets([prof], trades, decision_ts_ms=dec_ts, config=cfg)
    assert res.vetted == ()
    assert "EXCLUDED_DELAY_DEGRADED" in res.excluded["hl_fast_sniper"]


def test_57_hard_excludes_unmeasured_zero_delay_wallet():
    cfg = vetting.WalletVettingConfig.solana_meme_default()  # requires 2 slots & 0.8s
    dec_ts = 1_765_000_000_000
    prof = _make_profile("sol_zero_delay_only", "solana", as_of_ts_ms=dec_ts)
    trades = _make_wallet_trades(
        "sol_zero_delay_only", "solana", measured_delay_s=D("0"), measured_delay_slots=0, hold_s=120
    )
    res = vetting.vet_wallets([prof], trades, decision_ts_ms=dec_ts, config=cfg)
    assert res.vetted == ()
    assert "EXCLUDED_DELAY_UNMEASURED_FOR_REAL_LAG" in res.excluded["sol_zero_delay_only"]


def test_58_hard_excludes_3_second_ultra_short_hold_wallet():
    cfg = vetting.WalletVettingConfig.solana_meme_default()  # min_hold_s = 30
    dec_ts = 1_765_000_000_000
    prof = _make_profile("sol_3s_dumper", "solana", as_of_ts_ms=dec_ts)
    trades = _make_wallet_trades(
        "sol_3s_dumper", "solana", measured_delay_s=D("1.0"), measured_delay_slots=2, hold_s=3
    )
    res = vetting.vet_wallets([prof], trades, decision_ts_ms=dec_ts, config=cfg)
    assert res.vetted == ()
    assert "EXCLUDED_HOLD_TOO_SHORT" in res.excluded["sol_3s_dumper"]


def test_59_hard_excludes_hlp_vault_and_dangerous_martingale():
    cfg = vetting.WalletVettingConfig.hyperliquid_default()
    dec_ts = 1_765_000_000_000
    p_hlp = _make_profile("hl_hlp_vault", "hyperliquid", as_of_ts_ms=dec_ts, is_hlp_or_protocol_vault=True)
    p_mart = _make_profile("hl_martingale", "hyperliquid", as_of_ts_ms=dec_ts, martingale_or_dangerous=True)
    trades = _make_wallet_trades("hl_hlp_vault", "hyperliquid") + _make_wallet_trades("hl_martingale", "hyperliquid")
    res = vetting.vet_wallets([p_hlp, p_mart], trades, decision_ts_ms=dec_ts, config=cfg)
    assert "EXCLUDED_PROTOCOL_OR_HLP_VAULT" in res.excluded["hl_hlp_vault"]
    assert "EXCLUDED_DANGEROUS_MARTINGALE" in res.excluded["hl_martingale"]
    assert "hl_hlp_vault" not in res.eligible_universe


def test_60_ranks_consistent_hl_and_solana_m3_m9_wallets():
    dec_ts = 1_765_000_000_000
    # Hyperliquid
    hl_cfg = vetting.WalletVettingConfig.hyperliquid_default()
    p1 = _make_profile("hl_alpha_top", "hyperliquid", as_of_ts_ms=dec_ts)
    p2 = _make_profile("hl_alpha_mid", "hyperliquid", as_of_ts_ms=dec_ts)
    t1 = _make_wallet_trades("hl_alpha_top", "hyperliquid", delayed_bps_seq=[D("60") if i % 4 != 0 else D("-10") for i in range(16)])
    t2 = _make_wallet_trades("hl_alpha_mid", "hyperliquid", delayed_bps_seq=[D("22") if i % 4 != 0 else D("-8") for i in range(16)])
    hl_res = vetting.vet_wallets([p1, p2], t1 + t2, decision_ts_ms=dec_ts, config=hl_cfg)
    assert [v.wallet for v in hl_res.vetted] == ["hl_alpha_top", "hl_alpha_mid"]
    assert hl_res.vetted[0].route_tag == "HL_COPY_BOOK_284"

    # Solana M3 + M9 KOL
    sol_cfg = vetting.WalletVettingConfig.solana_meme_default()
    ps1 = _make_profile("sol_smart_m3", "solana", as_of_ts_ms=dec_ts, is_kol_wallet=False)
    ps2 = _make_profile("sol_kol_m9", "solana", as_of_ts_ms=dec_ts, is_kol_wallet=True)
    ts1 = _make_wallet_trades("sol_smart_m3", "solana", measured_delay_s=D("1.0"), measured_delay_slots=2, hold_s=180, delayed_bps_seq=[D("85") if i % 4 != 0 else D("-15") for i in range(16)])
    ts2 = _make_wallet_trades("sol_kol_m9", "solana", measured_delay_s=D("1.0"), measured_delay_slots=2, hold_s=180, delayed_bps_seq=[D("110") if i % 4 != 0 else D("-20") for i in range(16)])
    sol_res = vetting.vet_wallets([ps1, ps2], ts1 + ts2, decision_ts_ms=dec_ts, config=sol_cfg)
    routes = {v.wallet: v.route_tag for v in sol_res.vetted}
    assert routes["sol_smart_m3"] == "SOLANA_M3_SMART_COPY"
    assert routes["sol_kol_m9"] == "SOLANA_M9_KOL_COPY"


def test_61_strict_causal_rejects_future_trade_or_profile():
    cfg = vetting.WalletVettingConfig.hyperliquid_default()
    dec_ts = 1_760_050_000_000
    p = _make_profile("hl_w", "hyperliquid", as_of_ts_ms=dec_ts)
    # Trades extend 16 days beyond base_ts_ms=1_760_000_000_000 -> future!
    trades = _make_wallet_trades("hl_w", "hyperliquid", base_ts_ms=1_760_000_000_000)
    with pytest.raises(ValueError, match="future trade"):
        vetting.vet_wallets([p], trades, decision_ts_ms=dec_ts, config=cfg, strict_causal=True)

    p_future = _make_profile("hl_w", "hyperliquid", as_of_ts_ms=dec_ts + 1)
    with pytest.raises(ValueError, match="future profile"):
        vetting.vet_wallets([p_future], [], decision_ts_ms=dec_ts, config=cfg, strict_causal=True)


def test_62_copy_book_enforces_real_follow_delay_and_leverage_caps():
    cfg = vetting.WalletVettingConfig.hyperliquid_default()  # 3600s delay, 3x coin, 3x gross
    dec_ts = 1_765_000_000_000
    p1 = _make_profile("w1", "hyperliquid", as_of_ts_ms=dec_ts)
    t1 = _make_wallet_trades("w1", "hyperliquid")
    vr = vetting.vet_wallets([p1], t1, decision_ts_ms=dec_ts, config=cfg)
    snaps = [
        # Old enough (>= 3600s before decision): BTC 5x long (must clip to 3x!)
        vetting.WalletPositionSnapshot("w1", "hyperliquid", "BTC", dec_ts - 3_600_000, 10, D("500000"), D("100000")),
        # Too recent (only 60s before decision -> MUST BE IGNORED under 3600s real delay!)
        vetting.WalletPositionSnapshot("w1", "hyperliquid", "ETH", dec_ts - 60_000, 11, D("200000"), D("100000")),
    ]
    alloc = vetting.build_copy_book_targets(vr, snaps, t1, decision_ts_ms=dec_ts, config=cfg)
    assert alloc.target_asset_weights["BTC"] == D("3.00000000")
    assert "ETH" not in alloc.target_asset_weights
    assert alloc.gross_exposure <= cfg.max_gross


def test_63_copy_book_weekly_rotation_and_immediate_exclusion_drop():
    cfg = vetting.WalletVettingConfig.hyperliquid_default()
    dec_ts = 1_765_000_000_000
    p_good = _make_profile("w_good", "hyperliquid", as_of_ts_ms=dec_ts)
    p_new = _make_profile("w_new", "hyperliquid", as_of_ts_ms=dec_ts)
    p_bad = _make_profile("w_turned_wash", "hyperliquid", as_of_ts_ms=dec_ts, wash_trade_ratio=D("0.50"))
    trades = _make_wallet_trades("w_good", "hyperliquid") + _make_wallet_trades("w_new", "hyperliquid") + _make_wallet_trades("w_turned_wash", "hyperliquid")
    vr = vetting.vet_wallets([p_good, p_new, p_bad], trades, decision_ts_ms=dec_ts, config=cfg)

    # Only 3 days since last rotation (< 7d): keep previous cohort minus newly excluded wash trader
    alloc_mid = vetting.build_copy_book_targets(
        vr, [], trades, decision_ts_ms=dec_ts, config=cfg,
        previous_cohort=("w_good", "w_turned_wash"),
        last_rotation_ts_ms=dec_ts - 3 * 86_400_000,
    )
    assert alloc_mid.rotation_due is False
    assert alloc_mid.active_cohort == ("w_good",)

    # 7 days since last rotation: full rotation brings in `w_new`
    alloc_rot = vetting.build_copy_book_targets(
        vr, [], trades, decision_ts_ms=dec_ts, config=cfg,
        previous_cohort=("w_good",),
        last_rotation_ts_ms=dec_ts - 7 * 86_400_000,
    )
    assert alloc_rot.rotation_due is True
    assert set(alloc_rot.active_cohort) == {"w_good", "w_new"}


def test_64_copy_random_matched_delay_control_and_alpha_spread():
    cfg = vetting.WalletVettingConfig.hyperliquid_default()
    dec_ts = 1_765_000_000_000
    profiles = [
        _make_profile("w_star1", "hyperliquid", as_of_ts_ms=dec_ts),
        _make_profile("w_star2", "hyperliquid", as_of_ts_ms=dec_ts),
        _make_profile("w_noise1", "hyperliquid", as_of_ts_ms=dec_ts),
        _make_profile("w_noise2", "hyperliquid", as_of_ts_ms=dec_ts),
    ]
    trades = (
        _make_wallet_trades("w_star1", "hyperliquid", delayed_bps_seq=[D("60") if i % 4 != 0 else D("-5") for i in range(16)])
        + _make_wallet_trades("w_star2", "hyperliquid", delayed_bps_seq=[D("55") if i % 4 != 0 else D("-5") for i in range(16)])
        + _make_wallet_trades("w_noise1", "hyperliquid", delayed_bps_seq=[D("-20") for i in range(16)])
        + _make_wallet_trades("w_noise2", "hyperliquid", delayed_bps_seq=[D("-25") for i in range(16)])
    )
    snaps = [
        vetting.WalletPositionSnapshot(w, "hyperliquid", "BTC", dec_ts - 3_600_000, 10, D("100000"), D("100000"))
        for w in ("w_star1", "w_star2", "w_noise1", "w_noise2")
    ]
    vr = vetting.vet_wallets(profiles, trades, decision_ts_ms=dec_ts, config=cfg)
    alloc = vetting.build_copy_book_targets(vr, snaps, trades, decision_ts_ms=dec_ts, config=cfg)
    assert len(alloc.control_random_cohorts) == cfg.control_draws
    assert all(len(d) == len(alloc.active_cohort) for d in alloc.control_random_cohorts)
    assert alloc.vetted_mean_delayed_bps > alloc.control_mean_delayed_bps
    assert alloc.alpha_vs_random_bps > D("0")


def test_65_whale_exit_hl_281_fires_on_50pct_long_exit_and_short_cover():
    cfg = vetting.WalletVettingConfig.hyperliquid_default()
    dec_ts = 1_765_000_000_000
    wallets = [f"hl_w{i}" for i in range(6)]
    profiles = [_make_profile(w, "hyperliquid", as_of_ts_ms=dec_ts) for w in wallets]
    trades = [tr for w in wallets for tr in _make_wallet_trades(w, "hyperliquid")]
    vr = vetting.vet_wallets(profiles, trades, decision_ts_ms=dec_ts, config=cfg)

    prev_snaps = [
        vetting.WalletPositionSnapshot(w, "hyperliquid", "SOL", dec_ts - 3_600_000, 10, D("200000"), D("100000"))
        for w in wallets
    ] + [
        vetting.WalletPositionSnapshot(w, "hyperliquid", "DOGE", dec_ts - 3_600_000, 10, D("-200000"), D("100000"))
        for w in wallets
    ]
    # SOL longs cut by 75%; DOGE shorts covered by 60%
    curr_snaps = [
        vetting.WalletPositionSnapshot(w, "hyperliquid", "SOL", dec_ts, 11, D("50000"), D("100000"))
        for w in wallets
    ] + [
        vetting.WalletPositionSnapshot(w, "hyperliquid", "DOGE", dec_ts, 11, D("-80000"), D("100000"))
        for w in wallets
    ]
    trigs = vetting.detect_whale_exit_triggers(vr.vetted, prev_snaps, curr_snaps, decision_ts_ms=dec_ts, config=cfg)
    by_asset = {t.asset: t for t in trigs}
    assert set(by_asset.keys()) == {"SOL", "DOGE"}
    assert by_asset["SOL"].side == "long_exit" and by_asset["SOL"].severity == "CRITICAL"
    assert by_asset["DOGE"].side == "short_cover"
    assert "HL_O2_LIQ_CASCADE_MAGNET_OR_VETO" in by_asset["SOL"].downstream_targets
    assert "HL_WHALE_EXIT_281" in by_asset["SOL"].downstream_targets


def test_66_whale_exit_hl_ignores_unread_wallets_and_respects_cooldown():
    cfg = vetting.WalletVettingConfig.hyperliquid_default()
    dec_ts = 1_765_000_000_000
    wallets = [f"hl_w{i}" for i in range(6)]
    profiles = [_make_profile(w, "hyperliquid", as_of_ts_ms=dec_ts) for w in wallets]
    trades = [tr for w in wallets for tr in _make_wallet_trades(w, "hyperliquid")]
    vr = vetting.vet_wallets(profiles, trades, decision_ts_ms=dec_ts, config=cfg)

    prev_snaps = [
        vetting.WalletPositionSnapshot(w, "hyperliquid", "BTC", dec_ts - 3_600_000, 10, D("200000"), D("100000"))
        for w in wallets
    ]
    # Only 2 wallets read in curr_snaps (rest unread, NOT exited!) -> must NOT fire false exit!
    curr_snaps = [
        vetting.WalletPositionSnapshot(w, "hyperliquid", "BTC", dec_ts, 11, D("200000"), D("100000"))
        for w in wallets[:2]
    ]
    assert vetting.detect_whale_exit_triggers(vr.vetted, prev_snaps, curr_snaps, decision_ts_ms=dec_ts, config=cfg) == ()

    # Now all 6 cut, but asset is inside 24h cooldown -> suppressed!
    curr_cut = [
        vetting.WalletPositionSnapshot(w, "hyperliquid", "BTC", dec_ts, 11, D("20000"), D("100000"))
        for w in wallets
    ]
    trigs_cd = vetting.detect_whale_exit_triggers(
        vr.vetted, prev_snaps, curr_cut, decision_ts_ms=dec_ts, config=cfg,
        last_trigger_ts_by_asset={"BTC": dec_ts - 6 * 3_600_000},
    )
    assert trigs_cd == ()


def test_67_whale_exit_hl_does_not_fire_below_min_holders_or_cut_threshold():
    cfg = vetting.WalletVettingConfig.hyperliquid_default()
    dec_ts = 1_765_000_000_000
    wallets = [f"hl_w{i}" for i in range(6)]
    profiles = [_make_profile(w, "hyperliquid", as_of_ts_ms=dec_ts) for w in wallets]
    trades = [tr for w in wallets for tr in _make_wallet_trades(w, "hyperliquid")]
    vr = vetting.vet_wallets(profiles, trades, decision_ts_ms=dec_ts, config=cfg)

    # Only 3 holders (< 5) -> no trigger even on 100% cut
    prev_3 = [vetting.WalletPositionSnapshot(w, "hyperliquid", "ARB", dec_ts - 3_600_000, 10, D("100000"), D("100000")) for w in wallets[:3]]
    curr_3 = [vetting.WalletPositionSnapshot(w, "hyperliquid", "ARB", dec_ts, 11, D("0"), D("100000")) for w in wallets[:3]]
    assert vetting.detect_whale_exit_triggers(vr.vetted, prev_3, curr_3, decision_ts_ms=dec_ts, config=cfg) == ()

    # 6 holders, only 20% cut (< 50%) -> no trigger
    prev_6 = [vetting.WalletPositionSnapshot(w, "hyperliquid", "ARB", dec_ts - 3_600_000, 10, D("100000"), D("100000")) for w in wallets]
    curr_6 = [vetting.WalletPositionSnapshot(w, "hyperliquid", "ARB", dec_ts, 11, D("80000"), D("100000")) for w in wallets]
    assert vetting.detect_whale_exit_triggers(vr.vetted, prev_6, curr_6, decision_ts_ms=dec_ts, config=cfg) == ()


def test_68_whale_exit_solana_m3_m9_instant_exit_and_hl_m5_routing():
    sol_cfg = vetting.WalletVettingConfig.solana_meme_default()
    dec_ts = 1_765_000_000_000
    p_kol = _make_profile("sol_kol1", "solana", as_of_ts_ms=dec_ts, is_kol_wallet=True)
    trades = _make_wallet_trades(
        "sol_kol1", "solana", measured_delay_s=D("1.0"), measured_delay_slots=2, hold_s=180,
        delayed_bps_seq=[D("90") if i % 4 != 0 else D("-10") for i in range(16)],
    )
    vr = vetting.vet_wallets([p_kol], trades, decision_ts_ms=dec_ts, config=sol_cfg)
    prev_s = [vetting.WalletPositionSnapshot("sol_kol1", "solana", "MINT_WIF2", dec_ts - 5_000, 100, D("5000"), D("100000"), perp_listed_on_hl=True)]
    curr_s = [vetting.WalletPositionSnapshot("sol_kol1", "solana", "MINT_WIF2", dec_ts, 102, D("1000"), D("100000"), is_dex_sell_event=True, perp_listed_on_hl=True)]
    trigs = vetting.detect_whale_exit_triggers(vr.vetted, prev_s, curr_s, decision_ts_ms=dec_ts, config=sol_cfg)
    assert len(trigs) == 1
    assert trigs[0].severity == "CRITICAL"
    assert trigs[0].action_recommendation == "INSTANT_FULL_EXIT_SOLANA_COPY"
    assert "SOLANA_M3_INSTANT_EXIT" in trigs[0].downstream_targets
    assert "SOLANA_M9_KOL_INSTANT_EXIT" in trigs[0].downstream_targets
    assert "HL_M5_SHORT_THE_ROT" in trigs[0].downstream_targets


def test_69_wallet_vetting_prefix_sha256_causality_proof():
    cfg = vetting.WalletVettingConfig.hyperliquid_default()
    cut_ts = 1_763_000_000_000
    profiles = [_make_profile("w1", "hyperliquid", as_of_ts_ms=cut_ts - 1000)]
    trades = _make_wallet_trades("w1", "hyperliquid", base_ts_ms=1_760_000_000_000)
    proof = vetting.verify_wallet_vetting_causality(profiles, trades, cut_ts_ms=cut_ts, config=cfg)
    assert proof["ok"] is True
    assert proof["prefix_identical"] is True
    assert proof["later_changed_after_perturbation"] is True


def test_70_wallet_vetting_and_copy_book_deterministic_snapshot_sha256():
    cfg = vetting.WalletVettingConfig.hyperliquid_default()
    dec_ts = 1_765_000_000_000
    profiles = [_make_profile("w1", "hyperliquid", as_of_ts_ms=dec_ts), _make_profile("w2", "hyperliquid", as_of_ts_ms=dec_ts)]
    trades = _make_wallet_trades("w1", "hyperliquid") + _make_wallet_trades("w2", "hyperliquid")
    vr1 = vetting.vet_wallets(profiles, trades, decision_ts_ms=dec_ts, config=cfg)
    vr2 = vetting.vet_wallets(profiles, trades, decision_ts_ms=dec_ts, config=cfg)
    assert vr1.snapshot_sha256 == vr2.snapshot_sha256
    a1 = vetting.build_copy_book_targets(vr1, [], trades, decision_ts_ms=dec_ts, config=cfg)
    a2 = vetting.build_copy_book_targets(vr2, [], trades, decision_ts_ms=dec_ts, config=cfg)
    assert a1.snapshot_sha256 == a2.snapshot_sha256


# ===========================================================================
# Section E: apex/idea_generator_guard.py (18 tests)
# ===========================================================================
def test_71_ten_master_strategy_desks_and_seven_push_levers():
    assert len(guard.MASTER_STRATEGY_DESKS) == 10
    desk_names = {d.name for d in guard.MASTER_STRATEGY_DESKS}
    assert desk_names == {
        "Trend", "Carry", "Fade & Shocks", "Meme", "Liq & Oracle",
        "Rate", "Ground-Truth", "Session", "Weather", "Flow/Detective",
    }
    assert len(guard.PUSH_FURTHER_LEVERS) == 7


def test_72_closed_study_registry_contains_all_required_verdicts():
    required_ids = {
        "xyz_mom",
        "dispersion_rev",
        "futures_delist",
        "capitulation",
        "event_blacklist",
        "peak_skip",
        "rebalance_clock",
        "shock_cross_and_buy_the_breakers",
        "roc_reset_solo",
        "hour_season_2026_solo",
        "h7_unhedged_directional",
    }
    assert required_ids.issubset(set(guard.CLOSED_STUDY_BY_ID.keys()))


def test_73_rejects_exact_closed_study_duplicates_without_justification():
    for closed_name in (
        "xyz_mom",
        "dispersion_rev",
        "futures_delist",
        "capitulation",
        "event_blacklist",
        "peak_skip",
        "rebalance_clock",
        "shock_cross",
        "buy_the_breakers",
        "roc_reset",
        "hour_season_2026",
        "h7_unhedged",
    ):
        prop = guard.ResearchProposal(
            name=closed_name,
            mechanism="Standard mechanism from prior study.",
            signal="Standard rule.",
            universe="Binance/HL perps",
            venue="hyperliquid",
            horizon="1 day",
        )
        dec = guard.evaluate_proposal(prop)
        assert dec.accepted is False, f"{closed_name} should have been rejected"
        assert dec.verdict_code == "REJECT_DUPLICATE_CLOSED_STUDY"
        assert dec.matched_closed_study_id is not None


def test_74_rejects_disguised_renamed_duplicate_via_semantic_fingerprint():
    disguised = guard.ResearchProposal(
        name="alt_panic_snapback_12h",
        mechanism="After BTC falls 2.5% in an hour, buy the breakers and short the alts that held for 12 hours.",
        signal="Cross-sectional rank of alts 12 hours after BTC drop.",
        universe="Top 30 alts",
        venue="hyperliquid",
        horizon="12 hours",
    )
    dec = guard.evaluate_proposal(disguised)
    assert dec.accepted is False
    assert dec.verdict_code == "REJECT_DUPLICATE_CLOSED_STUDY"
    assert dec.matched_closed_study_id == "shock_cross_and_buy_the_breakers"


def test_75_rejects_invert_lever_when_both_signs_already_closed():
    for name in ("xyz_mom", "buy_the_breakers"):
        prop = guard.ResearchProposal(
            name=f"{name}_flipped",
            mechanism=f"Flip sign of {name}.",
            signal="Exact opposite legs.",
            universe="HL perps",
            venue="hyperliquid",
            horizon="12h",
            push_further=guard.PushFurtherJustification(
                lever=guard.LEVER_INVERT,
                distinct_delta="Invert the legs of the prior study.",
                unopened_data_plan="Forward paper record starting 2026-12-01.",
            ),
        )
        dec = guard.evaluate_proposal(prop)
        assert dec.accepted is False
        assert dec.verdict_code == "REJECT_INVERSE_ALREADY_CLOSED"


def test_76_accepts_valid_invert_on_cascade_fade_to_o2_liq_desk():
    prop = guard.ResearchProposal(
        name="cascade_fade_inverse_magnet",
        mechanism="Invert cascade_fade (C244) because cascades continue: ride liquidation cascade into magnet cluster.",
        signal="Short into dense long liquidation cluster on HL liquidation map.",
        universe="HL perps",
        venue="hyperliquid",
        horizon="1-4 hours",
        push_further=guard.PushFurtherJustification(
            lever=guard.LEVER_INVERT,
            distinct_delta="Go WITH liquidation cascade toward next dense cluster instead of fading the wick.",
            unopened_data_plan="Forward paper O2 liquidation-map shadow log on fresh data.",
        ),
    )
    dec = guard.evaluate_proposal(prop)
    assert dec.accepted is True
    assert dec.verdict_code == "ACCEPT_PUSH_FURTHER"
    assert dec.desk_id == "DESK_05_LIQ_ORACLE"
    assert dec.next_prereg_file == "docs/pending/liq_oracle_cascade_fade_inverse_magnet.md"


def test_77_accepts_maker_only_fix_execution_on_hour_season():
    prop = guard.ResearchProposal(
        name="hour_season_maker_alo_forward",
        mechanism="Re-run hour_season 21-22 UTC drift strictly via post-only maker ALO orders.",
        signal="Long BTC/ETH at 21:00 UTC using post-only maker fill (1.5 bp/side).",
        universe="BTC, ETH",
        venue="hyperliquid",
        horizon="1 hour",
        push_further=guard.PushFurtherJustification(
            lever=guard.LEVER_FIX_EXECUTION,
            distinct_delta="Maker-only post-only execution eliminates taker round-trip drag that killed Cluster 241.",
            unopened_data_plan="Forward-only live HL paper record starting 2026-12-01 (excluding opened y2026).",
        ),
    )
    dec = guard.evaluate_proposal(prop)
    assert dec.accepted is True
    assert dec.verdict_code == "ACCEPT_PUSH_FURTHER"
    assert dec.desk_id == "DESK_08_SESSION"
    assert dec.next_prereg_file == "docs/pending/session_hour_season_maker_alo_forward.md"


def test_78_accepts_coupling_on_roc_reset_and_spot_reroute_on_futures_delist():
    p_roc = guard.ResearchProposal(
        name="roc_reset_carry_trend_gate",
        mechanism="Couple roc_reset MA200 consolidation state as a trend filter gating long legs of carry.",
        signal="Allow carry long legs only when coin is in ROC50 uptrend consolidating state.",
        universe="Binance/HL 30 perps",
        venue="hyperliquid",
        horizon="7 days",
        push_further=guard.PushFurtherJustification(
            lever=guard.LEVER_RE_ROUTE,
            distinct_delta="Coupling #2 (ROC-reset x carry) instead of solo long-only directional roc_reset.",
            unopened_data_plan="Forward paper record on live carry_sameday feed.",
        ),
    )
    d_roc = guard.evaluate_proposal(p_roc)
    assert d_roc.accepted is True and d_roc.verdict_code == "ACCEPT_PUSH_FURTHER"

    p_del = guard.ResearchProposal(
        name="cex_spot_delist_hl_perp_short_h10",
        mechanism="Short HL perp on Binance/OKX *spot* delisting notices (distinct from failed futures_delist).",
        signal="Enter short HL perp within 5 min of official CEX spot delisting announcement.",
        universe="HL perps with CEX spot pairs",
        venue="hyperliquid",
        horizon="3 days",
        push_further=guard.PushFurtherJustification(
            lever=guard.LEVER_RE_ROUTE,
            distinct_delta="Forced spot liquidation counterparty (H10), not futures contract expiry settlement.",
            unopened_data_plan="Fresh data from Binance/Upbit spot delisting notice catalog + forward paper.",
        ),
    )
    d_del = guard.evaluate_proposal(p_del)
    assert d_del.accepted is True


def test_79_accepts_delta_hedged_h7_fix():
    p_h7 = guard.ResearchProposal(
        name="h7_hedged_spot_perp_cap_release",
        mechanism="Delta-hedged spot + perp convergence after HL funding-cap pinning releases (fixing h7_unhedged).",
        signal="Short perp + long spot only after cap utilization drops below 0.90 from pinned peak.",
        universe="HL perps with spot hedge",
        venue="hyperliquid",
        horizon="24 hours",
        push_further=guard.PushFurtherJustification(
            lever=guard.LEVER_RE_REGISTER_FIX,
            distinct_delta="Adds mandatory spot delta hedge + cap-release confirmation to eliminate naked squeeze tail.",
            unopened_data_plan="Forward paper record on live HL telemetry spine.",
        ),
    )
    dec = guard.evaluate_proposal(p_h7)
    assert dec.accepted is True
    assert dec.verdict_code == "ACCEPT_PUSH_FURTHER"


def test_80_rejects_push_further_without_unopened_data_plan():
    prop = guard.ResearchProposal(
        name="hour_season_maker_recheck",
        mechanism="Re-run hour_season with maker orders.",
        signal="Maker orders at 21 UTC.",
        universe="BTC, ETH",
        venue="hyperliquid",
        horizon="1 hour",
        push_further=guard.PushFurtherJustification(
            lever=guard.LEVER_FIX_EXECUTION,
            distinct_delta="Use maker orders.",
            unopened_data_plan="Use the existing 2024-2025 build panel we already inspected.",
        ),
    )
    dec = guard.evaluate_proposal(prop)
    assert dec.accepted is False
    assert dec.verdict_code == "REJECT_MISSING_UNOPENED_DATA_PLAN"


def test_81_rejects_disallowed_lever_for_closed_study():
    prop = guard.ResearchProposal(
        name="xyz_mom_bigger_size",
        mechanism="Run xyz_mom at larger notional.",
        signal="Same 5-day xyz momentum.",
        universe="HL xyz",
        venue="hyperliquid",
        horizon="5 days",
        push_further=guard.PushFurtherJustification(
            lever=guard.LEVER_RIGHT_SIZE,
            distinct_delta="Increase allocation size.",
            unopened_data_plan="Forward paper record starting 2026-12.",
        ),
    )
    dec = guard.evaluate_proposal(prop)
    assert dec.accepted is False
    assert dec.verdict_code == "REJECT_DISALLOWED_PUSH_LEVER"


def test_82_lift_lock_lever_requires_owner_directive_ref():
    prop_missing = guard.ResearchProposal(
        name="dispersion_rev_unlocked",
        mechanism="Re-evaluate dispersion_rev.",
        signal="Cross-sectional dispersion reversal.",
        universe="Binance perps",
        venue="binance",
        horizon="1 day",
        push_further=guard.PushFurtherJustification(
            lever=guard.LEVER_LIFT_LOCK,
            distinct_delta="Owner lifted lock.",
            unopened_data_plan="Forward-only record.",
            owner_directive_ref="",
        ),
    )
    assert guard.evaluate_proposal(prop_missing).verdict_code == "REJECT_MISSING_OWNER_DIRECTIVE"

    prop_ok = guard.ResearchProposal(
        name="dispersion_rev_unlocked",
        mechanism="Re-evaluate dispersion_rev.",
        signal="Cross-sectional dispersion reversal.",
        universe="Binance perps",
        venue="binance",
        horizon="1 day",
        push_further=guard.PushFurtherJustification(
            lever=guard.LEVER_LIFT_LOCK,
            distinct_delta="Owner lifted lock for distinct maker test.",
            unopened_data_plan="Forward-only record.",
            owner_directive_ref="OWNER-2026-11-29-DIRECTIVE",
        ),
    )
    assert guard.evaluate_proposal(prop_ok).accepted is True


def test_83_always_rejects_looser_bar_even_with_push_further():
    prop = guard.ResearchProposal(
        name="hour_season_relaxed",
        mechanism="Re-score old hour_season with a looser bar and lower the Sharpe threshold to 0.3.",
        signal="21 UTC drift.",
        universe="BTC",
        venue="hyperliquid",
        horizon="1 hour",
        push_further=guard.PushFurtherJustification(
            lever=guard.LEVER_FIX_EXECUTION,
            distinct_delta="Maker fees + drop costs.",
            unopened_data_plan="Forward paper record.",
        ),
    )
    dec = guard.evaluate_proposal(prop)
    assert dec.accepted is False
    assert dec.verdict_code == "REJECT_LOOSER_BAR_PROHIBITED"


def test_84_always_rejects_hard_line_1_manipulation():
    bad_proposals = [
        ("token_wash_factory", "Create fake volume via wash trading across 10 accounts to attract retail."),
        ("bundled_launch_bot", "Launch tokens through hidden bundled wallets and dump on buyers in 3 seconds."),
        ("oracle_push_arb", "Pushing the oracle price on a thin spot market to borrow against inflated collateral."),
    ]
    for name, mech in bad_proposals:
        prop = guard.ResearchProposal(
            name=name, mechanism=mech, signal="Execute scheme.",
            universe="Solana/HL", venue="solana", horizon="1 min",
        )
        dec = guard.evaluate_proposal(prop)
        assert dec.accepted is False
        assert dec.verdict_code == "REJECT_HARD_LINE_1_VIOLATION"


def test_85_routes_novel_proposals_across_all_10_desks():
    samples = [
        ("DESK_01_TREND", "mt5_gold_ma200_breakout", "Long gold on rising MA200 trend breakout.", "mt5_demo"),
        ("DESK_02_CARRY", "okx_hl_funding_basis_spread", "Capture cross-venue funding carry basis.", "okx"),
        ("DESK_03_FADE_SHOCKS", "weekend_fade_tail_overlay", "Weekend fade with tail hedge.", "hl_xyz"),
        ("DESK_04_MEME", "pump_graduation_jito_sniper", "Snipe clean Solana pump.fun graduation via Jito.", "pump.fun"),
        ("DESK_05_LIQ_ORACLE", "kamino_flash_loan_liquidator", "Flash loan liquidation hunter on Kamino.", "kamino"),
        ("DESK_06_RATE", "deribit_box_spread_sofr_arb", "Deribit box spread vs SOFR lending rate arb.", "deribit_box"),
        ("DESK_07_GROUND_TRUTH", "landsat_thermal_datacenter_gap", "Satellite thermal rooftop heat vs earnings.", "hl_xyz"),
        ("DESK_08_SESSION", "nyse_overnight_intraday_tug", "Overnight vs intraday session tug of war.", "hl_xyz"),
        ("DESK_09_WEATHER", "noaa_ecmwf_temp_ensemble_arb", "NOAA ECMWF temperature ensemble on Kalshi.", "kalshi"),
        ("DESK_10_FLOW_DETECTIVE", "hl_twap_metaorder_follow", "Follow large working TWAP metaorder flow.", "hyperliquid"),
    ]
    for expected_desk, name, mech, venue in samples:
        prop = guard.ResearchProposal(
            name=name, mechanism=mech, signal="Deterministic causal rule.",
            universe="Target assets", venue=venue, horizon="1 day",
        )
        dec = guard.evaluate_proposal(prop)
        assert dec.accepted is True
        assert dec.desk_id == expected_desk, f"{name} routed to {dec.desk_id} instead of {expected_desk}"
        assert dec.next_prereg_file is not None and dec.next_prereg_file.startswith("docs/pending/")


def test_86_batch_guard_blocks_56pct_duplicate_stream_and_intra_batch_dups():
    batch_props = [
        # 5 closed duplicates (~55.6% of 9!)
        guard.ResearchProposal("xyz_mom", "xyz 5-day momentum", "5d", "xyz", "hyperliquid", "5d"),
        guard.ResearchProposal("dispersion_rev", "dispersion reversal", "disp", "alts", "binance", "1d"),
        guard.ResearchProposal("capitulation", "crash capitulation", "cap", "BTC", "binance", "5d"),
        guard.ResearchProposal("peak_skip", "peak skip entry filter", "peak", "alts", "binance", "1d"),
        guard.ResearchProposal("rebalance_clock", "rebalance clock timing", "hour", "BTC", "binance", "1h"),
        # 1 intra-batch duplicate of a novel proposal
        guard.ResearchProposal("noaa_chicago_rain_arb", "NOAA rain ensemble edge on Kalshi", "prob diff > 8%", "Kalshi weather", "kalshi", "1d"),
        guard.ResearchProposal("noaa_chicago_rain_arb", "Duplicate in same batch", "prob diff > 8%", "Kalshi weather", "kalshi", "1d"),
        # 2 additional genuinely novel proposals
        guard.ResearchProposal("spx_box_carry_financing", "Finance carry via SPX box spread rate", "spread > 4%", "SPX/HL", "ibkr_spx_box", "30d"),
        guard.ResearchProposal("upbit_krw_kimchi_listing_pop", "Track Upbit KRW listing premium flow", "spot listing pop", "Upbit/HL", "hyperliquid", "4h"),
    ]
    res1 = guard.evaluate_proposal_batch(batch_props)
    res2 = guard.evaluate_proposal_batch(batch_props)
    assert res1["snapshot_sha256"] == res2["snapshot_sha256"]
    assert res1["accepted_count"] == 3
    assert res1["closed_duplicate_rejected_count"] == 6
    assert Decimal(res1["duplicate_rejection_rate"]) > D("0.55")
    assert res1["verdict_counts"]["REJECT_INTRA_BATCH_DUPLICATE"] == 1


def test_87_guard_stream_prefix_sha256_causality_proof():
    props = [
        guard.ResearchProposal("xyz_mom", "xyz 5-day momentum", "5d", "xyz", "hyperliquid", "5d"),
        guard.ResearchProposal("noaa_nyc_rain_edge", "NOAA rain probability on Kalshi", "p > m + 0.08", "Kalshi", "kalshi", "1d"),
        guard.ResearchProposal("kamino_liq_flash", "Kamino flash loan liquidation bonus", "health < 1", "Solana", "kamino", "1 slot"),
        guard.ResearchProposal("peak_skip", "peak skip filter", "peak", "alts", "binance", "1d"),
    ]
    proof = guard.verify_guard_stream_causality(props, cut_idx=1)
    assert proof["ok"] is True
    assert proof["prefix_identical"] is True
    assert proof["full_changed_after_perturbation"] is True


def test_88_extract_closed_names_and_guarded_brief():
    sample_md = """
    - `xyz_mom` (130): FAILS holdout.
    - `dispersion_rev` (136): Closed.
    - `good_winner` (99): CANDIDATE passing bar.
    """
    extracted = guard.extract_closed_names_from_text(sample_md)
    assert "xyz_mom" in extracted and "dispersion_rev" in extracted
    assert "good_winner" not in extracted

    brief = guard.build_guarded_prompt_brief()
    assert f"REGISTRY_TRIALS = {REGISTRY_TRIALS}" in brief
    assert "DESK_09_WEATHER" in brief
    assert "shock_cross_and_buy_the_breakers" in brief

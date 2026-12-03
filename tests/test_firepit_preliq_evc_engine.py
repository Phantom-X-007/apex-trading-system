"""Comprehensive test suite for apex/firepit_preliq_evc_engine.py (Wave 16-A, Lane A)."""
from __future__ import annotations

import ast
import copy
import json
import re
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

import apex.firepit_preliq_evc_engine as mod
from apex.firepit_preliq_evc_engine import (
    ACTION_EXECUTE,
    ACTION_SKIP,
    ALL_KEEPER_ALGEBRA_KINDS,
    ALL_VERTICALS,
    EXECUTION_MODE,
    FIREPIT_ETH_DEFAULT_BURN_UNI,
    FIREPIT_L2_DEFAULT_BURN_UNI,
    KIND_ALGEBRA_FEE_DECAY,
    KIND_PEG_KEEPER_V2,
    KIND_SKY_CLIPPER_REDO,
    KIND_SKY_DOG_BARK,
    LIVE_ORDER_CAPABLE,
    MORPHO_ZONE_HARD_LLTV,
    MORPHO_ZONE_PRELIQ_EXCLUSIVE,
    MORPHO_ZONE_SAFE,
    PAPER_SHADOW_ONLY,
    PEG_KEEPER_MAX_CALLER_SHARE,
    PEG_KEEPER_MIN_CALLER_SHARE,
    SAMPLE_NOW_MS,
    SCHEMA,
    THREE_PLANE_ISOLATED,
    VERTICAL_EULER_EVC,
    VERTICAL_FIREPIT,
    VERTICAL_KEEPER_ALGEBRA,
    VERTICAL_MORPHO_PRELIQ,
    AlgebraFeeDecayOpportunity,
    EulerEvcConfig,
    EulerEvcLiquidationOpportunity,
    FirepitConfig,
    FirepitReleaseOpportunity,
    HiddenGemsSnapshot,
    HiddenGemsSuiteConfig,
    KeeperAlgebraConfig,
    MorphoPreLiqConfig,
    MorphoPreLiqOpportunity,
    PegKeeperV2Opportunity,
    SkyDogBarkOpportunity,
    ThreePlaneIsolationError,
    TokenJarBalance,
    causal_hidden_gems_series,
    derive_evc_sub_account,
    evaluate_algebra_fee_decay,
    evaluate_euler_evc_liquidation,
    evaluate_hidden_gems_suite,
    evaluate_keeper_and_algebra_decay,
    evaluate_morpho_preliq_and_irm_cliff,
    evaluate_peg_keeper_v2,
    evaluate_sky_dog_bark,
    main,
    optimize_firepit_release,
    predict_adaptive_irm_breach_blocks,
    prove_causality,
    redact_sensitive_str,
    sample_causal_hidden_gems_events,
    sample_hidden_gems_snapshot,
    verify_hidden_gems_report,
)
from apex.replay_harness import prove_causality as harness_prove_causality

D = Decimal


# ---------------------------------------------------------------------------
# 1. Lane A purity, zero-live / zero-network / zero-key boundaries & redaction
# ---------------------------------------------------------------------------


def test_module_paper_shadow_constants():
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert THREE_PLANE_ISOLATED is True
    assert SCHEMA == "apex.firepit_preliq_evc_engine.v1"
    assert ALL_VERTICALS == (
        VERTICAL_FIREPIT,
        VERTICAL_MORPHO_PRELIQ,
        VERTICAL_EULER_EVC,
        VERTICAL_KEEPER_ALGEBRA,
    )
    assert ALL_KEEPER_ALGEBRA_KINDS == (
        KIND_PEG_KEEPER_V2,
        KIND_SKY_DOG_BARK,
        KIND_SKY_CLIPPER_REDO,
        KIND_ALGEBRA_FEE_DECAY,
    )


def test_no_live_network_wallet_or_wallclock_imports():
    src = Path(mod.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden = {
        "apex.live", "requests", "urllib", "http", "socket", "aiohttp", "httpx",
        "websockets", "web3", "eth_account", "ccxt", "hyperliquid", "solana",
        "solders", "ecdsa", "eth_keys", "mnemonic", "time", "datetime",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert alias.name not in forbidden and root not in forbidden
                assert not alias.name.startswith("apex.live")
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            assert node.module not in forbidden and root not in forbidden
            assert not node.module.startswith("apex.live")


def test_redact_sensitive_str_scrubs_hex_urls_and_host_paths():
    addr = "0x" + "ab" * 20
    txh = "0x" + "cd" * 32
    raw = (
        f"owner={addr} tx={txh} rpc=https://eth.alchemy.com/v2/secret_token_987654 "
        r"win=C:\Users\Trader\apex\state.json posix=/home/trader/secrets/out.json"
    )
    out = redact_sensitive_str(raw)
    assert addr not in out
    assert txh not in out
    assert "secret_token_987654" not in out
    assert r"C:\Users\Trader" not in out
    assert "/home/trader" not in out
    assert "[redacted]-" in out
    assert "[redacted64]-" in out
    assert "https://eth.alchemy.com/***" in out
    assert "[host-path-redacted]" in out


@pytest.mark.parametrize(
    "bad_key",
    ["private_key", "api_key", "mnemonic", "customer_id", "customer_email", "solverKey", "secret", "wallet_key"],
)
def test_three_plane_isolation_rejects_forbidden_keys(bad_key):
    with pytest.raises(ThreePlaneIsolationError):
        evaluate_hidden_gems_suite({"firepit_opportunities": [], bad_key: "blocked"}, now_ms=SAMPLE_NOW_MS)

    with pytest.raises(ThreePlaneIsolationError):
        optimize_firepit_release({"opportunity_id": "x", bad_key: "blocked"})


# ---------------------------------------------------------------------------
# 2. Mechanism 1: Uniswap UNIfication TokenJar / Firepit.release() Optimizer
# ---------------------------------------------------------------------------


def _make_firepit_balances_exact() -> tuple[TokenJarBalance, ...]:
    # 16 tokens total:
    # Top 4 majors: 12000, 8000, 5000, 4000 (spot=29000, fee=0, slip=0, gas=5 each => net_contrib=28980)
    # Fixed UNI burn: 4000 UNI * $7.50 = $30,000 + 0 slip + $20 base gas = $30,020
    # => naive_top4_net_usd = 28980 - 30020 = -$1,040 (NEGATIVE -> naive top-4 bot SKIPS!)
    # 9 safe long-tail tokens: 9 * $400 = $3,600 spot, gas $5 each => net_contrib = 9 * 395 = $3,555
    # => full safe basket net_contrib = 28980 + 3555 = $32,535
    # => long_tail_basket_net_usd = 32535 - 30020 = +$2,515 (POSITIVE -> EXECUTES!)
    # => breakeven_earlier_pct = (1 - 28980 / 32535) * 100 = 10.92669...% (strictly in 5-15%!)
    # Plus 1 safe dust ($4 spot < $5 gas), 1 FoT ($900), 1 illiquid ($700) -> all 3 excluded!
    majors = (
        TokenJarBalance("t-weth", "WETH", D("12000"), D("0"), D("5"), D("0")),
        TokenJarBalance("t-usdc", "USDC", D("8000"), D("0"), D("5"), D("0")),
        TokenJarBalance("t-wbtc", "WBTC", D("5000"), D("0"), D("5"), D("0")),
        TokenJarBalance("t-usdt", "USDT", D("4000"), D("0"), D("5"), D("0")),
    )
    long_tail = tuple(
        TokenJarBalance(f"t-lt-{i}", f"LT{i}", D("400"), D("0"), D("5"), D("0"))
        for i in range(1, 10)
    )
    excluded = (
        TokenJarBalance("t-dust", "DUST", D("4"), D("0"), D("5"), D("0")),
        TokenJarBalance("t-fot", "FOT", D("900"), D("0"), D("5"), D("0"), fee_on_transfer=True),
        TokenJarBalance("t-illiq", "ILLIQ", D("700"), D("0"), D("5"), D("0"), illiquid=True),
    )
    return majors + long_tail + excluded


def test_firepit_exact_analytical_early_breakeven_and_conservation():
    opp = FirepitReleaseOpportunity(
        opportunity_id="fp-exact-eth",
        chain="ethereum",
        token_jar_id="jar-mainnet-01",
        threshold_uni=FIREPIT_ETH_DEFAULT_BURN_UNI,
        uni_spot_price_usd=D("7.50"),
        uni_buy_slippage_bps=D("0"),
        base_release_gas_usd=D("20"),
        balances=_make_firepit_balances_exact(),
        flash_loan_fee_bps=D("0"),
        jar_fee_accrual_usd_per_hour=D("1000"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = optimize_firepit_release(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.action == ACTION_EXECUTE
    assert res.skip_reason is None
    assert res.zero_collateral_required is True
    assert res.zero_bp_flash_financing is True
    assert res.total_jar_tokens == 16
    assert res.selected_token_count == 13
    assert res.excluded_dust_count == 1
    assert res.excluded_fee_on_transfer_count == 1
    assert res.excluded_illiquid_count == 1
    assert res.excluded_cap_count == 0

    assert res.uni_burn_spot_usd == D("30000")
    assert res.fixed_release_cost_usd == D("30020")
    assert res.naive_top4_contribution_usd == D("28980")
    assert res.naive_top4_net_usd == D("-1040")
    assert res.selected_net_contribution_usd == D("32535")
    assert res.long_tail_basket_net_usd == D("2515")
    assert res.long_tail_alpha_usd == D("3555")
    assert res.beats_naive_top4_early_breakeven is True
    assert D("5") <= res.breakeven_earlier_pct <= D("15")
    assert res.early_trigger_lead_hours == D("3.555")

    # Exact additive conservation
    assert res.gross_profit_usd == D("32600")
    assert res.total_cost_usd == D("30085")  # 30020 fixed + 13*5 marginal gas
    assert res.gross_profit_usd - res.total_cost_usd == res.long_tail_basket_net_usd
    assert res.executable_gross_usd - res.executable_cost_usd == res.executable_net_profit_usd

    # Unsafe / dust tokens strictly absent from selected_token_ids
    assert "t-dust" not in res.selected_token_ids
    assert "t-fot" not in res.selected_token_ids
    assert "t-illiq" not in res.selected_token_ids


def test_firepit_sample_eth_and_l2_jars_beat_naive_top4_in_5_to_15_pct_band():
    snap = sample_hidden_gems_snapshot(SAMPLE_NOW_MS)
    eth_res = optimize_firepit_release(snap.firepit_opportunities[0], now_ms=SAMPLE_NOW_MS)
    l2_res = optimize_firepit_release(snap.firepit_opportunities[1], now_ms=SAMPLE_NOW_MS)

    for res in (eth_res, l2_res):
        assert res.executable is True
        assert res.beats_naive_top4_early_breakeven is True
        assert res.naive_top4_net_usd < D("0")
        assert res.long_tail_basket_net_usd > D("0")
        assert D("5") <= res.breakeven_earlier_pct <= D("15")
        assert res.gross_profit_usd - res.total_cost_usd == res.long_tail_basket_net_usd
        assert res.excluded_fee_on_transfer_count >= 1
        assert res.excluded_illiquid_count >= 1
        assert res.excluded_dust_count >= 1

    assert eth_res.threshold_uni == FIREPIT_ETH_DEFAULT_BURN_UNI
    assert l2_res.threshold_uni == FIREPIT_L2_DEFAULT_BURN_UNI


def test_firepit_scales_cleanly_to_60_tokens_with_unwind_slippage_and_fees():
    balances = [
        TokenJarBalance("maj-1", "WETH", D("6000"), D("4"), D("0.05"), D("5")),
        TokenJarBalance("maj-2", "USDC", D("4200"), D("1"), D("0.04"), D("1")),
        TokenJarBalance("maj-3", "WBTC", D("2400"), D("6"), D("0.05"), D("5")),
        TokenJarBalance("maj-4", "USDT", D("1600"), D("2"), D("0.04"), D("1")),
    ]
    for i in range(1, 51):
        balances.append(
            TokenJarBalance(f"lt-{i:02d}", f"TOK{i}", D("40"), D("15"), D("0.08"), D("30"))
        )
    for i in range(1, 4):
        balances.append(TokenJarBalance(f"dust-{i}", f"D{i}", D("0.05"), D("10"), D("0.08"), D("30")))
    balances.append(TokenJarBalance("fot-1", "F1", D("500"), D("10"), D("0.05"), D("30"), fee_on_transfer=True))
    balances.append(TokenJarBalance("ill-1", "I1", D("500"), D("10"), D("0.05"), D("30"), illiquid=True))
    balances.append(
        TokenJarBalance("both-1", "B1", D("500"), D("10"), D("0.05"), D("30"), fee_on_transfer=True, illiquid=True)
    )
    assert len(balances) == 60

    opp = FirepitReleaseOpportunity(
        opportunity_id="fp-60tok-l2",
        chain="base",
        token_jar_id="jar-base-60",
        threshold_uni=D("2000"),
        uni_spot_price_usd=D("7.50"),
        uni_buy_slippage_bps=D("25"),
        base_release_gas_usd=D("0.30"),
        balances=tuple(balances),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = optimize_firepit_release(opp, now_ms=SAMPLE_NOW_MS)
    assert res.total_jar_tokens == 60
    assert res.selected_token_count == 54
    assert res.excluded_dust_count == 3
    assert res.excluded_fee_on_transfer_count == 2
    assert res.excluded_illiquid_count == 2
    assert res.beats_naive_top4_early_breakeven is True
    assert D("5") <= res.breakeven_earlier_pct <= D("15")
    assert res.executable is True
    assert res.gross_profit_usd - res.total_cost_usd == res.long_tail_basket_net_usd


def test_firepit_exact_tie_net_unwind_eq_marginal_gas_is_excluded_as_dust():
    opp = FirepitReleaseOpportunity(
        opportunity_id="fp-tie-dust",
        chain="ethereum",
        token_jar_id="jar-tie",
        threshold_uni=D("100"),
        uni_spot_price_usd=D("10"),
        uni_buy_slippage_bps=D("0"),
        base_release_gas_usd=D("5"),
        balances=(
            TokenJarBalance("big", "WETH", D("1500"), D("0"), D("5"), D("0")),
            # spot=10, 1000 bps (10%) slip => net_unwind = 9.00 == marginal_gas 9.00 -> EXCLUDE!
            TokenJarBalance("tie-dust", "TIE", D("10"), D("1000"), D("9"), D("0")),
        ),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = optimize_firepit_release(opp, now_ms=SAMPLE_NOW_MS)
    assert res.selected_token_ids == ("big",)
    assert res.excluded_dust_count == 1
    tie_eval = next(e for e in res.token_evaluations if e.token_id == "tie-dust")
    assert tie_eval.selected is False
    assert tie_eval.exclusion_reason == "EXCLUDED_DUST_BELOW_MARGINAL_GAS"


def test_firepit_max_tokens_per_release_cap_selects_highest_marginal_contributors():
    opp = FirepitReleaseOpportunity(
        opportunity_id="fp-cap",
        chain="base",
        token_jar_id="jar-cap",
        threshold_uni=D("100"),
        uni_spot_price_usd=D("5"),
        uni_buy_slippage_bps=D("0"),
        base_release_gas_usd=D("1"),
        balances=(
            TokenJarBalance("t1", "A", D("100"), D("0"), D("1"), D("0")),
            TokenJarBalance("t2", "B", D("400"), D("0"), D("1"), D("0")),
            TokenJarBalance("t3", "C", D("300"), D("0"), D("1"), D("0")),
            TokenJarBalance("t4", "D", D("200"), D("0"), D("1"), D("0")),
        ),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = optimize_firepit_release(opp, config=FirepitConfig(max_tokens_per_release=2), now_ms=SAMPLE_NOW_MS)
    assert res.selected_token_ids == ("t2", "t3")
    assert res.excluded_cap_count == 2
    assert res.executable is True
    assert res.long_tail_basket_net_usd == D("698") - D("501")


def test_firepit_skips_when_basket_below_breakeven_or_min_profit_or_no_safe_tokens():
    # Below breakeven
    opp_neg = FirepitReleaseOpportunity(
        opportunity_id="fp-neg",
        chain="ethereum",
        token_jar_id="jar-neg",
        threshold_uni=D("4000"),
        uni_spot_price_usd=D("7.50"),
        uni_buy_slippage_bps=D("20"),
        base_release_gas_usd=D("30"),
        balances=(TokenJarBalance("weth", "WETH", D("20000"), D("5"), D("5"), D("5")),),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    r_neg = optimize_firepit_release(opp_neg, now_ms=SAMPLE_NOW_MS)
    assert r_neg.executable is False
    assert r_neg.skip_reason == "BASKET_BELOW_UNI_BURN_BREAKEVEN"
    assert r_neg.executable_net_profit_usd == D("0")

    # Positive but below min_net_profit_usd hurdle ($25 default)
    opp_small = FirepitReleaseOpportunity(
        opportunity_id="fp-small",
        chain="ethereum",
        token_jar_id="jar-small",
        threshold_uni=D("100"),
        uni_spot_price_usd=D("10"),
        uni_buy_slippage_bps=D("0"),
        base_release_gas_usd=D("5"),
        balances=(TokenJarBalance("weth", "WETH", D("1020"), D("0"), D("5"), D("0")),),  # net = +10 < 25
        timestamp_ms=SAMPLE_NOW_MS,
    )
    r_small = optimize_firepit_release(opp_small, now_ms=SAMPLE_NOW_MS)
    assert r_small.executable is False
    assert r_small.skip_reason == "BELOW_MIN_NET_PROFIT_HURDLE"
    assert r_small.long_tail_basket_net_usd == D("10")

    # All tokens unsafe (FoT / illiquid / dust)
    opp_unsafe = FirepitReleaseOpportunity(
        opportunity_id="fp-unsafe",
        chain="ethereum",
        token_jar_id="jar-unsafe",
        threshold_uni=D("100"),
        uni_spot_price_usd=D("10"),
        uni_buy_slippage_bps=D("0"),
        base_release_gas_usd=D("5"),
        balances=(
            TokenJarBalance("f1", "F1", D("5000"), D("0"), D("5"), D("0"), fee_on_transfer=True),
            TokenJarBalance("i1", "I1", D("5000"), D("0"), D("5"), D("0"), illiquid=True),
            TokenJarBalance("d1", "D1", D("2"), D("0"), D("5"), D("0")),
        ),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    r_unsafe = optimize_firepit_release(opp_unsafe, now_ms=SAMPLE_NOW_MS)
    assert r_unsafe.executable is False
    assert r_unsafe.skip_reason == "NO_SAFE_PROFITABLE_TOKENS_IN_JAR"
    assert r_unsafe.selected_token_count == 0


def test_firepit_nonzero_flash_fee_and_validation_guards():
    opp = FirepitReleaseOpportunity(
        opportunity_id="fp-flash5",
        chain="ethereum",
        token_jar_id="jar-f5",
        threshold_uni=D("1000"),
        uni_spot_price_usd=D("10"),
        uni_buy_slippage_bps=D("0"),
        base_release_gas_usd=D("10"),
        flash_loan_fee_bps=D("5"),  # $5 fee on $10,000 UNI
        balances=(TokenJarBalance("weth", "WETH", D("11000"), D("0"), D("5"), D("0")),),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = optimize_firepit_release(opp, now_ms=SAMPLE_NOW_MS)
    assert res.zero_bp_flash_financing is False
    assert res.flash_loan_fee_usd == D("5")
    assert res.long_tail_basket_net_usd == D("980")

    with pytest.raises(ValueError, match="at least one"):
        FirepitReleaseOpportunity("id", "eth", "jar", D("100"), D("5"), D("0"), D("1"), balances=())

    with pytest.raises(ValueError, match="duplicate token_id"):
        FirepitReleaseOpportunity(
            "id", "eth", "jar", D("100"), D("5"), D("0"), D("1"),
            balances=(
                TokenJarBalance("dup", "A", D("100"), D("0"), D("1")),
                TokenJarBalance("dup", "B", D("200"), D("0"), D("1")),
            ),
        )


# ---------------------------------------------------------------------------
# 3. Mechanism 2: Morpho Blue PreLiquidation + AdaptiveCurveIRM Predictor
# ---------------------------------------------------------------------------


def test_morpho_preliq_fires_strictly_before_standard_hf_lt_1_exact_ramp():
    # lltv = 0.86, pre_lltv = 0.82, collateral = 100_000, debt = 84_000 => ltv = 0.84
    # Exact midpoint: ramp_progress = (0.84 - 0.82) / (0.86 - 0.82) = 0.50!
    # pre_lcf = 0.20 + 0.5 * (0.80 - 0.20) = 0.50 => repay = 42_000
    # pre_lif = 1.01 + 0.5 * (1.03 - 1.01) = 1.02 => seized = 42_840, gross_bonus = 840
    # dex = 10 bps (5+5) of 42_840 = 42.84; flash = 0 (onPreLiquidate); gas = 10 => total_cost = 52.84
    # raw_net = 840 - 52.84 = 787.16 exact!
    opp = MorphoPreLiqOpportunity(
        opportunity_id="mp-exact-mid",
        chain="ethereum",
        market_id="wsteth-usdc-86",
        borrower_id="b-mid",
        collateral_value_usd=D("100000"),
        debt_value_usd=D("84000"),
        lltv=D("0.86"),
        pre_lltv=D("0.82"),
        pre_lcf1=D("0.20"),
        pre_lcf2=D("0.80"),
        pre_lif1=D("1.01"),
        pre_lif2=D("1.03"),
        utilization=D("0.95"),
        rate_at_target_apr=D("0.08"),
        block_time_s=D("12"),
        dex_swap_fee_bps=D("5"),
        dex_slippage_bps=D("5"),
        gas_cost_usd=D("10"),
        opted_in_preliquidation=True,
        flash_loan_fee_bps=D("0"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = evaluate_morpho_preliq_and_irm_cliff(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.action == ACTION_EXECUTE
    assert res.zone == MORPHO_ZONE_PRELIQ_EXCLUSIVE
    assert res.fires_before_standard_hf_breach is True
    assert res.standard_liquidatable is False
    assert res.on_preliquidate_zero_flash is True
    assert res.health_factor > D("1")  # 86000 / 84000 > 1.0!
    assert res.ltv == D("0.84")
    assert res.ramp_progress == D("0.5")
    assert res.effective_pre_lcf == D("0.5")
    assert res.effective_pre_lif == D("1.02")
    assert res.repay_usd == D("42000")
    assert res.seized_collateral_usd == D("42840")
    assert res.gross_profit_usd == D("840")
    assert res.dex_swap_cost_usd == D("42.84")
    assert res.flash_loan_fee_usd == D("0")
    assert res.total_cost_usd == D("52.84")
    assert res.raw_net_profit_usd == D("787.16")
    assert res.gross_profit_usd - res.total_cost_usd == res.raw_net_profit_usd
    assert res.blocks_until_pre_lltv == 0
    assert res.blocks_until_hard_lltv > 0
    assert res.irm_accelerating is True
    assert res.irm_pull_forward_hard_lltv_blocks > 0


@pytest.mark.parametrize(
    ("utilization", "rate_at_target", "cur_ltv", "target_ltv", "block_time_s"),
    [
        (D("0.95"), D("0.08"), D("0.815"), D("0.820"), D("12")),   # accelerating pre-saturation
        (D("0.99"), D("0.20"), D("0.750"), D("0.860"), D("2")),    # accelerating crosses MAX_RATE_AT_TARGET=2.00!
        (D("0.96"), D("2.00"), D("0.810"), D("0.820"), D("1")),    # already saturated at MAX_RATE_AT_TARGET
        (D("0.90"), D("0.10"), D("0.810"), D("0.820"), D("12")),   # exact target utilization (zero drift)
        (D("0.50"), D("0.05"), D("0.818"), D("0.820"), D("12")),   # decelerating below 90%
        (D("0.10"), D("0.002"), D("0.810"), D("0.820"), D("12")),  # decelerating crosses MIN_RATE_AT_TARGET=0.001!
    ],
)
def test_adaptive_curve_irm_exact_block_boundary_verified_by_forward_integral(
    utilization, rate_at_target, cur_ltv, target_ltv, block_time_s
):
    cfg = MorphoPreLiqConfig()
    pred = predict_adaptive_irm_breach_blocks(
        cur_ltv, target_ltv, utilization, rate_at_target, block_time_s, config=cfg
    )
    n_blocks = pred["blocks"]
    assert n_blocks >= 1

    # Forward-verify exact block boundary using closed-form AdaptiveCurveIRM integral!
    err, curve = mod._irm_err_and_curve(utilization, cfg.target_utilization, cfg.curve_steepness)
    k_adj = cfg.adjustment_speed_per_year * err

    t_prev_yr = (D(n_blocks - 1) * block_time_s) / mod._SECONDS_PER_YEAR
    t_hit_yr = (D(n_blocks) * block_time_s) / mod._SECONDS_PER_YEAR

    with mod.localcontext(mod._CTX):
        i_prev = mod._adaptive_irm_integral(
            rate_at_target, curve, k_adj, t_prev_yr, cfg.min_rate_at_target_apr, cfg.max_rate_at_target_apr
        )
        i_hit = mod._adaptive_irm_integral(
            rate_at_target, curve, k_adj, t_hit_yr, cfg.min_rate_at_target_apr, cfg.max_rate_at_target_apr
        )
        ltv_prev = cur_ltv * i_prev.exp()
        ltv_hit = cur_ltv * i_hit.exp()

    # At block N-1 strictly below target; at block N at or above target!
    assert ltv_prev < target_ltv
    assert ltv_hit >= target_ltv

    # Check acceleration vs static-APR direction
    if utilization > cfg.target_utilization and rate_at_target < cfg.max_rate_at_target_apr:
        assert pred["irm_accelerating"] is True
        assert pred["blocks"] <= pred["static_blocks"]
        assert pred["pull_forward_blocks"] >= 0
    elif utilization == cfg.target_utilization:
        assert pred["irm_accelerating"] is False
        assert pred["blocks"] == pred["static_blocks"]
        assert pred["pull_forward_blocks"] == 0
    elif utilization < cfg.target_utilization:
        assert pred["irm_accelerating"] is False
        assert pred["blocks"] >= pred["static_blocks"]


def test_morpho_preliq_not_opted_in_skips_while_predicting_irm_cliff():
    opp = MorphoPreLiqOpportunity(
        opportunity_id="mp-no-optin",
        chain="base",
        market_id="weth-usdc-86",
        borrower_id="b-no-opt",
        collateral_value_usd=D("100000"),
        debt_value_usd=D("84500"),
        lltv=D("0.86"),
        pre_lltv=D("0.82"),
        pre_lcf1=D("0.25"),
        pre_lcf2=D("0.85"),
        pre_lif1=D("1.01"),
        pre_lif2=D("1.035"),
        utilization=D("0.96"),
        rate_at_target_apr=D("0.10"),
        block_time_s=D("2"),
        dex_swap_fee_bps=D("5"),
        dex_slippage_bps=D("10"),
        gas_cost_usd=D("0.20"),
        opted_in_preliquidation=False,
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = evaluate_morpho_preliq_and_irm_cliff(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is False
    assert res.skip_reason == "BORROWER_NOT_OPTED_IN_PRELIQ"
    assert res.fires_before_standard_hf_breach is False
    assert res.blocks_until_hard_lltv > 0
    assert res.irm_pull_forward_hard_lltv_blocks > 0


def test_morpho_preliq_zones_safe_and_hard_lltv():
    base_kwargs = dict(
        chain="ethereum",
        market_id="m1",
        borrower_id="b1",
        collateral_value_usd=D("100000"),
        lltv=D("0.86"),
        pre_lltv=D("0.82"),
        pre_lcf1=D("0.25"),
        pre_lcf2=D("0.85"),
        pre_lif1=D("1.01"),
        pre_lif2=D("1.03"),
        utilization=D("0.96"),
        rate_at_target_apr=D("0.12"),
        block_time_s=D("12"),
        dex_swap_fee_bps=D("5"),
        dex_slippage_bps=D("10"),
        gas_cost_usd=D("5"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    # Safe zone (LTV = 0.81 < pre_lltv)
    r_safe = evaluate_morpho_preliq_and_irm_cliff(
        MorphoPreLiqOpportunity(opportunity_id="mp-safe", debt_value_usd=D("81000"), **base_kwargs),
        now_ms=SAMPLE_NOW_MS,
    )
    assert r_safe.zone == MORPHO_ZONE_SAFE
    assert r_safe.executable is False
    assert r_safe.skip_reason == "BELOW_PRE_LLTV_NOT_YET_PRELIQUIDATABLE"
    assert 0 < r_safe.blocks_until_pre_lltv < r_safe.blocks_until_hard_lltv

    # Hard LLTV breached (LTV = 0.87 >= 0.86 => HF < 1.0)
    r_hard = evaluate_morpho_preliq_and_irm_cliff(
        MorphoPreLiqOpportunity(opportunity_id="mp-hard", debt_value_usd=D("87000"), **base_kwargs),
        now_ms=SAMPLE_NOW_MS,
    )
    assert r_hard.zone == MORPHO_ZONE_HARD_LLTV
    assert r_hard.standard_liquidatable is True
    assert r_hard.executable is False
    assert r_hard.skip_reason == "HARD_LLTV_BREACHED_STANDARD_LIQ_ZONE"
    assert r_hard.blocks_until_pre_lltv == 0
    assert r_hard.blocks_until_hard_lltv == 0


def test_morpho_preliq_collateral_cap_and_cost_hurdle():
    # High pre_lcf=1.0, pre_lif=1.10 at ltv=0.92 => desired_seized = 92000 * 1.10 = 101200 > 100000 collateral!
    opp_cap = MorphoPreLiqOpportunity(
        opportunity_id="mp-cap",
        chain="ethereum",
        market_id="m-cap",
        borrower_id="b-cap",
        collateral_value_usd=D("100000"),
        debt_value_usd=D("92000"),
        lltv=D("0.94"),
        pre_lltv=D("0.90"),
        pre_lcf1=D("1.0"),
        pre_lcf2=D("1.0"),
        pre_lif1=D("1.10"),
        pre_lif2=D("1.10"),
        utilization=D("0.92"),
        rate_at_target_apr=D("0.08"),
        block_time_s=D("12"),
        dex_swap_fee_bps=D("5"),
        dex_slippage_bps=D("10"),
        gas_cost_usd=D("10"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    r_cap = evaluate_morpho_preliq_and_irm_cliff(opp_cap, now_ms=SAMPLE_NOW_MS)
    assert r_cap.executable is True
    assert r_cap.seized_collateral_usd == D("100000")
    assert r_cap.gross_profit_usd - r_cap.total_cost_usd == r_cap.raw_net_profit_usd

    # Bonus below DEX slippage cost -> SKIP
    opp_costly = MorphoPreLiqOpportunity(
        opportunity_id="mp-costly",
        chain="ethereum",
        market_id="m-costly",
        borrower_id="b-costly",
        collateral_value_usd=D("10000"),
        debt_value_usd=D("8250"),
        lltv=D("0.86"),
        pre_lltv=D("0.82"),
        pre_lcf1=D("0.20"),
        pre_lcf2=D("0.50"),
        pre_lif1=D("1.005"),
        pre_lif2=D("1.010"),
        utilization=D("0.91"),
        rate_at_target_apr=D("0.06"),
        block_time_s=D("12"),
        dex_swap_fee_bps=D("50"),
        dex_slippage_bps=D("80"),
        gas_cost_usd=D("10"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    r_costly = evaluate_morpho_preliq_and_irm_cliff(opp_costly, now_ms=SAMPLE_NOW_MS)
    assert r_costly.executable is False
    assert r_costly.skip_reason == "PRELIQ_BONUS_BELOW_COSTS"


def test_morpho_preliq_rejects_invalid_lltv_lcf_lif_bounds():
    base = dict(
        opportunity_id="mp-bad", chain="eth", market_id="m", borrower_id="b",
        collateral_value_usd=D("1000"), debt_value_usd=D("800"),
        lltv=D("0.86"), pre_lltv=D("0.82"), pre_lcf1=D("0.2"), pre_lcf2=D("0.8"),
        pre_lif1=D("1.01"), pre_lif2=D("1.03"), utilization=D("0.90"),
        rate_at_target_apr=D("0.05"), block_time_s=D("12"),
        dex_swap_fee_bps=D("5"), dex_slippage_bps=D("5"), gas_cost_usd=D("1"),
    )
    with pytest.raises(ValueError, match="pre_lltv"):
        MorphoPreLiqOpportunity(**{**base, "pre_lltv": D("0.86")})
    with pytest.raises(ValueError, match="pre_lcf1"):
        MorphoPreLiqOpportunity(**{**base, "pre_lcf1": D("0.9"), "pre_lcf2": D("0.8")})
    with pytest.raises(ValueError, match="pre_lif1"):
        MorphoPreLiqOpportunity(**{**base, "pre_lif2": D("1.30")})  # > 1/0.82 = 1.2195
    with pytest.raises(ValueError, match="utilization"):
        MorphoPreLiqOpportunity(**{**base, "utilization": D("1.01")})


# ---------------------------------------------------------------------------
# 4. Mechanism 3: Euler V2 EVault 256-SubAccount Reverse-Dutch EVC.batch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("sub_id", [0, 1, 17, 42, 128, 255])
def test_evc_sub_account_xor_derivation_involution_and_shared_prefix(sub_id):
    owner = "0x11112222333344445555666677778888999900aa"
    derived = derive_evc_sub_account(owner, sub_id)
    assert derived == f"0x{(int(owner, 16) ^ sub_id):040x}"
    # XOR involution recovers owner identically
    assert derive_evc_sub_account(derived, sub_id) == owner
    # Top 152 bits (prefix) identical across all 256 sub-accounts
    assert (int(derived, 16) >> 8) == (int(owner, 16) >> 8)


def test_evc_sub_account_bounds_and_address_validation():
    owner = "0x11112222333344445555666677778888999900aa"
    with pytest.raises(ValueError, match="sub_account_id"):
        derive_evc_sub_account(owner, -1)
    with pytest.raises(ValueError, match="sub_account_id"):
        derive_evc_sub_account(owner, 256)
    with pytest.raises(ValueError, match="EVM address"):
        derive_evc_sub_account("0x1234", 1)


def test_euler_evc_exact_reverse_dutch_nonzero_subaccount_and_conservation():
    # collateral = 40_000, debt = 50_000, lltv = 0.80 => HF = 32_000 / 50_000 = 0.64
    # Euler V2: discount = min(1 - HF, max_discount) = min(0.36, 0.15) = 0.15 (1500 bps)
    # desired_seized = 50_000 / 0.85 > 40_000 => capped at collateral = 40_000!
    # repay = 40_000 * (1 - 0.15) = 34_000; gross = 40_000 - 34_000 = 6_000 exact!
    # dex = 20 bps (5+15) of 40_000 = 80; flash = 0 (EVC.batch); gas = 10 => total_cost = 90
    # raw_net = 6_000 - 90 = 5_910 exact!
    owner = "0x11112222333344445555666677778888999900a0"
    opp = EulerEvcLiquidationOpportunity(
        opportunity_id="eu-exact-sub17",
        chain="ethereum",
        evault_id="evault-weth",
        owner_address=owner,
        sub_account_id=17,
        collateral_value_usd=D("40000"),
        debt_value_usd=D("50000"),
        liquidation_ltv=D("0.80"),
        max_discount=D("0.15"),
        liquidation_cool_off_s=D("5"),
        last_status_check_ms=SAMPLE_NOW_MS - 10_000,
        dex_swap_fee_bps=D("5"),
        dex_slippage_bps=D("15"),
        gas_cost_usd=D("10"),
        close_factor=D("1"),
        evc_batch_flash_fee_bps=D("0"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = evaluate_euler_evc_liquidation(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.action == ACTION_EXECUTE
    assert res.sub_account_id == 17
    assert res.is_non_zero_sub_account is True
    assert res.evc_batch_zero_bp_deferred_liquidity is True
    assert res.cool_off_cleared is True
    assert res.cool_off_elapsed_s == D("10")
    assert res.cool_off_remaining_s == D("0")
    assert res.health_factor == D("0.64")
    assert res.reverse_dutch_discount == D("0.15")
    assert res.reverse_dutch_discount_bps == D("1500")
    assert res.seized_collateral_usd == D("40000")
    assert res.repay_usd == D("34000")
    assert res.gross_profit_usd == D("6000")
    assert res.dex_swap_cost_usd == D("80")
    assert res.evc_batch_flash_fee_usd == D("0")
    assert res.total_cost_usd == D("90")
    assert res.raw_net_profit_usd == D("5910")
    assert res.gross_profit_usd - res.total_cost_usd == res.raw_net_profit_usd

    # Raw 0x addresses strictly masked in result
    assert owner not in res.owner_masked
    assert "[redacted]-" in res.owner_masked
    assert "[redacted]-" in res.virtual_sub_account_masked
    assert res.owner_masked != res.virtual_sub_account_masked  # sub_id=17 != 0 => distinct XOR address!


def test_euler_evc_same_owner_prefix_across_sub_accounts_and_priority_boost():
    owner = "0x444455556666777788889999aaaabbbbcccc0000"
    common = dict(
        chain="base", evault_id="ev-base", owner_address=owner,
        collateral_value_usd=D("40000"), debt_value_usd=D("50000"),
        liquidation_ltv=D("0.80"), max_discount=D("0.15"),
        liquidation_cool_off_s=D("5"), last_status_check_ms=SAMPLE_NOW_MS - 10_000,
        dex_swap_fee_bps=D("5"), dex_slippage_bps=D("10"), gas_cost_usd=D("1"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    r0 = evaluate_euler_evc_liquidation(
        EulerEvcLiquidationOpportunity(opportunity_id="eu-0", sub_account_id=0, **common),
        now_ms=SAMPLE_NOW_MS,
    )
    r200 = evaluate_euler_evc_liquidation(
        EulerEvcLiquidationOpportunity(opportunity_id="eu-200", sub_account_id=200, **common),
        now_ms=SAMPLE_NOW_MS,
    )
    assert r0.owner_prefix_sha256 == r200.owner_prefix_sha256
    assert r0.is_non_zero_sub_account is False
    assert r200.is_non_zero_sub_account is True
    assert r200.priority_score > r0.priority_score


def test_euler_evc_cool_off_gate_exact_boundary_and_future_status_check():
    owner = "0x5555666677778888999900001111222233334444"
    common = dict(
        chain="base", evault_id="ev-cool", owner_address=owner, sub_account_id=9,
        collateral_value_usd=D("40000"), debt_value_usd=D("50000"),
        liquidation_ltv=D("0.80"), max_discount=D("0.15"),
        liquidation_cool_off_s=D("10"),
        dex_swap_fee_bps=D("5"), dex_slippage_bps=D("10"), gas_cost_usd=D("1"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    # 9.999s elapsed < 10s => BLOCKED!
    r_blocked = evaluate_euler_evc_liquidation(
        EulerEvcLiquidationOpportunity(opportunity_id="eu-blk", last_status_check_ms=SAMPLE_NOW_MS - 9_999, **common),
        now_ms=SAMPLE_NOW_MS,
    )
    assert r_blocked.executable is False
    assert r_blocked.cool_off_cleared is False
    assert r_blocked.skip_reason == "LIQUIDATION_COOL_OFF_ACTIVE"
    assert r_blocked.cool_off_remaining_s == D("0.001")

    # Exact 10.000s elapsed == 10s => CLEARED & EXECUTES!
    r_clear = evaluate_euler_evc_liquidation(
        EulerEvcLiquidationOpportunity(opportunity_id="eu-ok", last_status_check_ms=SAMPLE_NOW_MS - 10_000, **common),
        now_ms=SAMPLE_NOW_MS,
    )
    assert r_clear.executable is True
    assert r_clear.cool_off_cleared is True
    assert r_clear.cool_off_remaining_s == D("0")

    # Future last_status_check_ms > now_ms => FAIL CLOSED!
    r_future = evaluate_euler_evc_liquidation(
        EulerEvcLiquidationOpportunity(opportunity_id="eu-fut", last_status_check_ms=SAMPLE_NOW_MS + 1_000, **common),
        now_ms=SAMPLE_NOW_MS,
    )
    assert r_future.executable is False
    assert r_future.skip_reason == "FUTURE_STATUS_CHECK_TIMESTAMP"


def test_euler_evc_healthy_early_dutch_and_zero_collateral_skip_states():
    owner = "0x6666777788889999000011112222333344445555"
    common = dict(
        chain="arbitrum", evault_id="ev-arb", owner_address=owner, sub_account_id=3,
        liquidation_ltv=D("0.80"), max_discount=D("0.15"),
        liquidation_cool_off_s=D("3"), last_status_check_ms=SAMPLE_NOW_MS - 10_000,
        dex_swap_fee_bps=D("5"), dex_slippage_bps=D("15"), gas_cost_usd=D("1"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    # Healthy HF = 1.04 >= 1.0
    r_healthy = evaluate_euler_evc_liquidation(
        EulerEvcLiquidationOpportunity(
            opportunity_id="eu-ok-hf", collateral_value_usd=D("26000"), debt_value_usd=D("20000"), **common
        ),
        now_ms=SAMPLE_NOW_MS,
    )
    assert r_healthy.executable is False
    assert r_healthy.skip_reason == "ACCOUNT_HEALTHY_HF_GE_1"
    assert r_healthy.reverse_dutch_discount == D("0")

    # Early reverse-Dutch: HF = 0.9992 -> discount = 1 - HF = 8 bps < 20 bps DEX costs -> SKIP + breakeven HF reported
    r_early = evaluate_euler_evc_liquidation(
        EulerEvcLiquidationOpportunity(
            opportunity_id="eu-early", collateral_value_usd=D("24980"), debt_value_usd=D("20000"), **common
        ),
        now_ms=SAMPLE_NOW_MS,
    )
    assert r_early.executable is False
    assert r_early.skip_reason == "REVERSE_DUTCH_DISCOUNT_BELOW_COSTS"
    assert r_early.breakeven_health_factor is not None
    assert D("0") < r_early.breakeven_health_factor < r_early.health_factor
    assert r_early.reverse_dutch_discount == D("1") - r_early.health_factor

    # Zero-collateral bad debt
    r_zero = evaluate_euler_evc_liquidation(
        EulerEvcLiquidationOpportunity(
            opportunity_id="eu-zero", collateral_value_usd=D("0"), debt_value_usd=D("20000"), **common
        ),
        now_ms=SAMPLE_NOW_MS,
    )
    assert r_zero.executable is False
    assert r_zero.skip_reason == "ZERO_COLLATERAL_BAD_DEBT"
    assert r_zero.reverse_dutch_discount == D("0.15")  # at HF=0, discount hits max_discount


def test_euler_evc_debt_capped_partial_close_factor():
    # collateral = 100_000, debt = 85_000, lltv = 0.80 => HF = 80000/85000 = 16/17
    # close_factor = 0.50 => max_repay = 42_500 => desired_seized = 42_500 / (1 - d) < 100_000 (not collateral-capped)
    opp = EulerEvcLiquidationOpportunity(
        opportunity_id="eu-partial",
        chain="ethereum",
        evault_id="ev-part",
        owner_address="0x7777888899990000111122223333444455556666",
        sub_account_id=5,
        collateral_value_usd=D("100000"),
        debt_value_usd=D("100000"),
        liquidation_ltv=D("0.80"),  # HF = 0.80 => discount = min(1 - 0.80, 0.15) = 0.15 (capped)
        max_discount=D("0.15"),
        liquidation_cool_off_s=D("1"),
        last_status_check_ms=SAMPLE_NOW_MS - 5_000,
        dex_swap_fee_bps=D("5"),
        dex_slippage_bps=D("5"),
        gas_cost_usd=D("10"),
        close_factor=D("0.50"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = evaluate_euler_evc_liquidation(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.reverse_dutch_discount == D("0.15")
    assert res.seized_collateral_usd < D("100000")
    assert res.gross_profit_usd - res.total_cost_usd == res.raw_net_profit_usd


# ---------------------------------------------------------------------------
# 5. Mechanism 4: Curve PegKeeperV2 + Sky Dog.bark()/Clipper.redo() + Algebra
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("caller_share", [PEG_KEEPER_MIN_CALLER_SHARE, D("0.35"), PEG_KEEPER_MAX_CALLER_SHARE])
def test_peg_keeper_v2_valid_caller_share_range_zero_flash_and_conservation(caller_share):
    opp = PegKeeperV2Opportunity(
        opportunity_id=f"pk-{caller_share}",
        chain="ethereum",
        pool_id="crvusd-usdc-pkv2",
        peg_defense_profit_usd=D("200"),
        caller_share=caller_share,
        gas_cost_usd=D("6"),
        action_delay_s=D("900"),
        last_update_ms=SAMPLE_NOW_MS - 900_000,  # exact cooldown boundary
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = evaluate_peg_keeper_v2(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.kind == KIND_PEG_KEEPER_V2
    assert res.zero_collateral_required is True
    assert res.zero_flash_loan_required is True
    assert res.caller_share == caller_share
    assert res.cooldown_remaining_s == D("0")
    assert res.gross_profit_usd == D("200") * caller_share
    assert res.total_cost_usd == D("6")
    assert res.raw_net_profit_usd == res.gross_profit_usd - D("6")
    assert res.gross_profit_usd - res.total_cost_usd == res.raw_net_profit_usd


def test_peg_keeper_v2_rejects_out_of_band_caller_share_and_enforces_delay():
    with pytest.raises(ValueError, match="caller_share"):
        PegKeeperV2Opportunity("pk-lo", "ethereum", "p", D("100"), D("0.19"), D("5"))
    with pytest.raises(ValueError, match="caller_share"):
        PegKeeperV2Opportunity("pk-hi", "ethereum", "p", D("100"), D("0.51"), D("5"))

    # Cooldown active
    opp_cd = PegKeeperV2Opportunity(
        opportunity_id="pk-cd",
        chain="ethereum",
        pool_id="p",
        peg_defense_profit_usd=D("200"),
        caller_share=D("0.30"),
        gas_cost_usd=D("5"),
        action_delay_s=D("900"),
        last_update_ms=SAMPLE_NOW_MS - 600_000,
        timestamp_ms=SAMPLE_NOW_MS,
    )
    r_cd = evaluate_peg_keeper_v2(opp_cd, now_ms=SAMPLE_NOW_MS)
    assert r_cd.executable is False
    assert r_cd.skip_reason == "PEG_KEEPER_ACTION_DELAY_ACTIVE"
    assert r_cd.cooldown_remaining_s == D("300")

    # Caller share below gas
    opp_gas = PegKeeperV2Opportunity(
        opportunity_id="pk-gas",
        chain="ethereum",
        pool_id="p",
        peg_defense_profit_usd=D("20"),
        caller_share=D("0.20"),  # $4 gross <= $6 gas
        gas_cost_usd=D("6"),
        last_update_ms=SAMPLE_NOW_MS - 1_000_000,
        timestamp_ms=SAMPLE_NOW_MS,
    )
    r_gas = evaluate_peg_keeper_v2(opp_gas, now_ms=SAMPLE_NOW_MS)
    assert r_gas.executable is False
    assert r_gas.skip_reason == "CALLER_SHARE_BELOW_GAS"


def test_sky_dog_bark_and_clipper_redo_exact_tip_plus_chip_bounty():
    bark = SkyDogBarkOpportunity(
        opportunity_id="sky-bark-exact",
        chain="ethereum",
        ilk_id="ETH-A",
        kind=KIND_SKY_DOG_BARK,
        tip_usd=D("300"),
        chip_rate=D("0.001"),
        tab_usd=D("400000"),  # 300 + 400 = 700 gross - 12 gas = 688 net!
        gas_cost_usd=D("12"),
        health_factor=D("0.94"),
        available_hole_usd=D("1000000"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    r_bark = evaluate_sky_dog_bark(bark, now_ms=SAMPLE_NOW_MS)
    assert r_bark.executable is True
    assert r_bark.kind == KIND_SKY_DOG_BARK
    assert r_bark.zero_flash_loan_required is True
    assert r_bark.tip_usd == D("300")
    assert r_bark.chip_bounty_usd == D("400")
    assert r_bark.gross_profit_usd == D("700")
    assert r_bark.total_cost_usd == D("12")
    assert r_bark.raw_net_profit_usd == D("688")

    redo = SkyDogBarkOpportunity(
        opportunity_id="sky-redo-exact",
        chain="ethereum",
        ilk_id="WBTC-A",
        kind=KIND_SKY_CLIPPER_REDO,
        tip_usd=D("100"),
        chip_rate=D("0.001"),
        tab_usd=D("150000"),
        gas_cost_usd=D("10"),
        needs_redo=True,
        timestamp_ms=SAMPLE_NOW_MS,
    )
    r_redo = evaluate_sky_dog_bark(redo, now_ms=SAMPLE_NOW_MS)
    assert r_redo.executable is True
    assert r_redo.kind == KIND_SKY_CLIPPER_REDO
    assert r_redo.raw_net_profit_usd == D("240")


def test_sky_dog_bark_skips_healthy_hole_exceeded_or_unready_redo():
    # Healthy vault cannot bark
    r_healthy = evaluate_sky_dog_bark(
        SkyDogBarkOpportunity(
            "sky-h", "ethereum", "ETH-A", D("300"), D("0.001"), D("100000"), D("10"),
            kind=KIND_SKY_DOG_BARK, health_factor=D("1.00"), timestamp_ms=SAMPLE_NOW_MS,
        ),
        now_ms=SAMPLE_NOW_MS,
    )
    assert r_healthy.executable is False
    assert r_healthy.skip_reason == "VAULT_HEALTHY_CANNOT_BARK"

    # Dog hole ceiling exceeded
    r_hole = evaluate_sky_dog_bark(
        SkyDogBarkOpportunity(
            "sky-hole", "ethereum", "ETH-A", D("300"), D("0.001"), D("500000"), D("10"),
            kind=KIND_SKY_DOG_BARK, health_factor=D("0.92"), available_hole_usd=D("200000"),
            timestamp_ms=SAMPLE_NOW_MS,
        ),
        now_ms=SAMPLE_NOW_MS,
    )
    assert r_hole.executable is False
    assert r_hole.skip_reason == "DOG_HOLE_CAPACITY_EXCEEDED"

    # Clipper redo not eligible
    r_noredo = evaluate_sky_dog_bark(
        SkyDogBarkOpportunity(
            "sky-nr", "ethereum", "ETH-A", D("100"), D("0.001"), D("100000"), D("10"),
            kind=KIND_SKY_CLIPPER_REDO, needs_redo=False, timestamp_ms=SAMPLE_NOW_MS,
        ),
        now_ms=SAMPLE_NOW_MS,
    )
    assert r_noredo.executable is False
    assert r_noredo.skip_reason == "AUCTION_NOT_ELIGIBLE_FOR_REDO"


def test_algebra_integral_fee_decay_triggers_and_proves_static_fee_bot_misses():
    # KittenSwap (HyperEVM) vs HyperSwap static 5 bps neighbor:
    # algebra_price = 100.00, neighbor_price = 100.25 => exact 25 bps dislocation!
    # neighbor_static_fee = 5 bps, slippage = 3 bps, flash = 0 bps => decay threshold = 17 bps!
    # live_fee_bp decayed to 7 bps (< 17 bps) => net edge = +10 bps on $50,000 = $50 - $0.05 gas = $49.95!
    # Static-fee bot assumes 30 bps => total fee 38 bps > 25 bps => static_bot_net = -$65.05 => MISSES IT!
    opp = AlgebraFeeDecayOpportunity(
        opportunity_id="alg-kitten-exact",
        chain="hyperevm",
        algebra_venue="kittenswap",
        neighbor_venue="hyperswap",
        pair="HYPE/USDC",
        algebra_price_usd=D("100.00"),
        neighbor_price_usd=D("100.25"),
        live_fee_bp=D("7"),
        peak_volatility_fee_bp=D("70"),
        base_fee_bp=D("4"),
        neighbor_static_fee_bp=D("5"),
        static_bot_assumed_fee_bp=D("30"),
        max_arb_size_usd=D("50000"),
        gas_cost_usd=D("0.05"),
        slippage_bps=D("3"),
        flash_loan_fee_bps=D("0"),
        decay_window_blocks=2,
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = evaluate_algebra_fee_decay(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.kind == KIND_ALGEBRA_FEE_DECAY
    assert res.arb_direction == "BUY_ALGEBRA_SELL_NEIGHBOR"
    assert res.dislocation_bps == D("25")
    assert res.fee_decay_threshold_bp == D("17")
    assert res.live_fee_bp == D("7")
    assert res.gross_profit_usd == D("125")
    assert res.total_cost_usd == D("75.05")  # (7+5+3)=15 bps of 50k = 75 + 0.05 gas
    assert res.raw_net_profit_usd == D("49.95")
    assert res.gross_profit_usd - res.total_cost_usd == res.raw_net_profit_usd

    # Static-fee bot blindspot proof!
    assert res.static_bot_net_usd == D("-65.05")
    assert res.static_bot_misses_trade is True
    assert res.decay_window_blocks == 2


def test_algebra_reverse_direction_predecay_skip_and_flat_skip():
    # Reverse direction (SparkDEX V4 Flare higher than Enosys V3)
    opp_rev = AlgebraFeeDecayOpportunity(
        opportunity_id="alg-sparkdex-rev",
        chain="flare",
        algebra_venue="sparkdex_v4",
        neighbor_venue="enosys_v3",
        pair="FXRP/WFLR",
        algebra_price_usd=D("100.30"),
        neighbor_price_usd=D("100.00"),
        live_fee_bp=D("8"),
        peak_volatility_fee_bp=D("80"),
        base_fee_bp=D("5"),
        neighbor_static_fee_bp=D("5"),
        static_bot_assumed_fee_bp=D("30"),
        max_arb_size_usd=D("40000"),
        gas_cost_usd=D("0.01"),
        slippage_bps=D("4"),
        decay_window_blocks=3,
        timestamp_ms=SAMPLE_NOW_MS,
    )
    r_rev = evaluate_algebra_fee_decay(opp_rev, now_ms=SAMPLE_NOW_MS)
    assert r_rev.executable is True
    assert r_rev.arb_direction == "BUY_NEIGHBOR_SELL_ALGEBRA"
    assert r_rev.static_bot_misses_trade is True

    # Pre-decay: live_fee_bp still above threshold => SKIP
    opp_pre = AlgebraFeeDecayOpportunity(
        opportunity_id="alg-camelot-pre",
        chain="arbitrum",
        algebra_venue="camelot_v3",
        neighbor_venue="univ3",
        pair="ARB/WETH",
        algebra_price_usd=D("100.00"),
        neighbor_price_usd=D("100.25"),
        live_fee_bp=D("20"),  # >= threshold 17 bps => SKIP
        peak_volatility_fee_bp=D("80"),
        base_fee_bp=D("5"),
        neighbor_static_fee_bp=D("5"),
        static_bot_assumed_fee_bp=D("30"),
        max_arb_size_usd=D("40000"),
        gas_cost_usd=D("0.10"),
        slippage_bps=D("3"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    r_pre = evaluate_algebra_fee_decay(opp_pre, now_ms=SAMPLE_NOW_MS)
    assert r_pre.executable is False
    assert r_pre.skip_reason == "LIVE_FEE_ABOVE_DECAY_THRESHOLD"

    # Flat prices => SKIP
    opp_flat = AlgebraFeeDecayOpportunity(
        opportunity_id="alg-flat",
        chain="hyperevm",
        algebra_venue="kittenswap",
        neighbor_venue="prjx",
        pair="HYPE/USDC",
        algebra_price_usd=D("25.00"),
        neighbor_price_usd=D("25.00"),
        live_fee_bp=D("5"),
        peak_volatility_fee_bp=D("60"),
        base_fee_bp=D("4"),
        neighbor_static_fee_bp=D("5"),
        static_bot_assumed_fee_bp=D("30"),
        max_arb_size_usd=D("20000"),
        gas_cost_usd=D("0.01"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    r_flat = evaluate_algebra_fee_decay(opp_flat, now_ms=SAMPLE_NOW_MS)
    assert r_flat.executable is False
    assert r_flat.skip_reason == "NO_PRICE_DISLOCATION"


def test_keeper_and_algebra_unified_dispatcher_accepts_mappings_and_rejects_bad_kind():
    r1 = evaluate_keeper_and_algebra_decay(
        {
            "kind": KIND_PEG_KEEPER_V2,
            "opportunity_id": "d-pk",
            "chain": "ethereum",
            "pool_id": "crvusd-usdt",
            "peg_defense_profit_usd": D("100"),
            "caller_share": D("0.40"),
            "gas_cost_usd": D("5"),
            "last_update_ms": SAMPLE_NOW_MS - 1_000_000,
            "timestamp_ms": SAMPLE_NOW_MS,
        },
        now_ms=SAMPLE_NOW_MS,
    )
    assert r1.executable is True and r1.kind == KIND_PEG_KEEPER_V2

    r2 = evaluate_keeper_and_algebra_decay(
        {
            "kind": KIND_SKY_DOG_BARK,
            "opportunity_id": "d-bark",
            "chain": "ethereum",
            "ilk_id": "ETH-B",
            "tip_usd": D("300"),
            "chip_rate": D("0.001"),
            "tab_usd": D("50000"),
            "gas_cost_usd": D("10"),
            "health_factor": D("0.90"),
            "timestamp_ms": SAMPLE_NOW_MS,
        },
        now_ms=SAMPLE_NOW_MS,
    )
    assert r2.executable is True and r2.kind == KIND_SKY_DOG_BARK

    with pytest.raises(ValueError, match="unsupported keeper/algebra kind"):
        evaluate_keeper_and_algebra_decay({"kind": "unknown_kind"})


# ---------------------------------------------------------------------------
# 6. Fail-Closed NaN / Inf / Negative / Bool / Stale / Future Input Guards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_num", [Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity"), float("nan"), float("inf"), True, None, ""])
def test_fail_closed_on_nan_inf_bool_none_across_mechanisms(bad_num):
    with pytest.raises(ValueError):
        TokenJarBalance("t1", "WETH", bad_num, D("5"), D("1"))

    with pytest.raises(ValueError):
        MorphoPreLiqOpportunity(
            "mp", "eth", "m", "b", bad_num, D("800"), D("0.86"), D("0.82"),
            D("0.2"), D("0.8"), D("1.01"), D("1.03"), D("0.95"), D("0.08"),
            D("12"), D("5"), D("5"), D("1"),
        )

    with pytest.raises(ValueError):
        EulerEvcLiquidationOpportunity(
            "eu", "eth", "ev", "0x1111222233334444555566667777888899990000", 1,
            bad_num, D("1000"), D("0.80"), D("0.15"), D("5"), SAMPLE_NOW_MS - 10_000,
            D("5"), D("5"), D("1"),
        )

    with pytest.raises(ValueError):
        PegKeeperV2Opportunity("pk", "eth", "p", bad_num, D("0.30"), D("5"))

    with pytest.raises(ValueError):
        SkyDogBarkOpportunity("sk", "eth", "ETH-A", bad_num, D("0.001"), D("1000"), D("5"))

    with pytest.raises(ValueError):
        AlgebraFeeDecayOpportunity(
            "al", "hyperevm", "kittenswap", "hyperswap", "HYPE/USDC",
            bad_num, D("25"), D("8"), D("60"), D("4"), D("5"), D("30"), D("10000"), D("0.01"),
        )


def test_fail_closed_on_negative_and_out_of_bounds_values():
    with pytest.raises(ValueError):
        TokenJarBalance("t1", "WETH", D("-1"), D("5"), D("1"))
    with pytest.raises(ValueError):
        TokenJarBalance("t1", "WETH", D("100"), D("9999"), D("1"), dex_swap_fee_bps=D("1"))
    with pytest.raises(ValueError):
        SkyDogBarkOpportunity("sk", "eth", "ETH-A", D("100"), D("0.001"), D("0"), D("5"))
    with pytest.raises(ValueError):
        AlgebraFeeDecayOpportunity(
            "al", "hyperevm", "kittenswap", "hyperswap", "HYPE/USDC",
            D("25"), D("25.1"), D("3"), D("60"), D("5"), D("5"), D("30"), D("10000"), D("0.01"),
        )  # live_fee_bp < base_fee_bp


def test_stale_and_future_telemetry_fail_closed_across_all_4_mechanisms():
    snap = sample_hidden_gems_snapshot(SAMPLE_NOW_MS)
    stale_now = SAMPLE_NOW_MS + 120_000  # 120s old > max_telemetry_age_ms
    future_now = SAMPLE_NOW_MS - 60_000  # timestamps in the future relative to clock

    for check_now, expected_reason in ((stale_now, "STALE_TELEMETRY"), (future_now, "FUTURE_TELEMETRY")):
        r_fp = optimize_firepit_release(snap.firepit_opportunities[0], now_ms=check_now)
        r_mp = evaluate_morpho_preliq_and_irm_cliff(snap.morpho_preliq_opportunities[0], now_ms=check_now)
        r_eu = evaluate_euler_evc_liquidation(snap.euler_evc_opportunities[0], now_ms=check_now)
        r_ka = evaluate_keeper_and_algebra_decay(snap.keeper_and_algebra_opportunities[0], now_ms=check_now)
        for res in (r_fp, r_mp, r_eu, r_ka):
            assert res.executable is False
            assert res.skip_reason == expected_reason
            assert res.executable_net_profit_usd == D("0")


def test_unknown_snapshot_keys_fail_closed():
    with pytest.raises(ValueError, match="unknown snapshot keys"):
        evaluate_hidden_gems_suite({"unexpected_field": []}, now_ms=SAMPLE_NOW_MS)


# ---------------------------------------------------------------------------
# 7. Unified Evaluator, Conservation, Tamper Verification, Causality & CLI
# ---------------------------------------------------------------------------


def test_evaluate_hidden_gems_suite_full_sample_conservation_and_alpha_metrics():
    snap = sample_hidden_gems_snapshot(SAMPLE_NOW_MS)
    events = sample_causal_hidden_gems_events(SAMPLE_NOW_MS)
    report = evaluate_hidden_gems_suite(snap, now_ms=SAMPLE_NOW_MS, historical_events=events)

    assert verify_hidden_gems_report(report) is True
    summary = report["summary"]
    assert summary["pnl_conserved"] is True
    assert summary["pnl_conservation_error_usd"] == "0"
    assert summary["zero_collateral_verified"] is True
    assert summary["active_verticals_count"] == 4
    assert summary["causality_passed"] is True

    # Exact structural alpha proofs in the sample suite
    assert summary["firepit_early_breakeven_wins"] == 2
    assert D(summary["firepit_total_long_tail_alpha_usd"]) > D("0")
    assert summary["morpho_preliq_exclusive_wins"] == 1
    assert summary["euler_nonzero_subaccount_wins"] == 1
    assert summary["algebra_static_bot_blindspot_wins"] == 2

    # Exact additive PnL conservation after JSON string serialization
    gross = D(summary["total_executable_gross_usd"])
    cost = D(summary["total_executable_cost_usd"])
    net = D(summary["total_executable_net_usd"])
    assert gross - cost == net
    assert net > D("0")

    # Zero raw 0x40 addresses anywhere in serialized canonical JSON!
    raw_json = json.dumps(report, sort_keys=True)
    assert not re.search(r"0x[0-9a-fA-F]{40}", raw_json)
    assert not re.search(r"0x[0-9a-fA-F]{64}", raw_json)


def test_verify_hidden_gems_report_detects_tampering():
    report = evaluate_hidden_gems_suite(sample_hidden_gems_snapshot(SAMPLE_NOW_MS), now_ms=SAMPLE_NOW_MS)
    assert verify_hidden_gems_report(report) is True

    # Tamper with summary net profit
    t1 = copy.deepcopy(report)
    t1["summary"]["total_executable_net_usd"] = "999999"
    assert verify_hidden_gems_report(t1) is False

    # Tamper with paper/live flags
    t2 = copy.deepcopy(report)
    t2["live_order_capable"] = True
    assert verify_hidden_gems_report(t2) is False

    # Tamper with digest
    t3 = copy.deepcopy(report)
    t3["report_sha256"] = "0" * 64
    assert verify_hidden_gems_report(t3) is False

    # Tamper with schema
    t4 = copy.deepcopy(report)
    t4["schema"] = "tampered"
    assert verify_hidden_gems_report(t4) is False

    # Non-mapping
    assert verify_hidden_gems_report("not-a-dict") is False  # type: ignore[arg-type]


def test_prove_causality_passes_all_5_counterfactuals_and_matches_replay_harness():
    events = sample_causal_hidden_gems_events(SAMPLE_NOW_MS)
    proof = prove_causality(events, seed=7)
    assert proof["passed"] is True
    assert proof["offending_index"] is None
    assert proof["cuts_checked"] == len(events) - 1
    assert proof["perturbations_checked"] == ("truncate", "shuffle", "reverse", "negate", "perturb")
    assert len(proof["prefix_sha256"]) == len(events) - 1
    for h in proof["prefix_sha256"].values():
        assert len(h) == 64

    # Cross-check with APEX shared replay_harness.prove_causality
    harness_proof = harness_prove_causality(causal_hidden_gems_series, events, seed=7)
    assert harness_proof["passed"] is True
    assert harness_proof["offending_index"] is None


def test_prove_causality_negative_lookahead_detection():
    events = sample_causal_hidden_gems_events(SAMPLE_NOW_MS)

    def leaky_signal(rows):
        # Deliberate 1-step future lookahead leak!
        base = causal_hidden_gems_series(rows)
        leaked = []
        for idx, val in enumerate(base):
            future_bonus = base[idx + 1] if idx + 1 < len(base) else 0
            leaked.append(val ^ future_bonus)
        return leaked

    proof = prove_causality(events, seed=0, fn=leaky_signal)
    assert proof["passed"] is False
    assert proof["cut"] == 1
    assert proof["perturbation"] == "truncate"
    assert proof["offending_index"] == 0


def test_cli_offline_sample_atomic_host_path_free_and_deterministic(tmp_path):
    out1 = tmp_path / "firepit_preliq_evc_1.json"
    out2 = tmp_path / "firepit_preliq_evc_2.json"

    proc1 = subprocess.run(
        [
            sys.executable,
            "-X",
            "specialize=0",
            "-m",
            "apex.firepit_preliq_evc_engine",
            "--offline-sample",
            "--out",
            str(out1),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc1.returncode == 0, proc1.stderr
    assert out1.is_file()
    # Zero leftover temp files in directory
    assert not list(tmp_path.glob("*.tmp"))

    # Host-path-free stdout and output file
    stdout_obj = json.loads(proc1.stdout)
    assert stdout_obj["out_file"] == out1.name
    assert str(tmp_path) not in proc1.stdout
    assert "Users" not in proc1.stdout and "/home/" not in proc1.stdout

    raw_text = out1.read_text(encoding="utf-8")
    assert str(tmp_path) not in raw_text
    assert not re.search(r"[A-Za-z]:\\", raw_text)
    report1 = json.loads(raw_text)
    assert verify_hidden_gems_report(report1) is True

    # Deterministic repeat run via in-process main() with --json
    rc2 = main(["--offline-sample", "--out", str(out2), "--json"])
    assert rc2 == 0
    report2 = json.loads(out2.read_text(encoding="utf-8"))
    assert report1["report_sha256"] == report2["report_sha256"]
    assert verify_hidden_gems_report(report2) is True


# ---------------------------------------------------------------------------
# 8. Extended Edge Cases, Boundary Proofs & Config/Serialization Invariants
# ---------------------------------------------------------------------------


def test_firepit_15_token_lower_bound_and_mapping_coercion():
    balances = [
        {"token_id": "m1", "symbol": "WETH", "spot_value_usd": "6000", "dex_unwind_slippage_bps": "4", "marginal_swap_gas_usd": "0.05"},
        {"token_id": "m2", "symbol": "USDC", "spot_value_usd": "4300", "dex_unwind_slippage_bps": "1", "marginal_swap_gas_usd": "0.04"},
        {"token_id": "m3", "symbol": "WBTC", "spot_value_usd": "2400", "dex_unwind_slippage_bps": "6", "marginal_swap_gas_usd": "0.05"},
        {"token_id": "m4", "symbol": "USDT", "spot_value_usd": "1650", "dex_unwind_slippage_bps": "2", "marginal_swap_gas_usd": "0.04"},
    ]
    for i in range(1, 10):
        balances.append(
            {"token_id": f"lt-{i}", "symbol": f"T{i}", "spot_value_usd": "200", "dex_unwind_slippage_bps": "15", "marginal_swap_gas_usd": "0.06"}
        )
    balances.append({"token_id": "dust", "symbol": "D", "spot_value_usd": "0.02", "dex_unwind_slippage_bps": "10", "marginal_swap_gas_usd": "0.05"})
    balances.append({"token_id": "fot", "symbol": "F", "spot_value_usd": "400", "dex_unwind_slippage_bps": "10", "marginal_swap_gas_usd": "0.05", "fee_on_transfer": True})
    assert len(balances) == 15

    res = optimize_firepit_release(
        {
            "opportunity_id": "fp-15-dict",
            "chain": "base",
            "token_jar_id": "jar-base-15",
            "threshold_uni": "2000",
            "uni_spot_price_usd": "7.50",
            "uni_buy_slippage_bps": "30",
            "base_release_gas_usd": "0.25",
            "balances": balances,
            "timestamp_ms": SAMPLE_NOW_MS,
        },
        now_ms=SAMPLE_NOW_MS,
    )
    assert res.total_jar_tokens == 15
    assert res.selected_token_count == 13
    assert res.beats_naive_top4_early_breakeven is True
    assert D("5") <= res.breakeven_earlier_pct <= D("15")
    assert res.executable is True
    assert res.gross_profit_usd - res.total_cost_usd == res.long_tail_basket_net_usd


def test_firepit_all_majors_profitable_and_uni_buy_slippage_exactness():
    opp = FirepitReleaseOpportunity(
        opportunity_id="fp-both-pos",
        chain="ethereum",
        token_jar_id="jar-pos",
        threshold_uni=D("4000"),
        uni_spot_price_usd=D("8.00"),  # $32,000 spot
        uni_buy_slippage_bps=D("50"),  # 50 bps = $160 exact slippage!
        base_release_gas_usd=D("40"),  # fixed_release_cost = $32,200 exact!
        balances=(
            TokenJarBalance("m1", "WETH", D("15000"), D("0"), D("5"), D("0")),
            TokenJarBalance("m2", "USDC", D("10000"), D("0"), D("5"), D("0")),
            TokenJarBalance("m3", "WBTC", D("6000"), D("0"), D("5"), D("0")),
            TokenJarBalance("m4", "USDT", D("4000"), D("0"), D("5"), D("0")),
            TokenJarBalance("lt1", "LINK", D("2000"), D("0"), D("5"), D("0")),
        ),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = optimize_firepit_release(opp, now_ms=SAMPLE_NOW_MS)
    assert res.uni_burn_spot_usd == D("32000")
    assert res.uni_buy_slippage_usd == D("160")
    assert res.fixed_release_cost_usd == D("32200")
    assert res.naive_top4_net_usd == D("2780")  # positive already
    assert res.long_tail_basket_net_usd == D("4775")
    assert res.long_tail_alpha_usd == D("1995")
    assert res.beats_naive_top4_early_breakeven is False  # naive top-4 was already positive
    assert res.breakeven_earlier_pct > D("5")
    assert res.executable is True


def test_firepit_early_breakeven_priority_boost_and_config_validation():
    opp_early = FirepitReleaseOpportunity(
        opportunity_id="fp-early-prio",
        chain="ethereum",
        token_jar_id="jar-p",
        threshold_uni=D("100"),
        uni_spot_price_usd=D("10"),
        uni_buy_slippage_bps=D("0"),
        base_release_gas_usd=D("0"),
        balances=(
            TokenJarBalance("m1", "A", D("300"), D("0"), D("0"), D("0")),
            TokenJarBalance("m2", "B", D("250"), D("0"), D("0"), D("0")),
            TokenJarBalance("m3", "C", D("200"), D("0"), D("0"), D("0")),
            TokenJarBalance("m4", "D", D("200"), D("0"), D("0"), D("0")),  # top4 = 950 < 1000
            TokenJarBalance("lt", "E", D("250"), D("0"), D("0"), D("0")),  # total = 1200 -> net = 200
        ),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    opp_non_early = FirepitReleaseOpportunity(
        opportunity_id="fp-late-prio",
        chain="ethereum",
        token_jar_id="jar-p2",
        threshold_uni=D("100"),
        uni_spot_price_usd=D("10"),
        uni_buy_slippage_bps=D("0"),
        base_release_gas_usd=D("0"),
        balances=(
            TokenJarBalance("m1", "A", D("1200"), D("0"), D("0"), D("0")),  # top4 = 1200 -> net = 200
        ),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    r_early = optimize_firepit_release(opp_early, now_ms=SAMPLE_NOW_MS)
    r_late = optimize_firepit_release(opp_non_early, now_ms=SAMPLE_NOW_MS)
    assert r_early.executable_net_profit_usd == r_late.executable_net_profit_usd == D("200")
    assert r_early.priority_score > r_late.priority_score

    with pytest.raises(ValueError):
        FirepitConfig(min_net_profit_usd=D("0"))
    with pytest.raises(ValueError):
        FirepitConfig(max_tokens_per_release=0)
    with pytest.raises(ValueError):
        FirepitConfig(max_tokens_per_release=257)
    with pytest.raises(ValueError, match="unknown"):
        optimize_firepit_release({"opportunity_id": "x", "bogus": 1})


@pytest.mark.parametrize("frac", [D("0.10"), D("0.25"), D("0.50"), D("0.75"), D("0.90")])
def test_morpho_preliq_linear_ramp_exactness_across_interior(frac):
    # pre_lltv=0.80, lltv=0.90 => ltv = 0.80 + 0.10 * frac
    debt = (D("0.80") + D("0.10") * frac) * D("100000")
    opp = MorphoPreLiqOpportunity(
        opportunity_id=f"mp-frac-{frac}",
        chain="ethereum",
        market_id="m-ramp",
        borrower_id="b-ramp",
        collateral_value_usd=D("100000"),
        debt_value_usd=debt,
        lltv=D("0.90"),
        pre_lltv=D("0.80"),
        pre_lcf1=D("0.20"),
        pre_lcf2=D("0.80"),
        pre_lif1=D("1.01"),
        pre_lif2=D("1.05"),
        utilization=D("0.94"),
        rate_at_target_apr=D("0.08"),
        block_time_s=D("12"),
        dex_swap_fee_bps=D("5"),
        dex_slippage_bps=D("5"),
        gas_cost_usd=D("5"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = evaluate_morpho_preliq_and_irm_cliff(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.fires_before_standard_hf_breach is True
    assert res.ramp_progress == frac
    assert res.effective_pre_lcf == D("0.20") + frac * D("0.60")
    assert res.effective_pre_lif == D("1.01") + frac * D("0.04")
    assert res.gross_profit_usd - res.total_cost_usd == res.raw_net_profit_usd


def test_morpho_adaptive_irm_curve_multipliers_and_utilization_monotonicity():
    cfg = MorphoPreLiqConfig()
    # Canonical Morpho curve multipliers: U=0 -> 0.25, U=0.90 -> 1.0, U=0.95 -> 2.5, U=1.00 -> 4.0
    assert mod._irm_err_and_curve(D("0.00"), cfg.target_utilization, cfg.curve_steepness)[1] == D("0.25")
    assert mod._irm_err_and_curve(D("0.90"), cfg.target_utilization, cfg.curve_steepness)[1] == D("1")
    assert mod._irm_err_and_curve(D("0.95"), cfg.target_utilization, cfg.curve_steepness)[1] == D("2.5")
    assert mod._irm_err_and_curve(D("1.00"), cfg.target_utilization, cfg.curve_steepness)[1] == D("4")

    # Higher utilization strictly decreases blocks until breach
    utils = (D("0.50"), D("0.90"), D("0.93"), D("0.96"), D("0.99"))
    blocks = [
        predict_adaptive_irm_breach_blocks(D("0.80"), D("0.86"), u, D("0.08"), D("12"), config=cfg)["blocks"]
        for u in utils
    ]
    assert blocks[0] > blocks[1] > blocks[2] > blocks[3] > blocks[4] > 0


def test_morpho_preliq_nonzero_flash_fee_min_hurdle_and_config_guards():
    opp_flash = MorphoPreLiqOpportunity(
        opportunity_id="mp-fl",
        chain="ethereum",
        market_id="m",
        borrower_id="b",
        collateral_value_usd=D("100000"),
        debt_value_usd=D("84000"),
        lltv=D("0.86"),
        pre_lltv=D("0.82"),
        pre_lcf1=D("0.20"),
        pre_lcf2=D("0.80"),
        pre_lif1=D("1.01"),
        pre_lif2=D("1.03"),
        utilization=D("0.93"),
        rate_at_target_apr=D("0.08"),
        block_time_s=D("12"),
        dex_swap_fee_bps=D("5"),
        dex_slippage_bps=D("5"),
        flash_loan_fee_bps=D("5"),  # non-zero flash override
        gas_cost_usd=D("5"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    r_fl = evaluate_morpho_preliq_and_irm_cliff(opp_flash, now_ms=SAMPLE_NOW_MS)
    assert r_fl.on_preliquidate_zero_flash is False
    assert r_fl.flash_loan_fee_usd == D("21")  # 5 bps of 42_000
    assert r_fl.gross_profit_usd - r_fl.total_cost_usd == r_fl.raw_net_profit_usd

    # Positive net profit below high hurdle -> BELOW_MIN_NET_PROFIT_HURDLE
    r_low = evaluate_morpho_preliq_and_irm_cliff(
        opp_flash, config=MorphoPreLiqConfig(min_net_profit_usd=D("10000")), now_ms=SAMPLE_NOW_MS
    )
    assert r_low.executable is False
    assert r_low.skip_reason == "BELOW_MIN_NET_PROFIT_HURDLE"

    with pytest.raises(ValueError):
        MorphoPreLiqConfig(curve_steepness=D("1"))
    with pytest.raises(ValueError):
        MorphoPreLiqConfig(min_rate_at_target_apr=D("1"), max_rate_at_target_apr=D("1"))
    with pytest.raises(ValueError, match="unknown"):
        evaluate_morpho_preliq_and_irm_cliff({"opportunity_id": "x", "extra": 1})


@pytest.mark.parametrize(
    ("hf", "max_d", "expected_d"),
    [
        # Euler V2 (EVK): discount = min(1 - HF, max_discount) — Wave 58 fix of max_discount * (1 - HF)
        (D("0.99"), D("0.15"), D("0.01")),
        (D("0.90"), D("0.15"), D("0.10")),
        (D("0.95"), D("0.15"), D("0.05")),
        (D("0.50"), D("0.15"), D("0.15")),
        (D("0.10"), D("0.20"), D("0.20")),
        (D("0.00"), D("0.15"), D("0.15")),
    ],
)
def test_euler_evc_reverse_dutch_formula_exact_across_hf_grid(hf, max_d, expected_d):
    # Choose lltv = 0.80, debt = 80_000 => collateral = hf * 100_000 gives exact HF = hf!
    opp = EulerEvcLiquidationOpportunity(
        opportunity_id=f"eu-hf-{hf}",
        chain="base",
        evault_id="ev-grid",
        owner_address="0x8888999900001111222233334444555566667700",
        sub_account_id=77,
        collateral_value_usd=hf * D("100000"),
        debt_value_usd=D("80000"),
        liquidation_ltv=D("0.80"),
        max_discount=max_d,
        liquidation_cool_off_s=D("1"),
        last_status_check_ms=SAMPLE_NOW_MS - 5_000,
        dex_swap_fee_bps=D("1"),
        dex_slippage_bps=D("1"),
        gas_cost_usd=D("0.10"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = evaluate_euler_evc_liquidation(opp, now_ms=SAMPLE_NOW_MS)
    assert res.health_factor == hf
    assert res.reverse_dutch_discount == expected_d
    assert res.reverse_dutch_discount_bps == expected_d * D("10000")


def test_euler_evc_all_256_subaccounts_unique_and_share_prefix():
    owner = "0xabcdef0123456789abcdef0123456789abcdef42"
    addrs = [derive_evc_sub_account(owner, sid) for sid in range(256)]
    assert len(set(addrs)) == 256
    prefix = int(owner, 16) >> 8
    assert all((int(a, 16) >> 8) == prefix for a in addrs)


def test_euler_evc_unreachable_breakeven_hf_and_nonzero_flash_and_config_guards():
    # Tiny $10 collateral with $50 gas => even max_discount (15%) can't cover gas => breakeven_hf is None!
    opp = EulerEvcLiquidationOpportunity(
        opportunity_id="eu-tiny",
        chain="ethereum",
        evault_id="ev-tiny",
        owner_address="0x9999000011112222333344445555666677778800",
        sub_account_id=4,
        collateral_value_usd=D("10"),
        debt_value_usd=D("20"),
        liquidation_ltv=D("0.80"),
        max_discount=D("0.15"),
        liquidation_cool_off_s=D("1"),
        last_status_check_ms=SAMPLE_NOW_MS - 5_000,
        dex_swap_fee_bps=D("5"),
        dex_slippage_bps=D("5"),
        evc_batch_flash_fee_bps=D("5"),
        gas_cost_usd=D("50"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = evaluate_euler_evc_liquidation(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is False
    assert res.evc_batch_zero_bp_deferred_liquidity is False
    assert res.breakeven_health_factor is None
    assert res.skip_reason == "REVERSE_DUTCH_DISCOUNT_BELOW_COSTS"

    with pytest.raises(ValueError):
        EulerEvcConfig(min_net_profit_usd=D("-1"))
    with pytest.raises(ValueError, match="unknown"):
        evaluate_euler_evc_liquidation({"opportunity_id": "x", "unknown": 1})


def test_peg_keeper_v2_zero_profit_future_update_and_min_hurdle():
    # Zero peg profit
    r_zero = evaluate_peg_keeper_v2(
        PegKeeperV2Opportunity(
            "pk-0", "ethereum", "p", D("0"), D("0.30"), D("0"),
            last_update_ms=SAMPLE_NOW_MS - 1_000_000, timestamp_ms=SAMPLE_NOW_MS,
        ),
        now_ms=SAMPLE_NOW_MS,
    )
    assert r_zero.executable is False and r_zero.skip_reason == "NO_PEG_DEFENSE_PROFIT"

    # Future last_update_ms
    r_fut = evaluate_peg_keeper_v2(
        PegKeeperV2Opportunity(
            "pk-fut", "ethereum", "p", D("100"), D("0.30"), D("1"),
            last_update_ms=SAMPLE_NOW_MS + 1_000, timestamp_ms=SAMPLE_NOW_MS,
        ),
        now_ms=SAMPLE_NOW_MS,
    )
    assert r_fut.executable is False and r_fut.skip_reason == "FUTURE_LAST_UPDATE_TIMESTAMP"

    # Positive net below hurdle ($1.50 < $2.00)
    r_low = evaluate_peg_keeper_v2(
        PegKeeperV2Opportunity(
            "pk-low", "ethereum", "p", D("10"), D("0.25"), D("1"),
            last_update_ms=SAMPLE_NOW_MS - 1_000_000, timestamp_ms=SAMPLE_NOW_MS,
        ),
        now_ms=SAMPLE_NOW_MS,
    )
    assert r_low.executable is False and r_low.skip_reason == "BELOW_MIN_NET_PROFIT_HURDLE"


def test_sky_dog_bark_exact_hole_boundary_and_bounty_below_gas_and_hurdle():
    # Exact tab == available_hole_usd => EXECUTES!
    r_eq = evaluate_sky_dog_bark(
        SkyDogBarkOpportunity(
            "sky-eq", "ethereum", "ETH-A", D("300"), D("0.001"), D("100000"), D("10"),
            health_factor=D("0.90"), available_hole_usd=D("100000"), timestamp_ms=SAMPLE_NOW_MS,
        ),
        now_ms=SAMPLE_NOW_MS,
    )
    assert r_eq.executable is True and r_eq.raw_net_profit_usd == D("390")

    # Bounty <= gas => KICK_BOUNTY_BELOW_GAS
    r_gas = evaluate_sky_dog_bark(
        SkyDogBarkOpportunity(
            "sky-g", "ethereum", "ETH-A", D("5"), D("0"), D("1000"), D("10"),
            health_factor=D("0.90"), timestamp_ms=SAMPLE_NOW_MS,
        ),
        now_ms=SAMPLE_NOW_MS,
    )
    assert r_gas.executable is False and r_gas.skip_reason == "KICK_BOUNTY_BELOW_GAS"

    # Positive net $3 < $5 hurdle => BELOW_MIN_NET_PROFIT_HURDLE
    r_hurdle = evaluate_sky_dog_bark(
        SkyDogBarkOpportunity(
            "sky-h", "ethereum", "ETH-A", D("8"), D("0"), D("1000"), D("5"),
            health_factor=D("0.90"), timestamp_ms=SAMPLE_NOW_MS,
        ),
        now_ms=SAMPLE_NOW_MS,
    )
    assert r_hurdle.executable is False and r_hurdle.skip_reason == "BELOW_MIN_NET_PROFIT_HURDLE"


def test_algebra_flash_clamp_no_blindspot_gas_eats_edge_and_config_guards():
    # max_arb_size clamped by max_flash_loan_usd; static_bot assumes same live fee => static_bot_misses_trade=False
    opp_clamp = AlgebraFeeDecayOpportunity(
        opportunity_id="alg-clamp",
        chain="hyperevm",
        algebra_venue="kittenswap",
        neighbor_venue="hyperswap",
        pair="HYPE/USDC",
        algebra_price_usd=D("100"),
        neighbor_price_usd=D("100.30"),  # 30 bps
        live_fee_bp=D("8"),
        peak_volatility_fee_bp=D("60"),
        base_fee_bp=D("4"),
        neighbor_static_fee_bp=D("5"),
        static_bot_assumed_fee_bp=D("8"),  # same as live => static bot also sees profit!
        max_arb_size_usd=D("100000"),
        max_flash_loan_usd=D("10000"),     # clamps to 10_000!
        gas_cost_usd=D("1"),
        slippage_bps=D("2"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    r_c = evaluate_algebra_fee_decay(opp_clamp, now_ms=SAMPLE_NOW_MS)
    assert r_c.executable is True
    assert r_c.gross_profit_usd == D("30")       # 30 bps of 10_000
    assert r_c.total_cost_usd == D("16")         # (8+5+2)=15 bps of 10_000 = 15 + 1 gas
    assert r_c.raw_net_profit_usd == D("14")
    assert r_c.static_bot_misses_trade is False

    # Tiny trade size where live_fee < threshold bps, but gas exceeds dollar edge -> EDGE_BELOW_GAS_AND_FEES
    opp_gas = AlgebraFeeDecayOpportunity(
        opportunity_id="alg-gas",
        chain="arbitrum",
        algebra_venue="camelot_v3",
        neighbor_venue="univ3",
        pair="ARB/USDC",
        algebra_price_usd=D("100"),
        neighbor_price_usd=D("100.25"),
        live_fee_bp=D("8"),
        peak_volatility_fee_bp=D("60"),
        base_fee_bp=D("4"),
        neighbor_static_fee_bp=D("5"),
        static_bot_assumed_fee_bp=D("30"),
        max_arb_size_usd=D("500"),
        gas_cost_usd=D("5"),
        slippage_bps=D("2"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    r_g = evaluate_algebra_fee_decay(opp_gas, now_ms=SAMPLE_NOW_MS)
    assert r_g.executable is False and r_g.skip_reason == "EDGE_BELOW_GAS_AND_FEES"

    with pytest.raises(ValueError):
        KeeperAlgebraConfig(min_algebra_net_usd=D("0"))


def test_empty_suite_and_tampered_vertical_breakdown_and_suite_config_guards():
    empty_report = evaluate_hidden_gems_suite(HiddenGemsSnapshot(), now_ms=SAMPLE_NOW_MS)
    assert verify_hidden_gems_report(empty_report) is True
    assert empty_report["summary"]["total_evaluated_count"] == 0
    assert empty_report["summary"]["total_executable_net_usd"] == "0"
    assert empty_report["summary"]["pnl_conserved"] is True

    # Tamper vertical_breakdown so vertical sums disagree with portfolio summary even if hash recomputed
    full = evaluate_hidden_gems_suite(sample_hidden_gems_snapshot(SAMPLE_NOW_MS), now_ms=SAMPLE_NOW_MS)
    tampered = copy.deepcopy(full)
    tampered["vertical_breakdown"][VERTICAL_FIREPIT]["executable_net_usd"] = "1"
    body = {k: v for k, v in tampered.items() if k != "report_sha256"}
    tampered["report_sha256"] = mod._sha256_canonical(body)
    assert verify_hidden_gems_report(tampered) is False

    with pytest.raises(ValueError):
        HiddenGemsSuiteConfig(firepit="not-a-config")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        evaluate_hidden_gems_suite("not-a-snapshot", now_ms=SAMPLE_NOW_MS)  # type: ignore[arg-type]


def test_causality_malformed_suffix_isolation_and_global_mean_lookahead_detection():
    events = sample_causal_hidden_gems_events(SAMPLE_NOW_MS)
    # Corrupt suffix frames [4:] with invalid/non-mapping/bad-value entries -> prefix [0:4] must remain bit-identical!
    base = causal_hidden_gems_series(events)
    corrupted = copy.deepcopy(events[:4]) + [{"bad": "frame"}, {"now_ms": -5, "snapshot": {}}, "garbage", {}]
    obs = causal_hidden_gems_series(corrupted)
    assert obs[:4] == base[:4]
    assert len(obs) == 8

    # Subtle whole-series mean lookahead leak must fail prove_causality immediately!
    def mean_leaky_signal(rows):
        base_vals = causal_hidden_gems_series(rows)
        avg = sum(base_vals) // len(base_vals)
        return [v ^ avg for v in base_vals]

    proof = prove_causality(events, seed=3, fn=mean_leaky_signal)
    assert proof["passed"] is False
    assert proof["offending_index"] == 0

    with pytest.raises(ValueError, match="at least 2"):
        prove_causality(events[:1])


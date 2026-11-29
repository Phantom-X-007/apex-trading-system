"""Wave 29-A (Pure Lane A) Test Suite: Deep DeFi / MEV / Flash-Loan / Cluster 7-Engine Upgrades.

Covers all 7 upgraded offline/shadow engines:
  1. apex/strategies/flashloan_master_engine.py   — Kamino ROUND_CEIL 1-bp floor, u64::MAX guard,
                                                    0-bp Kamino refusal vs verified MarginFi V2 0-bp,
                                                    Drift hard-blocklist.
  2. apex/strategies/flashloan_safety_verifier.py — Unsigned-tx pre-execution invariants
                                                    (CU <= 1_400_000, size <= 1232, signers == 1,
                                                    Drift absent in ix & ALTs, MAINNET_GENESIS,
                                                    *_LIVE_ARMED=0 shadow-only assertion).
  3. apex/strategies/clmm_active_lp_engine.py     — Multi-tick exact CLMM quoting & zero-liquidity
                                                    gap crossing, Token-2022 epoch transfer-fee
                                                    guard, LVR vs fee-tier breakeven helper.
  4. apex/strategies/intent_rfq_solver.py         — Liquidity-aware dynamic beam-search route scorer
                                                    & Hard Line 1 clean-backrun-only / CoW surplus
                                                    verifier (zero sandwich / zero frontrun).
  5. apex/fund/onchain_mev_scanner.py             — Selective dependency invalidation, deterministic
                                                    failure-skip cache, Drift/Kamino-0bp hard-veto.
  6. apex/fund/bubblemap_cluster_alpha.py         — Bubblemap x MemeShield x G2 On-Chain Thermal
                                                    cross-fusion scorer (exit trigger & M5/M10).
  7. apex/alpha/lst_peg_yield_arb.py              — Sanctum Stale-NAV Guard (UNPRICED_STALE_NAV on
                                                    untimestamped or >150 bp diverged feeds) +
                                                    Kamino ceiling flash-fee deduction.
"""
from __future__ import annotations

import ast
from decimal import Decimal
import json
import math
from pathlib import Path
import random

import pytest

from apex.alpha import lst_peg_yield_arb as LST
from apex.fund import bubblemap_cluster_alpha as BUB
from apex.fund import onchain_mev_scanner as MEV
from apex.fund import solana_jito_bubloo_extractor as SJ
from apex.strategies import clmm_active_lp_engine as CLMM
from apex.strategies import flashloan_master_engine as FME
from apex.strategies import flashloan_safety_verifier as FSV
from apex.strategies import intent_rfq_solver as RFQ
from apex.strategies import solana_atomic_arb as SAA

ROOT = Path(__file__).resolve().parents[1]
DRIFT_PID = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
U64_MAX = (1 << 64) - 1
SF_ONE = 1 << 60
MAINNET_GENESIS = "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d"


def _ceil_div(a: int, b: int) -> int:
    return -((-a) // b)


def _sf_for_bp(bp: int) -> int:
    return _ceil_div(bp * SF_ONE, 10_000)


# ===========================================================================
# 1. flashloan_master_engine.py — Kamino Ceiling, MarginFi V2 0-bp & Drift
# ===========================================================================


def test_fme_kamino_round_ceil_1bp_floor_and_parity_with_wave27():
    # Assumed conservative 1-bp floor with ceiling rounding
    q = FME.compute_kamino_flash_fee_ceil(2_000_000_000)
    assert q.total_fee_raw == 200_000
    assert q.effective_fee_bp_ceil == 1
    assert q.rounding_mode == "ROUND_CEIL"
    assert q.verified_zero_bp is False
    assert q.repay_total_raw == 2_000_200_000
    json.dumps(q.to_dict(), allow_nan=False)

    # Dust amount=1 still pays klend minimum 1 raw unit; 10_001 @ 1 bp ceils to 2
    assert FME.compute_kamino_flash_fee_ceil(1).total_fee_raw == 1
    assert FME.compute_kamino_flash_fee_ceil(10_001).total_fee_raw == 2

    # Bit-for-bit parity against Wave 27 PR1 Decimal ROUND_CEILING reference
    rng = random.Random(2901)
    for _ in range(100):
        amt = rng.randint(1, 10**15)
        sf = rng.randint(1, _sf_for_bp(250))
        ref_bps = rng.choice([0, 100, 1_000, 2_500])
        a = FME.compute_kamino_flash_fee_ceil(amt, flash_loan_fee_sf=sf, referral_fee_bps=ref_bps)
        b = SJ.kamino_flash_fee_raw(amt, flash_loan_fee_sf=sf, referral_fee_bps=ref_bps)
        assert a.protocol_fee_raw == b["protocol_fee_raw"]
        assert a.referral_fee_raw == b["referral_fee_raw"]
        assert a.total_fee_raw == b["total_fee_raw"]
        assert a.effective_fee_bp_ceil == b["effective_fee_bp_ceil"]


def test_fme_kamino_zero_bp_refused_u64max_disabled_and_marginfi_v2_verified():
    # u64::MAX disabled-reserve sentinel fails closed
    with pytest.raises(ValueError, match="KAMINO_FLASH_LOANS_DISABLED"):
        FME.compute_kamino_flash_fee_ceil(1_000_000, flash_loan_fee_sf=U64_MAX)

    # Explicit 0-bp refusal for Kamino (both sf=0 and assumed_fee_bp < 1)
    with pytest.raises(ValueError, match="KAMINO_ZERO_BP_REFUSED"):
        FME.compute_kamino_flash_fee_ceil(1_000_000, flash_loan_fee_sf=0)
    for bad_bp in (0, Decimal("0"), Decimal("0.5"), "0", "0.99"):
        with pytest.raises(ValueError, match="KAMINO_ZERO_BP_REFUSED"):
            FME.compute_kamino_flash_fee_ceil(1_000_000, assumed_fee_bp=bad_bp)

    # Unverified Kamino market fails closed
    with pytest.raises(ValueError, match="UNVERIFIED_KAMINO_MARKET"):
        FME.compute_kamino_flash_fee_ceil(1_000_000, lending_market="So11111111111111111111111111111111111111112")

    # MarginFi V2 0-bp requires explicit verified_marginfi_v2=True and canonical program ID
    with pytest.raises(ValueError, match="MARGINFI_V2_UNVERIFIED_0BP"):
        FME.quote_solana_flash_provider_v29("marginfi_v2", 1_000_000, verified_marginfi_v2=False)
    with pytest.raises(ValueError, match="MARGINFI_V2_PROGRAM_MISMATCH"):
        FME.quote_solana_flash_provider_v29(
            "marginfi_v2",
            1_000_000,
            verified_marginfi_v2=True,
            program_id="BadProgram111111111111111111111111111111111",
        )

    mfi = FME.quote_solana_flash_provider_v29("marginfi_v2", 5_000_000, verified_marginfi_v2=True)
    assert mfi.total_fee_raw == 0
    assert mfi.verified_zero_bp is True
    assert mfi.effective_fee_bp_ceil == 0


def test_fme_drift_hard_blocklist_and_selector_v29_and_nan_fail_closed():
    for bad in ("drift", "drift_v2", "DRIFT_V2", DRIFT_PID, f"pool_{DRIFT_PID}"):
        assert FME.is_drift_blocked(bad) is True
        with pytest.raises(FME.DriftBlockedError):
            FME.quote_solana_flash_provider_v29(bad, 1_000_000)
        with pytest.raises(FME.DriftBlockedError):
            FME.select_optimal_flash_provider_v29(Decimal("50000"), chain="solana", providers=[bad, "solana_kamino"])

    # With verified_marginfi_v2=True, MarginFi V2 0-bp beats Kamino >=1-bp
    sel_mfi = FME.select_optimal_flash_provider_v29(
        Decimal("100000"), chain="solana", verified_marginfi_v2=True
    )
    assert sel_mfi["selected"]["provider"] == "solana_marginfi"
    assert sel_mfi["selected"]["effective_fee_bp_ceil"] == 0
    assert sel_mfi["selected"]["verified_zero_bp"] is True

    # Without verified_marginfi_v2, Kamino is selected at >= 1 bp ceiling (never 0 bp!)
    sel_kam = FME.select_optimal_flash_provider_v29(
        Decimal("100000"), chain="solana", verified_marginfi_v2=False
    )
    assert sel_kam["selected"]["provider"] == "solana_kamino"
    assert sel_kam["selected"]["effective_fee_bp_ceil"] >= 1
    assert sel_kam["selected"]["verified_zero_bp"] is False
    assert sel_kam["selected"]["fee_micro_usd"] >= 10_000_000  # >= $10 on $100k
    json.dumps(sel_kam, allow_nan=False)

    # Fail-closed on NaN / Inf / bool
    for bad_val in (float("nan"), float("inf"), float("-inf"), Decimal("NaN"), Decimal("Infinity"), True, -100):
        with pytest.raises(ValueError):
            FME.select_optimal_flash_provider_v29(bad_val, chain="solana")
    with pytest.raises(ValueError):
        FME.compute_kamino_flash_fee_ceil(1_000_000, assumed_fee_bp=Decimal("NaN"))


# ===========================================================================
# 2. flashloan_safety_verifier.py — Unsigned-Tx Invariants & Shadow-Only
# ===========================================================================


def _clean_unsigned_tx(**overrides) -> FSV.UnsignedTxInvariantSpec:
    base = dict(
        tx_id="sol_arb_001",
        compute_units=420_000,
        serialized_size_bytes=1_024,
        num_required_signatures=1,
        signatures_all_zero=True,
        genesis_hash=MAINNET_GENESIS,
        instructions=(
            FSV.UnsignedTxInstruction(
                program_id="KLend2g3cP87fffoy8q1mQqGKjrxjC8boSyAYavgmjD",
                accounts=("7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF",),
                label="klend_flash_borrow",
            ),
            FSV.UnsignedTxInstruction(
                program_id="whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc",
                accounts=("So11111111111111111111111111111111111111112",),
                label="orca_swap",
            ),
        ),
        static_account_keys=("Payer11111111111111111111111111111111111111",),
        address_lookup_tables={
            "ALT1111111111111111111111111111111111111111": (
                "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
                "So11111111111111111111111111111111111111112",
            )
        },
        env_flags={"SOL_JITO_LIVE_ARMED": "0", "MEME_JITO_LIVE_ARMED": "0"},
        require_explicit_disarmed_flag=True,
        flash_lender="solana_kamino",
        flash_loan_fee_sf=_sf_for_bp(2),
        expected_net_profit_lamports=500_000,
        min_profit_lamports=100_000,
    )
    base.update(overrides)
    return FSV.UnsignedTxInvariantSpec(**base)


def test_fsv_unsigned_tx_invariants_happy_path_and_boundaries():
    rep = FSV.verify_unsigned_tx_invariants(_clean_unsigned_tx())
    assert rep.passed is True
    assert rep.verdict == FSV.VERDICT_UNSIGNED_APPROVED
    assert rep.blocker_codes == ()
    assert rep.signatures_created == 0
    assert rep.broadcasts_attempted == 0
    assert all(rep.checked_invariants.values())
    parsed = json.loads(rep.to_json())
    assert parsed["passed"] is True

    # Exact upper boundaries PASS
    rep_max = FSV.verify_unsigned_tx_invariants(
        _clean_unsigned_tx(compute_units=1_400_000, serialized_size_bytes=1_232)
    )
    assert rep_max.passed is True

    # +1 above CU or MTU size BLOCKS
    rep_cu = FSV.verify_unsigned_tx_invariants(_clean_unsigned_tx(compute_units=1_400_001))
    assert rep_cu.passed is False
    assert "CU_LIMIT_EXCEEDED" in rep_cu.blocker_codes

    rep_sz = FSV.verify_unsigned_tx_invariants(_clean_unsigned_tx(serialized_size_bytes=1_233))
    assert rep_sz.passed is False
    assert "TX_SIZE_EXCEEDED" in rep_sz.blocker_codes

    # Signer count != 1 or signed tx BLOCKS
    rep_sig = FSV.verify_unsigned_tx_invariants(
        _clean_unsigned_tx(num_required_signatures=2, signatures_all_zero=False)
    )
    assert rep_sig.passed is False
    assert "INVALID_SIGNER_COUNT" in rep_sig.blocker_codes
    assert "SIGNED_TX_FORBIDDEN" in rep_sig.blocker_codes


def test_fsv_drift_in_ix_and_alt_genesis_pin_and_live_armed_guard():
    # Drift hidden inside an Address Lookup Table entry
    rep_alt = FSV.verify_unsigned_tx_invariants(
        _clean_unsigned_tx(
            address_lookup_tables={
                "ALT1111111111111111111111111111111111111111": (
                    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
                    DRIFT_PID,
                )
            }
        )
    )
    assert rep_alt.passed is False
    assert "DRIFT_PROTOCOL_FORBIDDEN" in rep_alt.blocker_codes
    assert any("alt[" in h for h in rep_alt.drift_hits)

    # Drift in instruction program_id or label
    rep_ix = FSV.verify_unsigned_tx_invariants(
        _clean_unsigned_tx(
            instructions=(
                FSV.UnsignedTxInstruction(program_id=DRIFT_PID, label="drift_v2_swap"),
            )
        )
    )
    assert rep_ix.passed is False
    assert "DRIFT_PROTOCOL_FORBIDDEN" in rep_ix.blocker_codes

    # Wrong genesis hash (devnet) fails closed
    rep_gen = FSV.verify_unsigned_tx_invariants(
        _clean_unsigned_tx(genesis_hash="EtWTRABZaYq6iMfeYKouRu166VU2xqa1wcaWoxPkrZBG")
    )
    assert rep_gen.passed is False
    assert "MAINNET_GENESIS_MISMATCH" in rep_gen.blocker_codes

    # *_LIVE_ARMED != "0" fails closed
    rep_arm = FSV.verify_unsigned_tx_invariants(
        _clean_unsigned_tx(env_flags={"SOL_JITO_LIVE_ARMED": "1"})
    )
    assert rep_arm.passed is False
    assert "LIVE_ARM_FORBIDDEN" in rep_arm.blocker_codes

    # Missing explicit disarmed flag when required
    rep_miss = FSV.verify_unsigned_tx_invariants(
        _clean_unsigned_tx(env_flags={}, require_explicit_disarmed_flag=True)
    )
    assert rep_miss.passed is False
    assert "LIVE_ARM_FORBIDDEN" in rep_miss.blocker_codes

    # Kamino 0-bp and u64::MAX disabled guard inside unsigned tx verifier
    rep_k0 = FSV.verify_unsigned_tx_invariants(_clean_unsigned_tx(flash_loan_fee_sf=0))
    assert "KAMINO_ZERO_BP_REFUSED" in rep_k0.blocker_codes
    rep_kdis = FSV.verify_unsigned_tx_invariants(_clean_unsigned_tx(flash_loan_fee_sf=U64_MAX))
    assert "KAMINO_FLASH_LOANS_DISABLED" in rep_kdis.blocker_codes

    # Oversized base64 payload (> 1644 chars) and profit below floor block cleanly
    rep_b64 = FSV.verify_unsigned_tx_invariants(
        _clean_unsigned_tx(raw_tx_base64="A" * 1_645, expected_net_profit_lamports=50, min_profit_lamports=100)
    )
    assert rep_b64.passed is False
    assert "BASE64_TX_TOO_LARGE" in rep_b64.blocker_codes
    assert "PROFIT_BELOW_MIN_LAMPORTS" in rep_b64.blocker_codes

    # NaN / float / bool rejected fail-closed at construction
    with pytest.raises(ValueError):
        _clean_unsigned_tx(compute_units=float("nan"))  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        _clean_unsigned_tx(serialized_size_bytes=True)  # type: ignore[arg-type]


# ===========================================================================
# 3. clmm_active_lp_engine.py — Multi-Tick CLMM, Gap Crossing, Token-2022, LVR
# ===========================================================================


def test_clmm_multi_tick_exact_zero_liq_gap_crossing_and_parity():
    # Pool with an active band, a ZERO-liquidity gap in the middle, and a second active band beyond it!
    # Going zero_for_one=False (price rising):
    #   start at price=100 (tick=100), L=1_000_000
    #   tick 200 (price=104): liquidity_net = -1_000_000 -> drops liquidity to 0 (enters gap!)
    #   tick 300 (price=110): liquidity_net = +2_000_000 -> resumes liquidity at 2_000_000!
    #   tick 400 (price=121): liquidity_net = -2_000_000 -> ends second band
    s_start = CLMM.price_to_sqrt_price_x64(Decimal("100"))
    t200 = CLMM.ClmmTickNode(tick_index=200, liquidity_net=-1_000_000, price=Decimal("104"))
    t300 = CLMM.ClmmTickNode(tick_index=300, liquidity_net=+2_000_000, price=Decimal("110"))
    t400 = CLMM.ClmmTickNode(tick_index=400, liquidity_net=-2_000_000, price=Decimal("121"))

    pool = CLMM.ClmmMultiTickPoolSpec(
        pool_id="orca_sol_usdc_gap",
        venue="orca_whirlpool",
        token0="SOL",
        token1="USDC",
        sqrt_price_x64=s_start,
        liquidity=1_000_000,
        tick_current=100,
        fee_ppm=500,  # 5 bp
        ticks=(t200, t300, t400),
    )

    # Large swap input pushes through band 1, crosses the 0-liq gap [104, 110], and fills inside [110, 121]
    q = CLMM.quote_clmm_multi_tick_exact(pool, amount_in=600_000, zero_for_one=False)
    assert q.zero_liquidity_gaps_crossed == 1
    assert q.crossed_tick_indices == (200, 300)
    assert q.end_liquidity == 2_000_000
    assert q.amount_in_unfilled == 0
    assert q.amount_out > 0
    assert q.end_sqrt_price_x64 > t300.resolved_sqrt_price_x64
    json.dumps(q.to_dict(), allow_nan=False)

    # Exact parity against Wave 27 PR7 solana_atomic_arb.quote_clmm_multi_tick
    saa_pool = SAA.ClmmPoolState(
        pool_id="orca_sol_usdc_gap",
        venue="orca_whirlpool",
        token0="SOL",
        token1="USDC",
        sqrt_price_x64=s_start,
        liquidity=1_000_000,
        tick_current=100,
        fee_ppm=500,
        ticks=(
            SAA.ClmmTick(tick_index=200, liquidity_net=-1_000_000, sqrt_price_x64=t200.resolved_sqrt_price_x64),
            SAA.ClmmTick(tick_index=300, liquidity_net=+2_000_000, sqrt_price_x64=t300.resolved_sqrt_price_x64),
            SAA.ClmmTick(tick_index=400, liquidity_net=-2_000_000, sqrt_price_x64=t400.resolved_sqrt_price_x64),
        ),
    )
    q_ref = SAA.quote_clmm_multi_tick(saa_pool, amount_in=600_000, zero_for_one=False)
    assert q.amount_out == q_ref.amount_out
    assert q.fee_paid_in == q_ref.fee_paid_in
    assert q.end_sqrt_price_x64 == q_ref.end_sqrt_price_x64
    assert q.crossed_tick_indices == q_ref.crossed_tick_indices

    # Starting directly inside a 0-liquidity gap + Token-2022 fees on BOTH input & output mints
    tf_in = CLMM.Token2022TransferFeeConfig(
        older_transfer_fee=CLMM.Token2022TransferFeeTier(epoch=10, transfer_fee_bps=100, maximum_fee=100_000),
        newer_transfer_fee=CLMM.Token2022TransferFeeTier(epoch=20, transfer_fee_bps=200, maximum_fee=100_000),
    )
    tf_out = CLMM.Token2022TransferFeeConfig(
        older_transfer_fee=CLMM.Token2022TransferFeeTier(epoch=10, transfer_fee_bps=50, maximum_fee=100_000),
        newer_transfer_fee=CLMM.Token2022TransferFeeTier(epoch=20, transfer_fee_bps=100, maximum_fee=100_000),
    )
    gap_start_pool = CLMM.ClmmMultiTickPoolSpec(
        pool_id="orca_start_in_gap",
        venue="orca_whirlpool",
        token0="SOL",
        token1="USDC",
        sqrt_price_x64=CLMM.price_to_sqrt_price_x64(Decimal("105")),
        liquidity=0,
        tick_current=210,
        fee_ppm=500,
        ticks=(t300, t400),
        transfer_fee_0=tf_out,
        transfer_fee_1=tf_in,
    )
    q_gap_tf = CLMM.quote_clmm_multi_tick_exact(
        gap_start_pool, amount_in=200_000, zero_for_one=False, current_epoch=25
    )
    assert q_gap_tf.zero_liquidity_gaps_crossed == 1
    assert q_gap_tf.input_transfer_fee == 4_000  # 200 bp of 200_000 at epoch 25 (>= 20)
    assert q_gap_tf.output_transfer_fee > 0
    assert q_gap_tf.amount_out == q_gap_tf.gross_amount_out - q_gap_tf.output_transfer_fee


def test_clmm_token2022_epoch_transfer_fee_guard_and_lvr_breakeven():
    tf_cfg = CLMM.Token2022TransferFeeConfig(
        older_transfer_fee=CLMM.Token2022TransferFeeTier(epoch=500, transfer_fee_bps=100, maximum_fee=50_000),
        newer_transfer_fee=CLMM.Token2022TransferFeeTier(epoch=600, transfer_fee_bps=250, maximum_fee=20_000),
        mint="MintToken2022Example",
    )

    # Epoch 599 uses older tier (100 bp, cap 50_000): 1_000_000 * 100 / 10_000 = 10_000
    r_old = CLMM.evaluate_token2022_transfer_fee(1_000_000, tf_cfg, current_epoch=599)
    assert r_old["fee_raw"] == 10_000
    assert r_old["net_amount_raw"] == 990_000
    assert r_old["capped_at_max"] is False

    # Epoch 600 uses newer tier (250 bp, cap 20_000): 1_000_000 * 250 / 10_000 = 25_000 -> capped at 20_000
    r_new = CLMM.evaluate_token2022_transfer_fee(1_000_000, tf_cfg, current_epoch=600)
    assert r_new["fee_raw"] == 20_000
    assert r_new["net_amount_raw"] == 980_000
    assert r_new["capped_at_max"] is True

    # Missing epoch fails closed
    with pytest.raises(ValueError, match="TOKEN2022_EPOCH_REQUIRED"):
        CLMM.evaluate_token2022_transfer_fee(1_000_000, tf_cfg, current_epoch=None)

    # Transfer hooks & unknown extensions fail closed
    hook_cfg = CLMM.Token2022TransferFeeConfig(
        older_transfer_fee=CLMM.Token2022TransferFeeTier(epoch=1, transfer_fee_bps=10, maximum_fee=1000),
        newer_transfer_fee=CLMM.Token2022TransferFeeTier(epoch=2, transfer_fee_bps=10, maximum_fee=1000),
        has_transfer_hook=True,
    )
    with pytest.raises(ValueError, match="TOKEN2022_TRANSFER_HOOK_FORBIDDEN"):
        CLMM.evaluate_token2022_transfer_fee(100_000, hook_cfg, current_epoch=5)

    # Drift blocked on CLMM pool
    with pytest.raises(CLMM.DriftBlockedError):
        CLMM.ClmmMultiTickPoolSpec(
            pool_id="p1",
            venue="drift_v2",
            token0="SOL",
            token1="USDC",
            sqrt_price_x64=CLMM.price_to_sqrt_price_x64("100"),
            liquidity=1_000_000,
            tick_current=0,
            fee_ppm=500,
        )

    # Exact LVR vs fee-tier breakeven matches closed-form compute_instantaneous_lvr_apr
    be = CLMM.compute_lvr_fee_tier_breakeven(
        spot_price=Decimal("3000"),
        pa=Decimal("2700"),
        pb=Decimal("3300"),
        fee_tier=Decimal("0.0005"),
        ann_vol=Decimal("0.60"),
        daily_volume_usd=Decimal("10000000"),
        active_tvl_usd=Decimal("20000000"),
        pool_avg_concentration=Decimal("1"),
        token2022_transfer_fee_bps=10,
    )
    ref_lvr = CLMM.compute_instantaneous_lvr_apr(3000.0, 2700.0, 3300.0, 0.60)
    assert be["in_range"] is True
    assert Decimal(be["lvr_apr_dec_str"]) == pytest.approx(Decimal(str(ref_lvr)), rel=Decimal("1e-6"))
    # Vol/TVL = 0.5, f = 5 bp -> Fee_V2 = 365 * 0.5 * 0.0005 = 0.09125 vs LVR_V2 = 0.36/8 = 0.045 -> fee beats LVR!
    assert be["fee_beats_lvr"] is True
    # Breakeven vol = sqrt(8 * 0.09125) = sqrt(0.73) ≈ 0.85440037
    assert Decimal(be["breakeven_ann_vol_dec_str"]) == pytest.approx(Decimal("0.85440037"), abs=Decimal("1e-5"))
    # Breakeven fee tier = 0.045 / (365 * 0.5) * 10_000 ≈ 2.465753 bp
    assert Decimal(be["breakeven_fee_tier_bp_dec_str"]) == pytest.approx(Decimal("2.465753"), abs=Decimal("1e-4"))
    json.dumps(be, allow_nan=False)

    # NaN / Inf fail closed
    with pytest.raises(ValueError):
        CLMM.compute_lvr_fee_tier_breakeven(
            spot_price=Decimal("NaN"),
            pa=Decimal("2700"),
            pb=Decimal("3300"),
            fee_tier=Decimal("0.0005"),
            ann_vol=Decimal("0.60"),
            daily_volume_usd=Decimal("10000000"),
            active_tvl_usd=Decimal("20000000"),
        )


# ===========================================================================
# 4. intent_rfq_solver.py — Beam Search & Hard Line 1 Clean Backrun / CoW
# ===========================================================================


def test_rfq_liquidity_aware_beam_search_distinct_pools_and_drift_exclusion():
    hop0 = [
        {"pool_id": "drift_fake", "venue": "drift_v2", "token_in": "USDC", "token_out": "SOL", "liquidity_units": 9_999_999},
        RFQ.BeamRouteHopOption("orca_1", "orca", "USDC", "SOL", liquidity_units=500_000),
        RFQ.BeamRouteHopOption("ray_1", "raydium", "USDC", "SOL", liquidity_units=2_000_000),
    ]
    hop1 = [
        # Reusing ray_1 must be rejected as duplicate pool_id; met_1 wins
        RFQ.BeamRouteHopOption("ray_1", "raydium", "SOL", "USDC", liquidity_units=2_000_000),
        RFQ.BeamRouteHopOption("met_1", "meteora", "SOL", "USDC", liquidity_units=1_500_000),
    ]

    quoted_ids = []

    def qfn(hop, amt):
        pid = hop["pool_id"] if isinstance(hop, dict) else hop.pool_id
        quoted_ids.append(pid)
        # Same exact raw output for orca_1 and ray_1 -> ray_1 must win tie-break on higher bottleneck liquidity!
        if pid in ("orca_1", "ray_1"):
            return amt + 10_000
        if pid == "met_1":
            return amt + 20_000
        return amt * 10  # drift_fake must NEVER be called!

    res = RFQ.score_liquidity_aware_beam_routes(
        [hop0, hop1],
        amount_in=1_000_000,
        quote_fn=qfn,
        beam_width=32,  # clamped to 16
        slippage_bps=2,
    )
    assert res is not None
    assert "drift_fake" not in quoted_ids
    assert res.drift_excluded == 1
    assert res.beam_width == 16
    assert res.pool_ids == ("ray_1", "met_1")
    assert res.bottleneck_liquidity == 1_500_000
    # Verify exact integer floor slippage haircut across both legs
    leg0 = ((1_000_000 + 10_000) * 9_998) // 10_000
    leg1 = ((leg0 + 20_000) * 9_998) // 10_000
    assert res.expected_out == leg1
    json.dumps(res.to_dict(), allow_nan=False)

    # strict_drift_error=True raises DriftBlockedError immediately
    with pytest.raises(RFQ.DriftBlockedError):
        RFQ.score_liquidity_aware_beam_routes([hop0, hop1], 1_000_000, qfn, strict_drift_error=True)


def test_rfq_hard_line_1_clean_backrun_blocks_sandwich_frontrun_and_verifies_cow():
    # 1. Clean backrun passes
    clean = RFQ.verify_clean_backrun_and_cow_surplus(
        mode="clean_backrun",
        participants=(
            RFQ.BundleTxParticipant(
                tx_index=0, actor_role="user_order", venue="uniswap_v3",
                token_in="USDC", token_out="ETH", amount_in=30_000, amount_out=10,
                limit_min_out=10, amm_reference_out=10,
            ),
            RFQ.BundleTxParticipant(
                tx_index=1, actor_role="solver_backrun", venue="uniswap_v3",
                token_in="ETH", token_out="USDC", amount_in=5, amount_out=15_100,
            ),
        ),
        user_price_impact_caused_bp=0,
    )
    assert clean["passed"] is True
    assert clean["hard_line_1_clean"] is True
    assert clean["sandwich_detected"] is False
    assert clean["frontrun_detected"] is False
    json.dumps(clean, allow_nan=False)

    # 2. Sandwich (solver before AND after user) HARD BLOCKED
    sand = RFQ.verify_clean_backrun_and_cow_surplus(
        mode="clean_backrun",
        participants=(
            RFQ.BundleTxParticipant(tx_index=0, actor_role="solver_backrun", venue="uniswap_v3"),
            RFQ.BundleTxParticipant(
                tx_index=1, actor_role="user_order", venue="uniswap_v3",
                amount_in=30_000, amount_out=10, limit_min_out=10, amm_reference_out=10,
            ),
            RFQ.BundleTxParticipant(tx_index=2, actor_role="solver_backrun", venue="uniswap_v3"),
        ),
    )
    assert sand["passed"] is False
    assert sand["sandwich_detected"] is True
    assert "HARD_LINE_1_SANDWICH_DETECTED" in sand["blocker_codes"]

    # 3. Frontrun (solver before user) HARD BLOCKED
    fr = RFQ.verify_clean_backrun_and_cow_surplus(
        mode="clean_backrun",
        participants=(
            RFQ.BundleTxParticipant(tx_index=0, actor_role="solver_backrun", venue="uniswap_v3"),
            RFQ.BundleTxParticipant(
                tx_index=1, actor_role="user_order", venue="uniswap_v3",
                amount_in=30_000, amount_out=10, limit_min_out=10,
            ),
        ),
    )
    assert fr["passed"] is False
    assert fr["frontrun_detected"] is True
    assert "HARD_LINE_1_FRONTRUN_DETECTED" in fr["blocker_codes"]

    # 4. CoW Coincidence-of-Wants opposing batch with strict positive surplus & conservation
    cow_ok = RFQ.verify_clean_backrun_and_cow_surplus(
        mode="cow_batch",
        participants=(
            RFQ.BundleTxParticipant(
                tx_index=0, actor_role="user_order", venue="cow_protocol",
                token_in="USDC", token_out="ETH", amount_in=3_000, amount_out=1_005,
                limit_min_out=1_000, amm_reference_out=1_000,
            ),
            RFQ.BundleTxParticipant(
                tx_index=1, actor_role="user_order", venue="cow_protocol",
                token_in="ETH", token_out="USDC", amount_in=1_005, amount_out=3_000,
                limit_min_out=2_990, amm_reference_out=2_995,
            ),
        ),
    )
    assert cow_ok["passed"] is True
    assert cow_ok["total_cow_surplus_units"] == 10  # +5 + +5

    # 5. CoW conservation violation (phantom ETH out > ETH in) BLOCKED
    cow_bad = RFQ.verify_clean_backrun_and_cow_surplus(
        mode="cow_batch",
        participants=(
            RFQ.BundleTxParticipant(
                tx_index=0, actor_role="user_order", venue="cow_protocol",
                token_in="USDC", token_out="ETH", amount_in=3_000, amount_out=1_010,
                limit_min_out=1_000, amm_reference_out=1_000,
            ),
            RFQ.BundleTxParticipant(
                tx_index=1, actor_role="user_order", venue="cow_protocol",
                token_in="ETH", token_out="USDC", amount_in=1_000, amount_out=3_000,
                limit_min_out=2_990, amm_reference_out=2_995,
            ),
        ),
    )
    assert cow_bad["passed"] is False
    assert "COW_TOKEN_CONSERVATION_VIOLATED" in cow_bad["blocker_codes"]

    # 6. Adverse user impact (> 0 bp) and Drift participant venue BLOCKED
    adv = RFQ.verify_clean_backrun_and_cow_surplus(
        mode="clean_backrun",
        participants=(
            RFQ.BundleTxParticipant(tx_index=0, actor_role="user_order", venue="uniswap_v3"),
            RFQ.BundleTxParticipant(tx_index=1, actor_role="solver_backrun", venue="drift_v2"),
        ),
        user_price_impact_caused_bp=Decimal("0.5"),
    )
    assert adv["passed"] is False
    assert adv["drift_detected"] is True
    assert "DRIFT_PROTOCOL_FORBIDDEN" in adv["blocker_codes"]
    assert "ADVERSE_USER_IMPACT_FORBIDDEN" in adv["blocker_codes"]

    # NaN impact fails closed
    with pytest.raises(ValueError):
        RFQ.verify_clean_backrun_and_cow_surplus(
            mode="clean_backrun",
            participants=(RFQ.BundleTxParticipant(tx_index=0, actor_role="user_order"),),
            user_price_impact_caused_bp=float("nan"),
        )


# ===========================================================================
# 5. onchain_mev_scanner.py — Selective Invalidation, Failure Cache & Veto
# ===========================================================================


def test_mev_selective_dependency_invalidation_and_deterministic_failure_cache():
    sha_a = "a" * 64
    sha_b = "b" * 64
    sha_c = "c" * 64

    # Slot-only refresh keeps identical dependency content version
    v1 = MEV.canonical_dependency_version([
        {"address": "PoolA", "data_sha256": sha_a, "slot": 100},
        {"address": "PoolB", "data_sha256": sha_b, "slot": 100},
    ])
    v2_slot_only = MEV.canonical_dependency_version([
        {"address": "PoolB", "data_sha256": sha_b, "slot": 105},
        {"address": "PoolA", "data_sha256": sha_a, "slot": 105},
    ])
    v3_content_changed = MEV.canonical_dependency_version([
        {"address": "PoolA", "data_sha256": sha_c, "slot": 106},
        {"address": "PoolB", "data_sha256": sha_b, "slot": 106},
    ])
    assert v1 == v2_slot_only
    assert v3_content_changed != v1

    # Bare string treated as ONE address (never character-iterated!)
    assert MEV.has_relevant_dependency_update(["PoolA", "PoolB"], "PoolA") is True
    assert MEV.has_relevant_dependency_update(["P", "o"], "PoolA") is False

    idx = MEV.RouteDependencyIndex()
    idx.register("route_1", ["PoolA", "PoolB"])
    idx.register("route_2", ["PoolB", "PoolC"])
    idx.register("route_3", ["PoolD"])
    assert idx.routes_affected_by("PoolA") == {"route_1"}
    assert idx.routes_affected_by("PoolB") == {"route_1", "route_2"}
    assert idx.routes_affected_by("PoolZ") == set()

    # Deterministic failure-skip cache
    cache = MEV.DeterministicFailureCache(max_entries=2)
    # Transient reasons refused
    assert cache.record("route_1", v1, reason="RPC_TIMEOUT") is False
    assert cache.record("route_1", v1, reason="stale_slot") is False
    assert cache.stats()["refused_non_deterministic"] == 2
    assert cache.should_skip("route_1", v1) is False

    # Deterministic reason cached -> skipped while version unchanged -> re-quoted on change!
    assert cache.record("route_1", v1, reason="UNSUPPORTED_TOKEN_EXTENSION") is True
    assert cache.should_skip("route_1", v2_slot_only) is True
    assert cache.should_skip("route_1", v3_content_changed) is False
    assert cache.stats()["version_changes"] == 1


def test_mev_drift_and_kamino_zero_bp_hard_veto_integration():
    cache = MEV.DeterministicFailureCache()
    ver = "d" * 64

    # Drift route vetoed and deterministically cached
    r_drift = MEV.evaluate_route_veto_and_flash_cost_v29(
        route_id="sol_r_drift",
        buy_dex="orca",
        sell_dex="meteora",
        flash_lender="solana_kamino",
        borrow_usd=Decimal("10000"),
        program_ids=(DRIFT_PID,),
        dependency_version=ver,
        failure_cache=cache,
    )
    assert r_drift["allowed"] is False
    assert r_drift["veto_code"] == "DRIFT_PROTOCOL_VETO"
    # Second call at same content version hits deterministic skip cache
    r_skip = MEV.evaluate_route_veto_and_flash_cost_v29(
        route_id="sol_r_drift",
        buy_dex="orca",
        sell_dex="meteora",
        flash_lender="solana_kamino",
        borrow_usd=Decimal("10000"),
        program_ids=(DRIFT_PID,),
        dependency_version=ver,
        failure_cache=cache,
    )
    assert r_skip["skipped_from_cache"] is True
    assert r_skip["veto_code"] == "DETERMINISTIC_FAILURE_CACHED"

    # Kamino 0-bp hard-vetoed; u64::MAX hard-vetoed
    r_k0 = MEV.evaluate_route_veto_and_flash_cost_v29(
        route_id="sol_r_k0",
        buy_dex="orca",
        sell_dex="meteora",
        flash_lender="solana_kamino",
        borrow_usd=Decimal("10000"),
        flash_fee_bp=Decimal("0"),
    )
    assert r_k0["allowed"] is False
    assert r_k0["veto_code"] == "KAMINO_ZERO_BP_REFUSED"

    r_kdis = MEV.evaluate_route_veto_and_flash_cost_v29(
        route_id="sol_r_kdis",
        buy_dex="orca",
        sell_dex="meteora",
        flash_lender="solana_kamino",
        borrow_usd=Decimal("10000"),
        flash_loan_fee_sf=U64_MAX,
    )
    assert r_kdis["allowed"] is False
    assert r_kdis["veto_code"] == "KAMINO_FLASH_LOANS_DISABLED"

    # Valid Kamino >= 1 bp ceiling vs verified MarginFi V2 0 bp
    r_kok = MEV.evaluate_route_veto_and_flash_cost_v29(
        route_id="sol_r_kok",
        buy_dex="orca",
        sell_dex="meteora",
        flash_lender="solana_kamino",
        borrow_usd=Decimal("10000"),
    )
    assert r_kok["allowed"] is True
    assert r_kok["effective_fee_bp_ceil"] == 1
    assert Decimal(r_kok["flash_fee_usd_dec"]) == Decimal("1")

    r_mfi = MEV.evaluate_route_veto_and_flash_cost_v29(
        route_id="sol_r_mfi",
        buy_dex="orca",
        sell_dex="meteora",
        flash_lender="marginfi_v2",
        borrow_usd=Decimal("10000"),
        verified_marginfi_v2=True,
    )
    assert r_mfi["allowed"] is True
    assert r_mfi["verified_zero_bp"] is True
    assert r_mfi["effective_fee_bp_ceil"] == 0
    json.dumps(r_mfi, allow_nan=False)

    # NaN borrow fails closed
    with pytest.raises(ValueError):
        MEV.evaluate_route_veto_and_flash_cost_v29(
            route_id="bad", buy_dex="orca", sell_dex="raydium",
            flash_lender="solana_kamino", borrow_usd=Decimal("NaN"),
        )


# ===========================================================================
# 6. bubblemap_cluster_alpha.py — Bubblemap x MemeShield x G2 Fusion
# ===========================================================================


def test_bubblemap_memeshield_g2_fusion_signals_thresholds_and_fail_closed():
    ts = 1_795_910_400_000

    # 1. Clean organic token (cluster == 30.00% does NOT trip strictly > 30%; handoff at 121s outside 120s window)
    clean = BUB.score_bubblemap_memeshield_g2_fusion(
        BUB.BubblemapMemeShieldG2Input(
            symbol="CLEANX",
            mint="MintClean1111111111111111111111111111111111",
            decision_ts_ms=ts,
            observation_ts_ms=ts - 1_000,
            cluster_share_pct=Decimal("30.00"),
            deployer_prior_launches_30d=3,
            supply_handoff_pct=Decimal("30"),
            supply_handoff_elapsed_s=Decimal("121"),
            team_vc_cex_inflow_usd=Decimal("10000"),
            daily_volume_usd=Decimal("5000000"),
            perp_listed=True,
        )
    )
    assert clean["action"] == "CLEAN_PASS"
    assert clean["high_conviction_exit_trigger"] is False
    assert clean["m5_rot_short_signal"] is False
    assert clean["m10_unlock_short_signal"] is False
    assert clean["core_pillars_triggered"] == 0
    json.dumps(clean, allow_nan=False)

    # 2. Full 4-pillar fusion -> high-conviction exit trigger + BOTH M5 rot-short & M10 unlock-short!
    fused = BUB.score_bubblemap_memeshield_g2_fusion(
        BUB.BubblemapMemeShieldG2Input(
            symbol="ROTMEME",
            mint="MintRotMeme11111111111111111111111111111111",
            decision_ts_ms=ts,
            observation_ts_ms=ts - 500,
            cluster_share_pct=Decimal("38.5"),
            deployer_prior_launches_30d=24,
            supply_handoff_pct=Decimal("32.0"),
            supply_handoff_elapsed_s=Decimal("45"),
            team_vc_cex_inflow_usd=Decimal("2000000"),
            daily_volume_usd=Decimal("20000000"),
            upcoming_unlock_pct_supply=Decimal("0.04"),
            hours_to_unlock=Decimal("24"),
            defi_fee_change_pct=Decimal("-0.50"),
            price_7d_return_pct=Decimal("0.35"),
            perp_listed=True,
        )
    )
    assert fused["core_pillars_triggered"] == 4
    assert fused["conviction_tier"] == "EXTREME_MULTI_PILLAR"
    assert fused["high_conviction_exit_trigger"] is True
    assert fused["long_veto"] is True
    assert fused["m5_rot_short_signal"] is True
    assert fused["m10_unlock_short_signal"] is True
    assert fused["action"] == "EXIT_AND_M5_M10_ROT_SHORT"
    assert len(fused["fusion_sha256_16"]) == 16
    json.dumps(fused, allow_nan=False)

    # 3. Same 4 pillars WITHOUT perp listing -> exit trigger fires, perp short signals stay False
    spot_only = BUB.score_bubblemap_memeshield_g2_fusion(
        {
            "symbol": "SPOTRUG",
            "mint": "MintSpotRug11111111111111111111111111111111",
            "decision_ts_ms": ts,
            "cluster_share_pct": "34.2",
            "deployer_prior_launches_30d": 22,
            "supply_handoff_pct": "28",
            "supply_handoff_elapsed_s": "119",
            "team_vc_cex_inflow_usd": "1000000",
            "daily_volume_usd": "5000000",
            "perp_listed": False,
        }
    )
    assert spot_only["high_conviction_exit_trigger"] is True
    assert spot_only["m5_rot_short_signal"] is False
    assert spot_only["m10_unlock_short_signal"] is False
    assert spot_only["action"] == "HIGH_CONVICTION_EXIT_TRIGGER"

    # 4. Causal lookahead, Drift, and NaN/Inf fail closed
    with pytest.raises(ValueError, match="CAUSAL_LOOKAHEAD_VIOLATION"):
        BUB.score_bubblemap_memeshield_g2_fusion(
            BUB.BubblemapMemeShieldG2Input(
                symbol="FUT", mint="MintFut1111", decision_ts_ms=ts,
                observation_ts_ms=ts + 1, cluster_share_pct=Decimal("10"),
            )
        )
    with pytest.raises(ValueError, match="DRIFT_PROTOCOL_BLOCKED"):
        BUB.score_bubblemap_memeshield_g2_fusion(
            BUB.BubblemapMemeShieldG2Input(
                symbol="DRIFT", mint=DRIFT_PID, decision_ts_ms=ts,
                cluster_share_pct=Decimal("10"),
            )
        )
    with pytest.raises(ValueError):
        BUB.score_bubblemap_memeshield_g2_fusion(
            BUB.BubblemapMemeShieldG2Input(
                symbol="NANX", mint="MintNan1111", decision_ts_ms=ts,
                cluster_share_pct=Decimal("NaN"),
            )
        )


# ===========================================================================
# 7. lst_peg_yield_arb.py — Sanctum Stale-NAV Guard + Kamino Ceiling Fee
# ===========================================================================


def test_lst_sanctum_stale_nav_guard_and_kamino_ceiling_deduction():
    dec_ts = 1_795_910_400_000

    # 1. Untimestamped Sanctum NAV -> UNPRICED_STALE_NAV
    g_notime = LST.evaluate_sanctum_nav_guard(
        pair="jitoSOL/SOL",
        offchain_nav=Decimal("1.1400"),
        offchain_nav_ts_ms=None,
        decision_ts_ms=dec_ts,
        onchain_pool_price=Decimal("1.1405"),
        onchain_pool_verified=True,
    )
    assert g_notime["status"] == LST.STATUS_UNPRICED_STALE_NAV
    assert g_notime["usable_for_pricing"] is False
    assert g_notime["requires_onchain_pool_verification"] is True
    assert "UNTIMESTAMPED_OFFCHAIN_NAV" in g_notime["reasons"]

    # 2. Diverged > 150 bp off-chain NAV (e.g. 300 bp below on-chain consensus) -> UNPRICED_STALE_NAV
    g_div = LST.evaluate_sanctum_nav_guard(
        pair="jitoSOL/SOL",
        offchain_nav=Decimal("1.1058"),
        offchain_nav_ts_ms=dec_ts - 2_000,
        decision_ts_ms=dec_ts,
        onchain_pool_price=Decimal("1.1400"),
        onchain_pool_verified=True,
    )
    assert g_div["status"] == LST.STATUS_UNPRICED_STALE_NAV
    assert Decimal(g_div["divergence_bp_dec"]) > Decimal("150")
    assert "NAV_DIVERGENCE_EXCEEDS_THRESHOLD" in g_div["reasons"]

    # 3. Exact 150 bp boundary with verified on-chain pool & fresh timestamp -> VERIFIED_ONCHAIN_NAV
    g_ok = LST.evaluate_sanctum_nav_guard(
        pair="jitoSOL/SOL",
        offchain_nav=Decimal("1.0150"),
        offchain_nav_ts_ms=dec_ts - 1_000,
        decision_ts_ms=dec_ts,
        onchain_pool_price=Decimal("1.0000"),
        onchain_pool_verified=True,
    )
    assert g_ok["status"] == LST.STATUS_VERIFIED_ONCHAIN_NAV
    assert g_ok["usable_for_pricing"] is True
    assert Decimal(g_ok["divergence_bp_dec"]) == Decimal("150")

    # 3b. Future timestamp, stale timestamp, and unverified on-chain pool -> UNPRICED_STALE_NAV
    g_fut = LST.evaluate_sanctum_nav_guard(
        pair="jitoSOL/SOL", offchain_nav=Decimal("1.14"), offchain_nav_ts_ms=dec_ts + 500,
        decision_ts_ms=dec_ts, onchain_pool_price=Decimal("1.14"), onchain_pool_verified=True,
    )
    assert g_fut["status"] == LST.STATUS_UNPRICED_STALE_NAV
    assert "FUTURE_NAV_TIMESTAMP" in g_fut["reasons"]

    g_old = LST.evaluate_sanctum_nav_guard(
        pair="jitoSOL/SOL", offchain_nav=Decimal("1.14"), offchain_nav_ts_ms=dec_ts - 60_000,
        decision_ts_ms=dec_ts, onchain_pool_price=Decimal("1.14"), onchain_pool_verified=True,
        max_nav_age_ms=30_000,
    )
    assert g_old["status"] == LST.STATUS_UNPRICED_STALE_NAV
    assert "STALE_NAV_TIMESTAMP" in g_old["reasons"]

    g_unver = LST.evaluate_sanctum_nav_guard(
        pair="jitoSOL/SOL", offchain_nav=Decimal("1.14"), offchain_nav_ts_ms=dec_ts - 1_000,
        decision_ts_ms=dec_ts, onchain_pool_price=Decimal("1.14"), onchain_pool_verified=False,
    )
    assert g_unver["status"] == LST.STATUS_UNPRICED_STALE_NAV
    assert "ONCHAIN_POOL_VERIFICATION_REQUIRED" in g_unver["reasons"]

    # 4. Combined evaluator: stale NAV never manufactures fake edge
    res_stale = LST.evaluate_lst_peg_with_sanctum_and_kamino(
        pair="jitoSOL/SOL",
        market_ask=Decimal("1.1000"),
        offchain_nav=Decimal("1.1400"),
        offchain_nav_ts_ms=None,
        decision_ts_ms=dec_ts,
        onchain_pool_price=Decimal("1.1050"),
        onchain_pool_verified=True,
        borrow_lamports=10_000_000_000,
    )
    assert res_stale["action"] == "UNPRICED_STALE_NAV"
    assert res_stale["executable"] is False

    # 5. Combined evaluator: Kamino ceiling flash-fee flips marginal arb vs verified MarginFi V2 0-bp
    # Gross discount: (1.1400 - 1.1380) / 1.1380 ≈ 17.5747 bp; other cost = 6 bp; min_net_edge = 5 bp
    # Under Kamino sf=_sf_for_bp(9) -> ceil fee = 9_000_001 lamports -> ceil bp = 10 -> net ≈ 1.57 bp < 5 bp -> NO_EDGE
    # Under verified MarginFi V2 0 bp -> net ≈ 11.57 bp >= 5 bp -> ARB_VERIFIED_FLASH_LST
    sf_9bp = _sf_for_bp(9)
    res_kam = LST.evaluate_lst_peg_with_sanctum_and_kamino(
        pair="jitoSOL/SOL",
        market_ask=Decimal("1.1380"),
        offchain_nav=Decimal("1.1400"),
        offchain_nav_ts_ms=dec_ts - 1_000,
        decision_ts_ms=dec_ts,
        onchain_pool_price=Decimal("1.1390"),
        onchain_pool_verified=True,
        borrow_lamports=10_000_000_000,
        dex_and_protocol_cost_bp=Decimal("6"),
        min_net_edge_bp=Decimal("5"),
        flash_provider="kamino",
        flash_loan_fee_sf=sf_9bp,
    )
    expected_lamports = _ceil_div(10_000_000_000 * sf_9bp, SF_ONE)
    expected_bp_ceil = _ceil_div(expected_lamports * 10_000, 10_000_000_000)
    assert res_kam["executable"] is False
    assert res_kam["action"] == "NO_EDGE"
    assert res_kam["flash_fee"]["total_fee_lamports"] == expected_lamports
    assert int(res_kam["flash_fee"]["effective_fee_bp_ceil"]) == expected_bp_ceil
    assert int(res_kam["flash_fee"]["effective_fee_bp_ceil"]) >= 9

    res_mfi = LST.evaluate_lst_peg_with_sanctum_and_kamino(
        pair="jitoSOL/SOL",
        market_ask=Decimal("1.1380"),
        offchain_nav=Decimal("1.1400"),
        offchain_nav_ts_ms=dec_ts - 1_000,
        decision_ts_ms=dec_ts,
        onchain_pool_price=Decimal("1.1390"),
        onchain_pool_verified=True,
        borrow_lamports=10_000_000_000,
        dex_and_protocol_cost_bp=Decimal("6"),
        min_net_edge_bp=Decimal("5"),
        flash_provider="marginfi_v2",
        verified_marginfi_v2=True,
    )
    assert res_mfi["executable"] is True
    assert res_mfi["action"] == "ARB_VERIFIED_FLASH_LST"
    assert Decimal(res_mfi["net_edge_bp_dec"]) > Decimal(res_kam["net_edge_bp_dec"])
    json.dumps(res_mfi, allow_nan=False)

    # 6. Kamino 0-bp, u64::MAX, Drift, and NaN fail closed
    with pytest.raises(ValueError, match="KAMINO_ZERO_BP_REFUSED"):
        LST.compute_kamino_lst_flash_fee_ceil(1_000_000, flash_loan_fee_sf=0)
    with pytest.raises(ValueError, match="KAMINO_FLASH_LOANS_DISABLED"):
        LST.compute_kamino_lst_flash_fee_ceil(1_000_000, flash_loan_fee_sf=U64_MAX)
    with pytest.raises(LST.DriftBlockedError):
        LST.compute_kamino_lst_flash_fee_ceil(1_000_000, flash_provider="drift_v2")
    with pytest.raises(ValueError):
        LST.evaluate_sanctum_nav_guard(
            pair="jitoSOL/SOL",
            offchain_nav=Decimal("Infinity"),
            offchain_nav_ts_ms=dec_ts - 1_000,
            decision_ts_ms=dec_ts,
            onchain_pool_price=Decimal("1.14"),
            onchain_pool_verified=True,
        )


# ===========================================================================
# 8. Cross-Cutting Lane A Purity, Shadow-Only Flags & Zero Live Imports
# ===========================================================================


@pytest.mark.parametrize(
    ("mod", "rel_path"),
    [
        (FME, "apex/strategies/flashloan_master_engine.py"),
        (FSV, "apex/strategies/flashloan_safety_verifier.py"),
        (CLMM, "apex/strategies/clmm_active_lp_engine.py"),
        (RFQ, "apex/strategies/intent_rfq_solver.py"),
        (MEV, "apex/fund/onchain_mev_scanner.py"),
        (BUB, "apex/fund/bubblemap_cluster_alpha.py"),
        (LST, "apex/alpha/lst_peg_yield_arb.py"),
    ],
)
def test_all_seven_engines_stay_paper_shadow_only_with_zero_live_imports(mod, rel_path: str):
    assert mod.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert mod.PAPER_SHADOW_ONLY is True
    assert mod.LIVE_ORDER_CAPABLE is False

    src = (ROOT / rel_path).read_text(encoding="utf-8")
    tree = ast.parse(src, filename=rel_path)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            imported.update(f"{node.module}.{a.name}" for a in node.names)
    live_hits = sorted(
        m for m in imported if m == "apex.live" or m.startswith("apex.live.") or m == "apex.desk.execution"
    )
    assert live_hits == [], f"{rel_path} imports forbidden live order path: {live_hits}"

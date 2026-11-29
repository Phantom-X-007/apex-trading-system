"""Wave 27 PR 1 — Kamino reserve flash-fee realism for the Solana Jito extractor.

The extractor used to price Kamino flash liquidity as a free (0 bp) lender. Kamino charges the reserve's own
`flashLoanFeeSf` (u64, 2**60 fixed point) plus an optional referral share, so every round-trip was
over-stated. These tests pin the exact `Decimal` ceiling accounting, keep 0 bp strictly for verified
MarginFi V2 native flash loans, and check parity with the JS twin in
`sol_jito_bot/lending_liq_scanner.mjs::computeKaminoFlashFee`.
"""
from __future__ import annotations

from decimal import Decimal
import json
import os
from pathlib import Path
import random
import shutil
import subprocess

import pytest

from apex.fund import solana_jito_bubloo_extractor as SJ

ROOT = Path(__file__).resolve().parents[1]
ONE = 1 << 60
U64_MAX = (1 << 64) - 1


def _ceil_div(a: int, b: int) -> int:
    return -((-a) // b)


def _sf_for_bp(bp: int) -> int:
    return _ceil_div(bp * ONE, 10_000)


# ---------------------------------------------------------------------------------------------
# kamino_flash_fee_raw
# ---------------------------------------------------------------------------------------------
def test_assumed_fee_is_never_zero_bp_and_is_a_ceiling():
    out = SJ.kamino_flash_fee_raw(2_000_000_000)  # $2,000 USDC raw
    assert out["source"] == "ASSUMED_CONSERVATIVE_BP"
    assert out["flash_loan_fee_sf"] is None
    assert out["total_fee_raw"] == 200_000  # 1 bp
    assert out["effective_fee_bp_ceil"] == 1
    # klend minimum: a non-zero fee costs at least 1 raw unit even on dust.
    assert SJ.kamino_flash_fee_raw(1)["total_fee_raw"] == 1
    # ceil, not round/floor: 10_001 raw @ 1 bp = 1.0001 -> 2
    assert SJ.kamino_flash_fee_raw(10_001)["total_fee_raw"] == 2
    for bad_bp in (0, Decimal(0), Decimal("0.5"), 501, Decimal("NaN"), Decimal("Infinity")):
        with pytest.raises(ValueError):
            SJ.kamino_flash_fee_raw(1_000_000, assumed_fee_bp=bad_bp)


def test_decoded_reserve_fee_is_exact_decimal_ceiling():
    rng = random.Random(0x5EED)
    for _ in range(400):
        amount = rng.randint(1, 10**15)
        sf = rng.randint(1, _sf_for_bp(500))
        out = SJ.kamino_flash_fee_raw(amount, flash_loan_fee_sf=sf)
        expected = max(1, _ceil_div(amount * sf, ONE))
        assert out["protocol_fee_raw"] == expected, (amount, sf)
        assert out["total_fee_raw"] == expected
        assert out["source"] == "DECODED_RESERVE"
        # ceiling property: never under-charges, and is the smallest such integer (above the 1-unit floor)
        assert out["protocol_fee_raw"] * ONE >= amount * sf
        if expected > 1:
            assert (expected - 1) * ONE < amount * sf


def test_referral_is_additive_ceiling_and_min_one():
    sf = _sf_for_bp(5)
    amount = 1_234_567_891
    base = SJ.kamino_flash_fee_raw(amount, flash_loan_fee_sf=sf)
    ref = SJ.kamino_flash_fee_raw(amount, flash_loan_fee_sf=sf, referral_fee_bps=2_500)
    assert ref["referral_fee_raw"] == _ceil_div(base["protocol_fee_raw"] * 2_500, 10_000)
    assert ref["total_fee_raw"] == base["protocol_fee_raw"] + ref["referral_fee_raw"]
    assert ref["effective_fee_bp_ceil"] == _ceil_div(ref["total_fee_raw"] * 10_000, amount)
    assert SJ.kamino_flash_fee_raw(1, flash_loan_fee_sf=sf, referral_fee_bps=1)["total_fee_raw"] == 2


def test_decoded_zero_is_fact_but_disabled_sentinel_and_junk_fail_closed():
    zero = SJ.kamino_flash_fee_raw(5_000_000, flash_loan_fee_sf=0, referral_fee_bps=5_000)
    assert zero["total_fee_raw"] == 0
    assert zero["source"] == "DECODED_RESERVE_ZERO"
    with pytest.raises(ValueError, match="KAMINO_FLASH_LOANS_DISABLED"):
        SJ.kamino_flash_fee_raw(5_000_000, flash_loan_fee_sf=U64_MAX)
    for kwargs in (
        {"amount_raw": 0},
        {"amount_raw": -1},
        {"amount_raw": True},
        {"amount_raw": 1.5},
        {"amount_raw": 5, "flash_loan_fee_sf": -1},
        {"amount_raw": 5, "flash_loan_fee_sf": U64_MAX + 1},
        {"amount_raw": 5, "flash_loan_fee_sf": 1.5},
        {"amount_raw": 5, "flash_loan_fee_sf": float("nan")},
        {"amount_raw": 5, "referral_fee_bps": 10_001},
        {"amount_raw": 5, "referral_fee_bps": True},
    ):
        amount = kwargs.pop("amount_raw")
        with pytest.raises(ValueError):
            SJ.kamino_flash_fee_raw(amount, **kwargs)


# ---------------------------------------------------------------------------------------------
# evaluate_jupiter_roundtrip_arb
# ---------------------------------------------------------------------------------------------
def _cycle(**kw):
    base = dict(
        symbol="SOL",
        token_mint=SJ.WSOL_MINT,
        leg1_dexes="Raydium",
        leg2_dexes="Meteora",
        borrow_usdc=2000.0,
        leg1_quote={"outAmount": "28571428571"},
        leg2_quote={"outAmount": "2008500000"},
        jito_tip_usd=0.0035,
        jito_tip_lamports=50_000,
    )
    base.update(kw)
    return SJ.evaluate_jupiter_roundtrip_arb(**base)


def test_kamino_cycle_pays_the_flash_fee_and_is_no_longer_labelled_zero_bp():
    kamino = _cycle()
    marginfi = _cycle(flash_lender="marginfi_v2")
    assert "0bp" not in kamino["flash_lender"]
    assert kamino["flash_lender"] == SJ.FLASH_LENDER_KAMINO
    assert kamino["flash_fee_source"] == "ASSUMED_CONSERVATIVE_BP"
    assert kamino["flash_fee_raw"] == 200_000  # 1 bp of $2,000
    assert kamino["flash_fee_usd"] == pytest.approx(0.2)
    assert kamino["flash_fee_bp_ceil"] == 1
    # The same cycle is strictly better through the 0 bp MarginFi V2 lender.
    assert marginfi["flash_lender"] == SJ.FLASH_LENDER_MARGINFI_V2
    assert marginfi["flash_fee_raw"] == 0 and marginfi["flash_fee_source"] == "MARGINFI_V2_NATIVE_0BP"
    assert kamino["net_profit_usd"] < marginfi["net_profit_usd"]
    assert kamino["gross_profit_usd"] == marginfi["gross_profit_usd"]  # fee is not baked into gross
    # Net P&L accounts for the fee: surplus - base fee - tip.
    surplus = 8.5 - 0.2
    expected_tip = max(0.0035, (surplus - 0.0007) * 0.40)
    assert kamino["jito_tip_usd"] == pytest.approx(expected_tip, abs=1e-4)
    assert kamino["net_profit_usd"] == pytest.approx(surplus - 0.0007 - expected_tip, abs=1e-4)
    assert kamino["executable_now"] is True and kamino["net_profit_usd"] > 4.0
    spec = kamino["jito_bundle_spec"]
    assert spec["flash_fee_usdc_raw"] == 200_000
    assert spec["min_repay_plus_profit_usdc_raw"] >= spec["kamino_flash_borrow_usdc_raw"] + 200_000


def test_decoded_reserve_with_referral_flows_into_the_cycle():
    reserve = {"flash_loan_fee_sf": _sf_for_bp(9), "referral_fee_bps": 1_000, "lending_market": SJ.KAMINO_MAIN_MARKET}
    cyc = _cycle(kamino_reserve=reserve)
    in_raw = 2_000_000_000
    protocol = max(1, _ceil_div(in_raw * reserve["flash_loan_fee_sf"], ONE))
    referral = max(1, _ceil_div(protocol * 1_000, 10_000))
    assert cyc["flash_fee_source"] == "DECODED_RESERVE"
    assert cyc["flash_fee_raw"] == protocol + referral
    assert cyc["flash_fee_usd"] == pytest.approx((protocol + referral) / 1e6, abs=1e-6)
    # A large enough decoded fee turns a marginal cycle non-executable (the old 0 bp model hid this).
    thin = _cycle(
        leg2_quote={"outAmount": "2003000000"},
        kamino_reserve={"flash_loan_fee_sf": _sf_for_bp(20)},
    )
    assert thin["gross_profit_usd"] == pytest.approx(3.0)
    assert thin["net_profit_usd"] < 0 and thin["executable_now"] is False
    assert _cycle(leg2_quote={"outAmount": "2003000000"}, flash_lender="marginfi_v2")["executable_now"] is True


def test_wrong_market_unknown_lender_and_disabled_reserve_fail_closed():
    with pytest.raises(ValueError, match="UNVERIFIED_KAMINO_MARKET"):
        _cycle(kamino_reserve={"flash_loan_fee_sf": 1, "lending_market": "So11111111111111111111111111111111111111112"})
    with pytest.raises(ValueError, match="unknown flash_lender"):
        _cycle(flash_lender="solend_free_lunch")
    with pytest.raises(ValueError, match="KAMINO_FLASH_LOANS_DISABLED"):
        _cycle(kamino_reserve={"flash_loan_fee_sf": U64_MAX})


def test_scan_end_to_end_is_offline_dry_run_and_reports_the_fee_model(tmp_path):
    with pytest.raises(PermissionError, match="CONSTITUTIONAL_GUARD"):
        SJ.run_solana_jito_extractor_scan(tmp_path, live=True)

    urls = []

    def fake_get(url, timeout_s):
        urls.append(url)
        if "tip_floor" in url:
            return [{"time": "t", "landed_tips_50th_percentile": 0.00001, "landed_tips_75th_percentile": 0.00002,
                     "landed_tips_95th_percentile": 0.00005, "landed_tips_99th_percentile": 0.0001}]
        if "amount=1000000000" in url:  # SOL/USD probe
            return {"outAmount": "150000000"}
        if f"inputMint={SJ.USDC_MINT}" in url:
            return {"outAmount": "13000000000"}
        return {"outAmount": "2010000000"}

    out = SJ.run_solana_jito_extractor_scan(
        tmp_path,
        write=False,
        http_get=fake_get,
        kamino_reserve={"flash_loan_fee_sf": _sf_for_bp(4), "referral_fee_bps": 0},
    )
    assert out["live_broadcast"] is False and out["live_order_capable"] is False and out["api_keys_used"] is False
    assert out["flash_fee_model"]["reserve_decoded"] is True
    assert out["flash_fee_model"]["rounding"] == "CEILING"
    assert out["flash_fee_model"]["zero_bp_reserved_for"] == "marginfi_v2_native_flash_loan"
    assert out["jupiter_atomic_cycles"], "fake quotes must yield cycles"
    for cyc in out["jupiter_atomic_cycles"]:
        assert cyc["flash_lender"] == SJ.FLASH_LENDER_KAMINO
        assert cyc["flash_fee_source"] == "DECODED_RESERVE"
        assert cyc["flash_fee_raw"] > 0
    assert not (tmp_path / "state").exists(), "write=False must not touch disk"
    assert all(u.startswith("https://") for u in urls)
    json.dumps(out)  # strict-serialisable


def test_module_no_longer_hardcodes_a_free_kamino():
    src = (ROOT / "apex" / "fund" / "solana_jito_bubloo_extractor.py").read_text(encoding="utf-8")
    assert "solana_kamino_0bp" not in src
    assert "Kamino Lend 0-bp" not in src
    assert SJ.EXECUTION_MODE == "PAPER_SHADOW_ONLY" and SJ.LIVE_ORDER_CAPABLE is False


# ---------------------------------------------------------------------------------------------
# Cross-language parity with sol_jito_bot/lending_liq_scanner.mjs
# ---------------------------------------------------------------------------------------------
@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_python_and_js_kamino_fee_math_agree_bit_for_bit():
    rng = random.Random(27)
    vectors = []
    for _ in range(120):
        amount = rng.randint(1, 10**14)
        sf = None if rng.random() < 0.15 else rng.randint(0, _sf_for_bp(500))
        referral = rng.choice([0, 0, 100, 1_000, 2_500, 10_000])
        vectors.append({"amount": amount, "sf": sf, "referral": referral})
    py = []
    for v in vectors:
        out = SJ.kamino_flash_fee_raw(v["amount"], flash_loan_fee_sf=v["sf"], referral_fee_bps=v["referral"])
        py.append([out["protocol_fee_raw"], out["referral_fee_raw"], out["total_fee_raw"], out["effective_fee_bp_ceil"]])

    scanner = (ROOT / "sol_jito_bot" / "lending_liq_scanner.mjs").as_uri()
    script = (
        f'import {{ computeKaminoFlashFee }} from "{scanner}";\n'
        "const vectors = JSON.parse(process.env.W27_VECTORS);\n"
        "const out = vectors.map((v) => {\n"
        "  const r = computeKaminoFlashFee({ amount: BigInt(v.amount),\n"
        "    flashLoanFeeSf: v.sf === null ? null : BigInt(v.sf), referralFeeBps: BigInt(v.referral) });\n"
        "  if (!r.ok) throw new Error(r.reason);\n"
        "  return [r.protocolFee, r.referralFee, r.totalFee, r.effectiveFeeBpCeil].map(String);\n"
        "});\n"
        "process.stdout.write(JSON.stringify(out));\n"
    )
    proc = subprocess.run(
        [shutil.which("node"), "--input-type=module", "-e", script],
        env={**os.environ, "W27_VECTORS": json.dumps(vectors)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr[-500:]
    js = json.loads(proc.stdout)
    assert js == [[str(x) for x in row] for row in py]

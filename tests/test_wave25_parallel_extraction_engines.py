"""Wave 25 Tests: Parallel Extraction Engines — HyperLend Liquidation Indexer,
Delta-Neutral Cross-Venue Funding Arb Engine, and Solana Jito/Jupiter + Bubloo Extractor."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
import json

import pytest

from apex.fund import cross_venue_funding_arb_engine as XARB
from apex.fund import hyperlend_liquidation_indexer as HLEND
from apex.fund import solana_jito_bubloo_extractor as SJITO


def test_hyperlend_abi_decode_liquidation_pricing_and_guards(tmp_path):
    with pytest.raises(PermissionError, match="CONSTITUTIONAL_GUARD"):
        HLEND.run_hyperlend_liquidation_scan(tmp_path, live=True)

    user = "0x1234567890abcdef1234567890abcdef12345678"
    cd = HLEND.encode_get_user_account_data(user)
    assert cd.startswith(HLEND.SEL_GET_USER_ACCOUNT_DATA) and len(cd) == 10 + 64

    # Construct 6x32-byte ABI return: col=$114,000, debt=$100,000, avail=$0, LT=8200bp, LTV=7500bp, HF=0.935e18
    words = [
        int(114_000 * 1e8),
        int(100_000 * 1e8),
        0,
        8200,
        7500,
        int(0.935 * 1e18),
    ]
    raw_hex = "0x" + "".join(hex(w)[2:].rjust(64, "0") for w in words)
    acct = HLEND.decode_user_account_data(raw_hex)
    assert acct is not None
    assert acct["collateral_usd"] == pytest.approx(114_000.0, abs=0.01)
    assert acct["debt_usd"] == pytest.approx(100_000.0, abs=0.01)
    assert acct["health_factor"] == pytest.approx(0.935, abs=1e-4)

    ev = HLEND.evaluate_borrower_liquidation(user, acct, gas_usd=0.05)
    assert ev["tier"] == "LIQUIDATABLE_NOW"
    assert ev["close_factor"] == pytest.approx(1.0, abs=0.01)
    assert ev["est_net_profit_usd"] > 1000.0

    # ABI calldata encoding for liquidationCall
    liq_cd = HLEND.encode_aave_liquidation_calldata(
        "0x5555555555555555555555555555555555555555",
        "0x9fdbda0a5e284c32744d2f17ee5c74b284993463",
        user,
        100_000_000_000,
    )
    assert liq_cd.startswith(HLEND.SEL_LIQUIDATION_CALL) and len(liq_cd) == 10 + 64 * 5

    # Mocked full scan persists cache + latest.json strictly outside state/mainnet
    def mock_rpc(url, payload, timeout_s):
        if isinstance(payload, list):
            if payload[0]["method"] == "eth_blockNumber":
                return [{"id": 1, "result": "0x31c0000"}, {"id": 2, "result": "0x5f5e100"}]
            return [{"id": p["id"], "result": raw_hex} for p in payload]
        if payload.get("method") == "eth_getLogs":
            return {"result": [{"topics": [HLEND.TOPIC_BORROW, "0x" + "0" * 64, "0x" + "0" * 24 + user[2:]]}]}
        return {}

    res = HLEND.run_hyperlend_liquidation_scan(tmp_path, write=True, live=False, lookback_chunks=1, rpc_post=mock_rpc)
    assert res["live_order_capable"] is False
    assert res["counts"]["liquidatable_now"] == 1
    assert res["counts"]["instant_liq_net_profit_usd"] > 1000.0
    assert (tmp_path / "state" / "paper" / "hyperlend_keeper" / "latest.json").is_file()
    assert not (tmp_path / "state" / "mainnet").exists()


def test_cross_venue_delta_neutral_xarb_signing_matching_and_unwind(tmp_path):
    with pytest.raises(PermissionError, match="CONSTITUTIONAL_GUARD"):
        XARB.run_xarb_engine_tick(tmp_path, live=True)

    # Deterministic HMAC-SHA256 request signers (zero real keys!)
    hdrs = XARB.build_bybit_v5_signed_headers(
        api_key="TESTKEY", api_secret="TESTSECRET", timestamp_ms=1700000000000, recv_window_ms=5000, payload_str='{"symbol":"ACEUSDT"}'
    )
    assert hdrs["X-BAPI-SIGN-TYPE"] == "2" and len(hdrs["X-BAPI-SIGN"]) == 64

    qs = XARB.build_binance_usdm_signed_query({"symbol": "ACEUSDT", "side": "BUY", "timestamp": 1700000000000}, api_secret="TESTSECRET")
    assert "signature=" in qs and len(qs.split("signature=")[1]) == 64

    # Exact delta-neutral dual-leg sizing & 1h vs 8h interval normalization
    meta = [
        {"universe": [{"name": "ACE", "szDecimals": 1}, {"name": "INIT", "szDecimals": 0}]},
        [{"markPx": "2.50", "dayNtlVlm": "12000000", "openInterest": "800000"}, {"markPx": "0.80", "dayNtlVlm": "8000000", "openInterest": "900000"}],
    ]
    pred = [
        ["ACE", [["HlPerp", {"fundingRate": "0.0020", "fundingIntervalHours": 1}], ["BybitPerp", {"fundingRate": "0.0001", "fundingIntervalHours": 8}]]],
        ["INIT", [["HlPerp", {"fundingRate": "-0.0005", "fundingIntervalHours": 1}], ["BinPerp", {"fundingRate": "0.0001", "fundingIntervalHours": 8}]]],
    ]
    plan = XARB.build_delta_neutral_xarb_plan(
        hl_meta_ctxs=meta,
        hl_predicted_fundings=pred,
        total_capital_usd=Decimal("100000"),
        now_utc=dt.datetime(2026, 11, 25, 3, 0, tzinfo=dt.timezone.utc),
    )
    assert plan["live_order_capable"] is False
    assert plan["summary"]["active_delta_neutral_pairs"] == 2
    assert plan["summary"]["net_portfolio_delta_usd"] == "0.00"
    ace_p = next(p for p in plan["pairs"] if p["symbol"] == "ACE")
    assert ace_p["hl_side"] == "short" and ace_p["cex_side"] == "long"
    assert ace_p["hl_order"]["sz"] == ace_p["cex_order"]["qty"]
    assert ace_p["hl_order"]["cloid"].startswith("0x") and len(ace_p["hl_order"]["cloid"]) == 34

    # Partial-fill mismatch recovery MUST emit unblockable reduce_only unwind!
    rec = XARB.compute_hedge_imbalance_recovery(
        symbol="ACE",
        hl_side="short",
        hl_filled_qty=Decimal("1000"),
        cex_venue="bybit",
        cex_side="long",
        cex_filled_qty=Decimal("400"),
        mark_px=Decimal("2.50"),
    )
    assert rec["balanced"] is False
    assert rec["action"] == "IMMEDIATE_REDUCE_ONLY_UNWIND_HL"
    assert rec["unwind_order"]["reduce_only"] is True
    assert rec["unwind_order"]["priority_exempt"] is True
    assert rec["unwind_order"]["side"] == "buy"


def test_solana_jito_jupiter_roundtrip_and_bubloo_extraction_ladders(tmp_path):
    with pytest.raises(PermissionError, match="CONSTITUTIONAL_GUARD"):
        SJITO.run_solana_jito_extractor_scan(tmp_path, live=True)

    tip = SJITO.parse_jito_tip_floor([{"landed_tips_50th_percentile": 0.00001, "landed_tips_75th_percentile": 0.00002, "landed_tips_95th_percentile": 0.00005}], sol_usd=70.0)
    assert tip["ok"] is True and tip["revert_burn_usd"] == 0.0

    # Profitable 2-leg Jupiter round-trip ($2000 -> TOKEN -> $2008.50)
    cyc = SJITO.evaluate_jupiter_roundtrip_arb(
        symbol="SOL",
        token_mint=SJITO.WSOL_MINT,
        leg1_dexes="Raydium",
        leg2_dexes="Meteora",
        borrow_usdc=2000.0,
        leg1_quote={"outAmount": "28571428571"},
        leg2_quote={"outAmount": "2008500000"},
        jito_tip_usd=0.0035,
        jito_tip_lamports=50000,
    )
    assert cyc["executable_now"] is True
    assert cyc["net_profit_usd"] > 4.0
    assert cyc["jito_bundle_spec"]["revert_burn_usd"] == 0.0

    # Bubloo 3-tranche ladder blocks active mint authority & caps ticket at 4% of pool liquidity
    ladders = SJITO.build_bubloo_velocity_extraction_ladders({
        "extraction_targets": [
            {"mint": "CLEAN1", "symbol": "CHIMP", "dex": "Meteora", "price_usd": 0.01, "liquidity_usd": 30000.0, "vol_liq_ratio": 4.8, "cabal_risk_score": 25.0, "signal": "LAUNCH_VELOCITY_EXTRACTION", "mint_authority_active": False, "freeze_authority_active": False},
            {"mint": "RUG1", "symbol": "BAD", "dex": "PumpSwap", "price_usd": 0.01, "liquidity_usd": 30000.0, "vol_liq_ratio": 9.0, "cabal_risk_score": 80.0, "signal": "LAUNCH_VELOCITY_EXTRACTION", "mint_authority_active": True, "freeze_authority_active": False},
        ]
    })
    assert len(ladders) == 1
    assert ladders[0]["symbol"] == "CHIMP"
    assert ladders[0]["entry_notional_usd"] == pytest.approx(1200.0, abs=0.01)
    assert len(ladders[0]["tranches"]) == 3
    assert ladders[0]["hard_stop_pct"] == -12.0

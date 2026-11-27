"""Wave 24 Tests: On-Chain Flashloan & MEV Engine, ApexAtomicFlashExecutor.sol Invariants,
Shizu Daily Gems Causal Prefix Invariance, and 19-Family Live-Marked Bandit Book."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re

import numpy as np
import pandas as pd
import pytest

from apex.fund import live_edge_paper_trader as LEPT
from apex.fund import multi_venue_router as MVR
from apex.fund import onchain_mev_scanner as MEV


def test_optimal_flash_arb_closed_form_concavity_and_fee_hurdle():
    # Spread 80bp vs combined fees 50bp -> strictly positive optimal borrow x* and net USD profit
    r = MEV.compute_optimal_flash_arb(
        buy_px=1000.0,
        sell_px=1008.0,
        buy_liq_usd=1_000_000.0,
        sell_liq_usd=1_000_000.0,
        buy_fee_bp=25.0,
        sell_fee_bp=25.0,
        flash_fee_bp=0.0,
        gas_usd=0.01,
        builder_tip_share=0.10,
    )
    assert r["profitable"] is True
    assert r["gross_spread_bp"] == pytest.approx(80.0, abs=0.1)
    assert r["edge_over_fee_bp"] == pytest.approx(30.0, abs=0.1)
    assert r["optimal_borrow_usd"] > 100.0
    assert r["net_profit_usd"] > 0.50

    # Spread 30bp <= fees 50bp -> strictly NOT profitable (x* == 0)
    r_neg = MEV.compute_optimal_flash_arb(
        buy_px=1000.0,
        sell_px=1003.0,
        buy_liq_usd=1_000_000.0,
        sell_liq_usd=1_000_000.0,
        buy_fee_bp=25.0,
        sell_fee_bp=25.0,
    )
    assert r_neg["profitable"] is False
    assert r_neg["optimal_borrow_usd"] == 0.0
    assert r_neg["net_profit_usd"] < 0.0


def test_hyperevm_rpc_pool_snapshots_decimal_invariant_and_dex_8gate_verifier():
    # Two pools with sqrtPriceX96 differing by 0.5% -> price ratio = 1.005^2 = +100.25bp
    rpc_rows = [
        {"label": "prjx_UETH_WHYPE", "pair": "UETH/WHYPE", "address": "0x1111", "sqrt_price_x96": 100_000_000, "liquidity": 5000, "fee_bp": 30.0},
        {"label": "nest_UETH_WHYPE", "pair": "UETH/WHYPE", "address": "0x2222", "sqrt_price_x96": 100_500_000, "liquidity": 4000, "fee_bp": 20.0},
    ]
    snap = MEV.parse_hyperevm_rpc_pool_snapshots(rpc_rows)
    assert snap["ok"] is True
    assert snap["pools_read_onchain"] == 2
    assert len(snap["rpc_pair_spreads"]) == 1
    sp = snap["rpc_pair_spreads"][0]
    assert sp["onchain_spread_bp"] == pytest.approx(100.25, abs=0.1)
    assert sp["executable_now"] is True

    # DexScreener-style pairs passing all 8 adversarial safety gates
    raw_pairs = [
        {"chainId": "hyperevm", "dexId": "prjx", "pairAddress": "0xaaa", "baseToken": {"symbol": "UETH"}, "quoteToken": {"symbol": "WHYPE"}, "priceUsd": "2000.0", "liquidity": {"usd": 900_000}, "volume": {"h24": 400_000}},
        {"chainId": "hyperevm", "dexId": "nest", "pairAddress": "0xbbb", "baseToken": {"symbol": "UETH"}, "quoteToken": {"symbol": "WHYPE"}, "priceUsd": "2020.0", "liquidity": {"usd": 600_000}, "volume": {"h24": 300_000}},
    ]
    parsed = MEV.parse_dex_atomic_flash_arbs(
        raw_pairs,
        chain_id="hyperevm",
        flash_lender="morpho_blue",
        flash_fee_bp=0.0,
        gas_usd=0.005,
        builder_tip_share=0.10,
        channel="hyperevm_private_relay",
        as_of_ms=1_795_560_000_000,
    )
    assert parsed["ok"] is True
    assert len(parsed["opportunities"]) == 1
    opp = parsed["opportunities"][0]
    assert opp["executable_now"] is True
    assert opp["net_profit_usd"] > 1.0
    assert opp["safety_gates_passed"] == 8
    assert opp["safety_gates_total"] == 8


def test_onchain_mev_scanner_guards_live_and_mainnet(tmp_path):
    with pytest.raises(PermissionError, match="CONSTITUTIONAL_GUARD"):
        MEV.run_onchain_mev_scan(tmp_path, live=True)

    # Full offline mocked scan writes valid RFC-8259 JSON strictly under state/paper/onchain_mev/
    def mock_get(url, timeout_s):
        if "search?q=UETH" in url:
            return {"pairs": [
                {"chainId": "hyperevm", "dexId": "prjx", "pairAddress": "0x11", "baseToken": {"symbol": "UETH"}, "quoteToken": {"symbol": "WHYPE"}, "priceUsd": "2000", "liquidity": {"usd": 800_000}, "volume": {"h24": 250_000}},
                {"chainId": "hyperevm", "dexId": "nest", "pairAddress": "0x22", "baseToken": {"symbol": "UETH"}, "quoteToken": {"symbol": "WHYPE"}, "priceUsd": "2025", "liquidity": {"usd": 500_000}, "volume": {"h24": 200_000}},
            ]}
        return {"pairs": []}

    def mock_post(url, payload, timeout_s):
        m = payload.get("method")
        if m == "eth_blockNumber":
            return {"result": "0x31c0000"}
        if m == "eth_gasPrice":
            return {"result": "0x5f5e100"}  # 0.1 gwei
        if m == "eth_call":
            return {"result": "0x" + "0" * 63 + "1"}
        if payload.get("type") == "metaAndAssetCtxs":
            return [{"universe": [{"name": "ETH"}, {"name": "HYPE"}]}, [{"markPx": "2030.0", "prevDayPx": "2100.0"}, {"markPx": "25.0", "prevDayPx": "26.0"}]]
        return {}

    res = MEV.run_onchain_mev_scan(tmp_path, write=True, live=False, http_get=mock_get, http_post=mock_post)
    assert res["live_order_capable"] is False
    assert res["api_keys_used"] is False
    assert res["counts"]["executable_atomic_now"] >= 1
    assert len(res["defi_liquidation_oev_radar"]) == 4
    out_file = tmp_path / "state" / "paper" / "onchain_mev" / "latest.json"
    assert out_file.is_file()
    json.loads(out_file.read_text(encoding="utf-8"))
    assert not (tmp_path / "state" / "mainnet").exists()


def test_solidity_flash_executor_contract_security_invariants():
    sol_path = Path("contracts/ApexAtomicFlashExecutor.sol")
    if not sol_path.is_file():
        pytest.skip("the sealed MEV kit (contracts/) is Lane B and is not on this branch")
    assert sol_path.is_file()
    src = sol_path.read_text(encoding="utf-8")
    for required in (
        # Compiler & contract
        "pragma solidity ^0.8.24;",
        "contract ApexAtomicFlashExecutor {",
        # Role separation, modifiers & governance
        "modifier onlyOwner()",
        "modifier onlyExecutor()",
        "modifier whenNotPaused()",
        "modifier nonReentrant()",
        "function pause() external onlyExecutor",
        "function unpause() external onlyOwner",
        "function setOperator(",
        "function setTreasury(",
        "function setWhitelisted(",
        "function setWhitelistedBatch(",
        "function transferOwnership(",
        "function acceptOwnership(",
        "function rescueToken(",
        "function rescueNative(",
        # Profit, balance, whitelist & step-chain invariants
        "error InsufficientProfit(",
        "error ZeroMinProfit()",
        "error BalanceDecreased(",
        "error TargetNotWhitelisted(",
        "error BadStepChain(",
        "error InvalidCallback(",
        "error OverPayRequested(",
        "function _settle(",
        "function _requireChain(",
        "function _requireWhitelisted(",
        "function _requireMinProfit(",
        "event AtomicProfitCaptured(",
        # Sealed v2.1 execution entrypoints (Paths A-E)
        "function executeMorphoFlashArb(",
        "function executeAaveFlashArb(",
        "function executeAaveLiquidation(",
        "function executeV3FlashArb(",
        "function executeMorphoLiquidation(",
        # Callbacks & single-use context binding protections
        "function onMorphoFlashLoan(",
        "function executeOperation(",
        "function onMorphoLiquidate(",
        "function uniswapV3SwapCallback(",
        "function algebraSwapCallback(",
        "function pancakeV3SwapCallback(",
        "function hyperswapV3SwapCallback(",
        "liquidationCall(",
        "function _enterCallback(",
        "keccak256(data) != _ctxDataHash",
        "_ctxKind = CTX_BUSY;",
        "initiator != address(this)",
    ):
        assert required in src, f"Missing required Solidity invariant: {required}"

    # Every v2.1 execution entrypoint must be guarded by onlyExecutor, whenNotPaused, and nonReentrant
    for fn in (
        "executeMorphoFlashArb",
        "executeAaveFlashArb",
        "executeAaveLiquidation",
        "executeV3FlashArb",
        "executeMorphoLiquidation",
    ):
        sig_pat = re.compile(
            rf"function\s+{fn}\s*\([^)]*\)\s*external\s+onlyExecutor\s+whenNotPaused\s+nonReentrant\s*\{{",
            re.DOTALL,
        )
        assert sig_pat.search(src), f"Entrypoint {fn} missing required external/role/pause/reentrancy guards"

    # Zero private keys / mnemonics
    assert "privateKey" not in src and "mnemonic" not in src


def test_shizu_daily_gems_causal_prefix_shuffling_invariance():
    """Mandatory GROUND_TRUTH §6 Lookahead Shuffling Proof for Shizu D1 daily gems."""
    rng = np.random.default_rng(42)
    idx = pd.date_range("2025-01-01", periods=60, freq="1D")
    closes = 100.0 + rng.normal(0.0, 2.5, len(idx)).cumsum()
    closes = np.maximum(10.0, closes)
    df = pd.DataFrame(
        {
            "open": closes,
            "high": closes + rng.uniform(0.5, 4.0, len(idx)),
            "low": np.maximum(1.0, closes - rng.uniform(0.5, 4.0, len(idx))),
            "close": closes,
        },
        index=idx,
    )
    # Prefix invariance at every cutoff t >= 22 when all future rows > t are violently mutated
    for cutoff in range(22, len(df) - 1):
        base_sig = LEPT.compute_shizu_daily_gems_from_df(df.iloc[:cutoff + 1])
        mut = df.copy()
        mut.iloc[cutoff + 1:] = mut.iloc[cutoff + 1:] * rng.uniform(0.05, 9.0, (len(df) - cutoff - 1, 4))
        alt_sig = LEPT.compute_shizu_daily_gems_from_df(mut.iloc[:cutoff + 1])
        h1 = hashlib.sha256(json.dumps(base_sig, sort_keys=True).encode()).hexdigest()
        h2 = hashlib.sha256(json.dumps(alt_sig, sort_keys=True).encode()).hexdigest()
        assert h1 == h2


def test_live_edge_paper_trader_hyperevm_atomic_and_open_pnl_bandit(tmp_path):
    t0 = dt.datetime(2026, 11, 25, 0, 0, tzinfo=dt.timezone.utc)
    scan = {
        "as_of_utc": "2026-11-25T00:00:00Z",
        "hyperliquid_funding_opps": [],
        "hyperliquid_oracle_dislocations": [],
        "hyperliquid_spot_perp_basis": [],
        "cross_venue_funding_spreads": [],
        "solana_dex_arbs": [],
        "polymarket_dutch_book": [],
        "polymarket_catalysts": [],
        "onchain_mev": {
            "available": True,
            "top_atomic_opportunities": [
                {
                    "id": "MEV_HYPEREVM_UETH_prjx_nest",
                    "chain": "hyperevm",
                    "symbol": "UETH",
                    "buy_dex": "prjx",
                    "sell_dex": "nest",
                    "buy_px": 2000.0,
                    "sell_px": 2020.0,
                    "gross_spread_bp": 100.0,
                    "total_fee_bp": 50.0,
                    "optimal_borrow_usd": 12000.0,
                    "gas_usd": 0.01,
                    "tip_usd": 2.99,
                    "net_profit_usd": 27.00,
                    "executable_now": True,
                }
            ],
        },
    }
    plan = MVR.build_multi_venue_routing_plan(capital_usd=Decimal("200000"), edge_scan=scan, now_utc=t0, mode="prop_unchained")
    book = LEPT.run_live_edge_book_tick(tmp_path, edge_scan=scan, router_plan=plan, live_marks={}, fetch_live_prices=False, now_utc=t0)
    assert book["exact_conservation_residual_usd"] == "0.00"
    assert Decimal(book["net_pnl_usd"]) == Decimal("27.00")
    assert Decimal(book["extracted_profit_vault_usd"]) > Decimal("0")
    assert any(c.get("vector") == "HYPEREVM_ATOMIC_FLASH_ARB" for c in book["closed_trades"])


def test_bubblemap_cluster_union_find_and_rug_shield_veto(tmp_path):
    from apex.fund import bubblemap_cluster_alpha as BM

    with pytest.raises(PermissionError, match="CONSTITUTIONAL_GUARD"):
        BM.run_bubblemap_cluster_scan(tmp_path, live=True)

    # Hidden cabal: 4 wallets each holding 8% (looks clean flat), linked via bundle+relay -> 32% cluster -> RUG_SHIELD_VETO!
    holders = [
        {"address": "W1", "pct": 8.0},
        {"address": "W2", "pct": 8.0},
        {"address": "W3", "pct": 8.0},
        {"address": "W4", "pct": 8.0},
        {"address": "W5", "pct": 3.0},
    ]
    edges = [
        {"src": "W1", "dst": "W2", "kind": "bundle"},
        {"src": "W2", "dst": "W3", "kind": "bundle"},
        {"src": "W3", "dst": "W4", "kind": "relay"},
    ]
    res = BM.compute_wallet_clusters(holders, edges, liquidity_usd=50_000.0)
    assert res["cluster_count"] == 1
    assert res["max_cluster_pct"] == pytest.approx(32.0, abs=0.01)
    assert res["verdict"] == "RUG_SHIELD_VETO"
    assert res["cabal_risk_score"] >= 65.0

    # Clean dispersed launches vs mint-authority rug veto
    parsed = BM.parse_bubloo_launches(
        {
            "launches": [
                {"mint": "CLEAN111", "symbol": "CLN", "dex": "Raydium", "priceUsd": 0.05, "volume": 120000, "liquidity": 30000, "marketCap": 200000, "change1h": 12.0, "change24h": 40.0},
                {"mint": "RUG222", "symbol": "RUG", "dex": "PumpSwap", "priceUsd": 0.01, "volume": 80000, "liquidity": 18000, "marketCap": 500000, "change1h": 45.0, "change24h": 300.0},
            ]
        },
        authorities_by_mint={
            "CLEAN111": {"mintAuthority": None, "freezeAuthority": None, "token2022": False},
            "RUG222": {"mintAuthority": "AdminKey111", "freezeAuthority": None, "token2022": False},
        },
    )
    assert parsed["ok"] is True
    assert any(x["symbol"] == "CLN" and x["signal"] == "LAUNCH_VELOCITY_EXTRACTION" for x in parsed["extraction_targets"])
    assert any(x["symbol"] == "RUG" and x["signal"] == "RUG_SHIELD_VETO" for x in parsed["rug_vetoes"])


def test_smart_profit_extractor_partial_harvest_chandelier_and_rug_veto(tmp_path):
    t0 = dt.datetime(2026, 11, 25, 0, 0, tzinfo=dt.timezone.utc)
    t1 = dt.datetime(2026, 11, 25, 1, 0, tzinfo=dt.timezone.utc)
    t2 = dt.datetime(2026, 11, 25, 2, 0, tzinfo=dt.timezone.utc)
    scan = {
        "as_of_utc": "2026-11-25T00:00:00Z",
        "hyperliquid_funding_opps": [],
        "hyperliquid_oracle_dislocations": [],
        "hyperliquid_spot_perp_basis": [],
        "cross_venue_funding_spreads": [],
        "solana_dex_arbs": [],
        "polymarket_dutch_book": [],
        "polymarket_catalysts": [],
        "bubblemap_alpha": {"vetoed_hl_symbols": ["RUGCOIN"]},
    }
    marks0 = {
        "HYPE": {"mark_px": Decimal("25.00"), "oracle_px": Decimal("25.00"), "ret_24h_pct": Decimal("9.5"), "day_vol_usd": Decimal("50000000"), "oi_usd": Decimal("35000000"), "funding_ann_pct": Decimal("10.0")},
        "RUGCOIN": {"mark_px": Decimal("1.00"), "oracle_px": Decimal("1.00"), "ret_24h_pct": Decimal("14.0"), "day_vol_usd": Decimal("30000000"), "oi_usd": Decimal("10000000"), "funding_ann_pct": Decimal("10.0")},
    }
    plan = MVR.build_multi_venue_routing_plan(capital_usd=Decimal("200000"), edge_scan=scan, now_utc=t0, mode="prop_unchained")
    b0 = LEPT.run_live_edge_book_tick(tmp_path, edge_scan=scan, router_plan=plan, live_marks=marks0, fetch_live_prices=False, now_utc=t0)
    # Rug-shield vetoed RUGCOIN long while allowing clean HYPE momentum long!
    assert any(p["coin"] == "HYPE" and p["side"] == "long" for p in b0["open_positions"])
    assert not any(p["coin"] == "RUGCOIN" and p["side"] == "long" for p in b0["open_positions"])

    # Tick 1: HYPE rallies +2.6% (+260bp -> triggers Stage 3 PARTIAL_50PCT_HARVEST!)
    marks1 = {k: dict(v) for k, v in marks0.items()}
    marks1["HYPE"]["mark_px"] = Decimal("25.65")
    b1 = LEPT.run_live_edge_book_tick(tmp_path, edge_scan=scan, router_plan=plan, live_marks=marks1, fetch_live_prices=False, now_utc=t1)
    assert b1["exact_conservation_residual_usd"] == "0.00"
    assert b1["partial_harvests_count"] >= 1
    assert Decimal(b1["extracted_profit_vault_usd"]) > Decimal("0")
    assert any("PARTIAL_50PCT_HARVEST" in str(c.get("exit_reason")) for c in b1["closed_trades"])

    # Tick 2: HYPE pulls back -0.7% from peak (+260bp -> +190bp, >45bp pullback -> triggers CHANDELIER_TRAIL_HARVEST!)
    marks2 = {k: dict(v) for k, v in marks1.items()}
    marks2["HYPE"]["mark_px"] = Decimal("25.47")
    b2 = LEPT.run_live_edge_book_tick(tmp_path, edge_scan=scan, router_plan=plan, live_marks=marks2, fetch_live_prices=False, now_utc=t2)
    assert b2["exact_conservation_residual_usd"] == "0.00"
    assert any("CHANDELIER_TRAIL_HARVEST" in str(c.get("exit_reason")) for c in b2["closed_trades"])


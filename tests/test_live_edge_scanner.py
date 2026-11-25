"""Offline unit tests for APEX Wave 22.2 Live Read-Only Edge Opportunity Scanner."""
from __future__ import annotations

import json
import pytest

from apex.fund import live_edge_scanner as LES


def test_live_guard_and_parsers_strict_rfc8259(tmp_path):
    with pytest.raises(PermissionError):
        LES.run_live_edge_scan(tmp_path, write=False, live=True)

    hl_mock = [
        {"universe": [{"name": "BTC"}, {"name": "HYPE"}, {"name": "LOWVOL"}]},
        [
            {"funding": "0.00005", "markPx": "100000", "oraclePx": "99800", "dayNtlVlm": "500000000", "openInterest": "2000"},
            {"funding": "0.00012", "markPx": "28.50", "oraclePx": "28.49", "dayNtlVlm": "85000000", "openInterest": "1000000"},
            {"funding": "0.0009", "markPx": "1.0", "oraclePx": "0.9", "dayNtlVlm": "50000", "openInterest": "1000"},
        ],
    ]
    byb_mock = {
        "result": {
            "list": [
                {"symbol": "BTCUSDT", "fundingRate": "0.00005", "fundingIntervalHour": "8", "turnover24h": "900000000"},
                {"symbol": "HYPEUSDT", "fundingRate": "0.0001", "fundingIntervalHour": "8", "turnover24h": "40000000"},
            ]
        }
    }
    poly_mock = [
        {"id": "101", "active": True, "closed": False, "question": "BTC > $120k by Dec?", "outcomePrices": '["0.48", "0.51"]', "liquidityNum": 80000, "volume24hr": 120000},
        {"id": "102", "active": True, "closed": False, "question": "Fed cuts in Dec?", "outcomePrices": ["0.65", "0.35"], "liquidityNum": 250000, "volume24hr": 500000},
    ]

    def fake_post(url, payload, timeout):
        if "evm" in url:
            return {"result": "0x123456"} if payload.get("method") == "eth_blockNumber" else {"result": "0x3b9aca00"}
        if payload.get("type") == "spotMetaAndAssetCtxs":
            return [
                {"tokens": [{"index": 0, "name": "USDC"}, {"index": 1, "name": "HYPE"}], "universe": [{"tokens": [1, 0]}]},
                [{"markPx": "28.30", "dayNtlVlm": "5000000"}],
            ]
        if payload.get("type") == "predictedFundings":
            return [["HYPE", [["HlPerp", {"fundingRate": "0.00012", "fundingIntervalHours": 1}], ["BinPerp", {"fundingRate": "0.0001", "fundingIntervalHours": 8}]]]]
        return hl_mock

    def fake_get(url, timeout):
        if "dexscreener" in url:
            return {
                "pairs": [
                    {"chainId": "solana", "dexId": "raydium", "baseToken": {"symbol": "SOL"}, "priceUsd": "200.00", "liquidity": {"usd": 5000000}, "volume": {"h24": 10000000}},
                    {"chainId": "solana", "dexId": "orca", "baseToken": {"symbol": "SOL"}, "priceUsd": "200.50", "liquidity": {"usd": 4000000}, "volume": {"h24": 8000000}},
                ]
            }
        return byb_mock if "bybit" in url else poly_mock

    out = LES.run_live_edge_scan(tmp_path, write=True, live=False, http_get=fake_get, http_post=fake_post)
    assert out["live_order_capable"] is False
    assert out["api_keys_used"] is False
    assert out["sources_ok"]["hyperliquid"] is True
    assert out["sources_ok"]["hl_spot_basis"] is True
    assert out["sources_ok"]["hyperevm_rpc"] is True
    assert out["sources_ok"]["solana_dex_arb"] is True
    assert out["sources_ok"]["polymarket"] is True
    assert out["hyperevm_rpc"]["block_number"] == 0x123456
    assert out["hyperevm_rpc"]["gas_gwei"] == pytest.approx(1.0, abs=1e-4)
    assert any(b["symbol"] == "HYPE" and b["basis_bp"] > 50.0 for b in out["hyperliquid_spot_perp_basis"])
    assert any(a["symbol"] == "SOL" and a["spread_bp"] == pytest.approx(25.0, abs=0.2) for a in out["solana_dex_arbs"])
    # HYPE 0.00012 * 24 * 365 * 100 = 105.12% ann vs Binance 0.0001 * 3 * 365 * 100 = 10.95% -> spread +94.17%
    assert any(o["symbol"] == "HYPE" for o in out["hyperliquid_funding_opps"])
    assert any(s["symbol"] == "HYPE" and s["spread_ann_pct"] > 90.0 for s in out["cross_venue_funding_spreads"])
    # BTC mark 100000 vs oracle 99800 -> +20.04 bp dislocation
    assert any(d["symbol"] == "BTC" and d["basis_bp"] > 19.0 for d in out["hyperliquid_oracle_dislocations"])
    # Polymarket 0.48 + 0.51 = 0.99 -> +100 bp Dutch-book
    assert len(out["polymarket_dutch_book"]) == 1 and out["polymarket_dutch_book"][0]["gross_arb_bp"] == pytest.approx(100.0, abs=0.5)
    assert len(out["polymarket_catalysts"]) == 1

    saved = tmp_path / "state" / "paper" / "edge_scanner" / "latest.json"
    assert saved.is_file()
    parsed = json.loads(saved.read_text(encoding="utf-8"))
    assert parsed["payload_sha256_16"] == out["payload_sha256_16"]

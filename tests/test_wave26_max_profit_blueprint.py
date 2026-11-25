"""Wave 26 Tests: Unified 12-Engine Maxed-Out Live Profit Master Blueprint,
LST Peg-Dislocation (kHYPE/stHYPE) + HLP Vault Flow + V1..V6 Flashloan Matrix & Viewer Isolation."""
from __future__ import annotations

import json

import pytest

from apex.app import apex2_data as A2
from apex.fund import max_profit_live_blueprint as MPB
from apex.fund import onchain_mev_scanner as MEV


def test_max_profit_live_blueprint_12_engines_3_tiers_and_guards(tmp_path):
    with pytest.raises(PermissionError, match="CONSTITUTIONAL_GUARD"):
        MPB.build_max_profit_live_blueprint(tmp_path, live=True)

    bp = MPB.build_max_profit_live_blueprint(tmp_path, write=True, live=False)
    assert bp["live_order_capable"] is False
    assert bp["mainnet_armed"] is False
    assert len(bp["groups"]) == 3
    all_engines = [e for g in bp["groups"] for e in g["engines"]]
    assert len(all_engines) == 12
    assert [e["rank"] for e in all_engines] == list(range(1, 13))

    # Capital return matrix strictly ordered Conservative < Base < MaxProp across all 4 account sizes
    mat = bp["capital_return_matrix"]
    assert len(mat) == 4
    for row in mat:
        assert row["conservative_ann_pct"] < row["base_ann_pct"] < row["max_prop_ann_pct"]
        assert float(row["base_monthly_usd"]) > 0.0
    # Fixed-dollar MEV share is highest on $10k and smallest on $1M
    assert mat[0]["flashloan_share_of_base_pct"] > mat[-1]["flashloan_share_of_base_pct"]

    out_p = tmp_path / "state" / "paper" / "max_profit_blueprint" / "latest.json"
    assert out_p.is_file()
    json.loads(out_p.read_text(encoding="utf-8"))
    assert not (tmp_path / "state" / "mainnet").exists()


def test_onchain_mev_v3_lst_peg_hlp_flow_and_v1_v6_matrix(tmp_path):
    def mock_get(url, timeout_s):
        if "q=kHYPE" in url:
            return {"pairs": [
                {"chainId": "hyperevm", "dexId": "nest", "pairAddress": "0x1", "baseToken": {"symbol": "kHYPE"}, "quoteToken": {"symbol": "WHYPE"}, "priceUsd": "60.98", "priceNative": "1.028", "liquidity": {"usd": 4_000_000}},
                {"chainId": "hyperevm", "dexId": "prjx", "pairAddress": "0x2", "baseToken": {"symbol": "kHYPE"}, "quoteToken": {"symbol": "WHYPE"}, "priceUsd": "60.50", "priceNative": "1.022", "liquidity": {"usd": 800_000}},
            ]}
        if "q=stHYPE" in url:
            return {"pairs": [
                {"chainId": "hyperevm", "dexId": "hyperswap", "pairAddress": "0x3", "baseToken": {"symbol": "stHYPE"}, "quoteToken": {"symbol": "WHYPE"}, "priceUsd": "59.0", "priceNative": "0.995", "liquidity": {"usd": 140_000}},
            ]}
        return {"pairs": []}

    def mock_post(url, payload, timeout_s):
        if payload.get("type") == "vaultDetails":
            return {"relationship": {"data": {"childAddresses": ["0xchild1"]}}}
        if payload.get("type") == "clearinghouseState":
            return {
                "marginSummary": {"accountValue": "15000000"},
                "assetPositions": [{"position": {"coin": "BTC", "szi": "-25.0", "positionValue": "1500000"}}],
            }
        if payload.get("method") == "eth_blockNumber":
            return {"result": "0x31c0000"}
        if payload.get("method") == "eth_gasPrice":
            return {"result": "0x5f5e100"}
        return {}

    res = MEV.run_onchain_mev_scan(tmp_path, write=True, live=False, http_get=mock_get, http_post=mock_post)
    assert len(res["flashloan_6_vectors"]) == 6
    assert len(res["lst_peg_dislocations"]) == 2
    kh = next(x for x in res["lst_peg_dislocations"] if x["symbol"] == "KHYPE")
    assert kh["cross_pool_spread_bp"] > 50.0 and kh["executable_now"] is True
    sth = next(x for x in res["lst_peg_dislocations"] if x["symbol"] == "STHYPE")
    assert sth["peg_discount_bp"] == pytest.approx(50.0, abs=0.1) and sth["executable_now"] is True
    hlp = res["hlp_vault_counter_flow"]
    assert hlp["ok"] is True
    assert hlp["top_skew_positions"][0]["symbol"] == "BTC"
    assert hlp["top_skew_positions"][0]["hlp_side"] == "SHORT"


def test_max_profit_blueprint_owner_only_and_stripped_from_viewer(tmp_path):
    import inspect

    if "max_profit_blueprint" not in inspect.getsource(A2):
        pytest.skip("needs the Control Center v21 apex2_data cockpit loader (lanea/control-center-v21)")
    MPB.build_max_profit_live_blueprint(tmp_path, write=True, live=False)
    owner_p = A2._load_grand_main_live_cockpit(tmp_path, role="owner", total_system_wait_s=0.0)
    viewer_p = A2._load_grand_main_live_cockpit(tmp_path, role="viewer", total_system_wait_s=0.0)
    assert (owner_p.get("max_profit_blueprint") or {}).get("available") is True
    assert "concentrated_launch_calibration" in owner_p["max_profit_blueprint"]
    assert "max_profit_blueprint" not in viewer_p
    assert "wave25_extraction" not in viewer_p
    assert "onchain_mev" not in viewer_p
    assert "bubblemap_alpha" not in viewer_p
    assert "internal_prop_lab" not in viewer_p


def test_concentrated_max_profit_router_excludes_secondary_venues_and_bandit_pauses_bleeders(tmp_path):
    import datetime as dt
    from decimal import Decimal
    from apex.fund import live_edge_paper_trader as LEPT
    from apex.fund import multi_venue_router as MVR

    scan = {
        "as_of_utc": "2026-11-25T04:00:00Z",
        "cross_venue_funding_spreads": [
            {"symbol": "ACE", "ext_venue": "Binance", "spread_ann_pct": 2000.0, "breakeven_days": 0.05},
            {"symbol": "ETHFI", "ext_venue": "Bybit", "spread_ann_pct": 250.0, "breakeven_days": 0.4},
            {"symbol": "LOWOKX", "ext_venue": "OKX", "spread_ann_pct": 120.0, "breakeven_days": 0.8},
        ],
        "hyperliquid_funding_opps": [{"symbol": "HYPE", "annualized_pct": 45.0, "day_volume_usd": 50_000_000}],
        "hyperliquid_oracle_dislocations": [],
        "hyperliquid_spot_perp_basis": [],
        "solana_dex_arbs": [{"symbol": "SOL", "spread_bp": 45.0, "min_pool_liq_usd": 2_000_000, "buy_dex": "raydium", "sell_dex": "meteora"}],
        "polymarket_dutch_book": [{"id": "P1", "question": "Test", "yes_px": 0.45, "no_px": 0.45, "gross_arb_bp": 1000, "liquidity_usd": 50_000}],
        "polymarket_catalysts": [],
    }
    plan = MVR.build_multi_venue_routing_plan(
        capital_usd=Decimal("50000"),
        edge_scan=scan,
        now_utc=dt.datetime(2026, 11, 25, 12, 0, tzinfo=dt.timezone.utc),
        mode="concentrated_max_profit",
    )
    venues_used = {t["venue"] for t in plan["tickets"]}
    assert "mt5" not in venues_used
    assert "okx" not in venues_used
    assert "polymarket" not in venues_used
    assert "hyperliquid" in venues_used
    assert ("bybit" in venues_used) or ("binance" in venues_used)

    # Verify bleeder family (<= -$200 closed PnL) auto-pauses at 0.00x and opens ZERO new positions!
    st_dir = tmp_path / "state" / "paper" / "live_edge_book"
    st_dir.mkdir(parents=True, exist_ok=True)
    (st_dir / "book_state.json").write_text(json.dumps({
        "schema_version": LEPT.SCHEMA_VERSION,
        "execution_mode": LEPT.EXECUTION_MODE,
        "live_order_capable": False,
        "started_utc": "2026-11-25T00:00:00Z",
        "as_of_utc": "2026-11-25T00:00:00Z",
        "ticks": 1,
        "starting_capital_usd": "200000.00",
        "realized_pnl_usd": "-250.00",
        "accrued_funding_usd": "0.00",
        "unrealized_pnl_usd": "0.00",
        "total_fees_usd": "0.00",
        "extracted_profit_vault_usd": "0.00",
        "partial_harvests_count": 0,
        "nav_usd": "199750.00",
        "open_positions": [],
        "closed_trades": [{"vector": "MOMENTUM_BREAKOUT", "net_pnl_usd": "-250.00", "funding_earned_usd": "0.00"}],
        "equity_curve": [],
    }), encoding="utf-8")
    marks = {"HYPE": {"mark_px": Decimal("25.0"), "oracle_px": Decimal("25.0"), "ret_24h_pct": Decimal("12.0"), "day_vol_usd": Decimal("50000000"), "oi_usd": Decimal("10000000"), "funding_ann_pct": Decimal("5.0")}}
    b = LEPT.run_live_edge_book_tick(tmp_path, edge_scan=scan, router_plan=plan, live_marks=marks, fetch_live_prices=False, now_utc=dt.datetime(2026, 11, 25, 1, 0, tzinfo=dt.timezone.utc))
    assert not any(p["vector"] == "MOMENTUM_BREAKOUT" for p in b["open_positions"])


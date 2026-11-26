"""Tests for shared exact-Decimal Hyperliquid unified-account NAV (apex/fund/nav.py)."""
from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from apex.app import trading as T
from apex.fund import nav


def test_to_decimal_rejects_bool_nan_inf_and_garbage():
    assert nav.to_decimal("123.45") == Decimal("123.45")
    assert nav.to_decimal(100) == Decimal("100")
    assert nav.to_decimal(12.5) == Decimal("12.5")
    for bad in (True, False, None, "", "   ", float("nan"), float("inf"), float("-inf"), "NaN", "Inf", "abc"):
        with pytest.raises(ValueError):
            nav.to_decimal(bad)


def test_load_hedge_outside_handles_missing_valid_and_corrupt(tmp_path):
    assert nav.load_hedge_outside(None) is None
    missing = tmp_path / "hedge.json"
    assert nav.load_hedge_outside(missing) is None

    missing.write_text(json.dumps({"outside": 12.5, "at": "2026-11-26T00:00:00Z"}), encoding="utf-8")
    assert nav.load_hedge_outside(missing) == Decimal("12.5")

    for bad_content in (
        "not-json",
        json.dumps({"other": 1}),
        json.dumps({"outside": True}),
        json.dumps({"outside": -1}),
        json.dumps({"outside": "NaN"}),
    ):
        missing.write_text(bad_content, encoding="utf-8")
        assert nav.load_hedge_outside(missing) is None


def test_unified_nav_values_sleeve_hype_above_outside_and_ignores_unrelated_spot():
    balances = [
        {"coin": "USDC", "total": "20000.00", "hold": "4000.00"},
        {"coin": "HYPE", "total": "175.50"},
        {"coin": "PURR", "total": "999999"},
    ]
    # No hedge active -> USDC only, unrelated spot ignored, mids not needed.
    total, dollars, hedge = nav.unified_nav("4000.00", balances)
    assert (total, dollars, hedge) == (Decimal("20000.00"), Decimal("20000.00"), Decimal("0"))

    # Hedge active with owner's pre-existing 15.50 HYPE -> values only the sleeve's 160.00 HYPE.
    total, dollars, hedge = nav.unified_nav(
        "4000.00",
        balances,
        mids={"HYPE": "62.50"},
        hedge_outside=Decimal("15.50"),
    )
    assert dollars == Decimal("20000.00")
    assert hedge == Decimal("10000.0000")
    assert total == Decimal("30000.0000")


def test_unified_nav_fails_closed_when_spot_below_perp_or_hype_mid_missing():
    balances = [
        {"coin": "USDC", "total": "500.00"},
        {"coin": "HYPE", "total": "10.0"},
    ]
    with pytest.raises(RuntimeError, match="below the perp value"):
        nav.unified_nav("800.00", balances)

    for bad_mids in (None, {}, {"HYPE": "0"}, {"HYPE": "-5"}, {"HYPE": "NaN"}, {"BTC": "60000"}):
        with pytest.raises(RuntimeError, match="HYPE mid price"):
            nav.unified_nav("200.00", balances, mids=bad_mids, hedge_outside=Decimal("0"))


def test_trading_account_state_fails_closed_on_mainnet_when_hype_mid_missing():
    def info(body):
        t = body["type"]
        if t == "clearinghouseState":
            return {"marginSummary": {"accountValue": "4000", "totalMarginUsed": "1000"}, "assetPositions": []}
        if t == "spotClearinghouseState":
            return {"balances": [{"coin": "USDC", "total": "20000", "hold": "1000"}, {"coin": "HYPE", "total": "100"}]}
        if t == "userAbstraction":
            return "unifiedAccount"
        if t == "allMids":
            return {"BTC": "60000"}  # HYPE missing!
        raise AssertionError(t)

    st = T.account_state("0x" + "a" * 40, testnet=False, info=info)
    assert st["equity"] is None
    assert st["equity_ok"] is False
    assert st["error"]

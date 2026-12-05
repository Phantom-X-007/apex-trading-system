"""Regression tests for strict finite Decimal parsing in mainnet.account_read and fail-closed ccxt_refusal."""
from __future__ import annotations

import builtins
import sys
import pytest

from apex.live import mainnet as M

ADDR = "0x" + "1" * 40


class _Resp:
    def __init__(self, payload):
        self._p = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._p


def _post_for(
    *,
    ch_state=None,
    mode="unifiedAccount",
    spot=None,
    builder_state=None,
    agents=None,
):
    ch_state = ch_state if ch_state is not None else {
        "marginSummary": {"accountValue": "1000.0", "totalMarginUsed": "100.0"},
        "assetPositions": [],
    }
    spot = spot if spot is not None else {
        "balances": [{"coin": "USDC", "total": "1000.0", "hold": "100.0"}, {"coin": "HYPE", "total": "5.0"}]
    }
    builder_state = builder_state if builder_state is not None else {
        "marginSummary": {"accountValue": "0.0", "totalMarginUsed": "0.0"},
        "assetPositions": [],
    }
    agents = agents if agents is not None else []

    def post(url, json=None, timeout=15):
        t = json["type"]
        if t == "clearinghouseState":
            return _Resp(builder_state if json.get("dex") == M.BUILDER_DEX else ch_state)
        if t == "userAbstraction":
            return _Resp(mode)
        if t == "spotClearinghouseState":
            return _Resp(spot)
        if t == "extraAgents":
            return _Resp(agents)
        if t == "subAccounts":                         # R-047: none
            return _Resp(None)
        raise AssertionError(f"unexpected info call: {json}")

    return post


@pytest.mark.parametrize("bad", ["NaN", "nan", "Infinity", "-Infinity", "inf", "1e400", "-1e400", "not-a-number", True])
def test_account_read_fails_closed_on_non_finite_account_value_or_margin(bad):
    p1 = _post_for(ch_state={"marginSummary": {"accountValue": bad, "totalMarginUsed": "10"}, "assetPositions": []})
    with pytest.raises(RuntimeError):
        M.account_read(ADDR, post=p1)

    p2 = _post_for(ch_state={"marginSummary": {"accountValue": "1000", "totalMarginUsed": bad}, "assetPositions": []})
    with pytest.raises(RuntimeError):
        M.account_read(ADDR, post=p2)


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity", "1e400", "-1e400", "abc"])
def test_account_read_fails_closed_on_non_finite_positions_and_spot_balances(bad):
    # Main perp szi NaN must never create a phantom position
    p_szi = _post_for(ch_state={
        "marginSummary": {"accountValue": "1000", "totalMarginUsed": "10"},
        "assetPositions": [{"position": {"coin": "BTC", "szi": bad}}],
    })
    with pytest.raises(RuntimeError):
        M.account_read(ADDR, post=p_szi)

    # Builder dex szi / margin NaN must raise
    p_bx = _post_for(builder_state={
        "marginSummary": {"accountValue": "0", "totalMarginUsed": bad},
        "assetPositions": [],
    })
    with pytest.raises(RuntimeError):
        M.account_read(ADDR, post=p_bx)

    # Unified mode spot USDC total / hold NaN must never pass `usdc + 1 < equity`
    p_usdc = _post_for(spot={"balances": [{"coin": "USDC", "total": bad, "hold": "0"}]})
    with pytest.raises(RuntimeError):
        M.account_read(ADDR, post=p_usdc)

    p_hold = _post_for(spot={"balances": [{"coin": "USDC", "total": "1000", "hold": bad}]})
    with pytest.raises(RuntimeError):
        M.account_read(ADDR, post=p_hold)

    # Spot HYPE balance NaN must raise
    p_hype = _post_for(spot={"balances": [{"coin": "USDC", "total": "1000", "hold": "0"}, {"coin": "HYPE", "total": bad}]})
    with pytest.raises(RuntimeError):
        M.account_read(ADDR, post=p_hype)


@pytest.mark.parametrize("bad_entry", ["garbage", 42, {"position": "not-a-dict"}])
def test_account_read_fails_closed_on_malformed_asset_position_entries(bad_entry):
    p_core = _post_for(ch_state={
        "marginSummary": {"accountValue": "1000", "totalMarginUsed": "10"},
        "assetPositions": [bad_entry],
    })
    with pytest.raises(RuntimeError, match="malformed"):
        M.account_read(ADDR, post=p_core)

    p_bx = _post_for(builder_state={
        "marginSummary": {"accountValue": "0", "totalMarginUsed": "0"},
        "assetPositions": [bad_entry],
    })
    with pytest.raises(RuntimeError, match="malformed"):
        M.account_read(ADDR, post=p_bx)


def test_account_read_uses_exact_decimal_summation_for_unified_spot():
    p = _post_for(
        ch_state={"marginSummary": {"accountValue": "1000.3", "totalMarginUsed": "100.1"}, "assetPositions": []},
        spot={"balances": [
            {"coin": "USDC", "total": "1000.1", "hold": "50.1"},
            {"coin": "USDC", "total": "0.2", "hold": "50.2"},
            {"coin": "HYPE", "total": "1.1"},
            {"coin": "HYPE", "total": "2.2"},
        ]},
    )
    out = M.account_read(ADDR, post=p)
    assert out["equity"] == 1000.3
    assert out["spot_usdc"] == 1000.3
    assert out["margin_used"] == 100.3
    assert out["spot_hype"] == 3.3


def test_ccxt_refusal_fails_closed_when_version_guard_missing(monkeypatch):
    real_import = builtins.__import__
    monkeypatch.delitem(sys.modules, "apex.version_guard", raising=False)

    def blocked_import(name, globals=None, locals=None, fromlist=(), level=0):
        if "version_guard" in name or (fromlist and "assert_ccxt_ok" in fromlist):
            err = ModuleNotFoundError("No module named 'apex.version_guard'")
            err.name = "apex.version_guard"
            raise err
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", blocked_import)
    why = M.ccxt_refusal()
    assert why is not None and "could not be loaded" in why

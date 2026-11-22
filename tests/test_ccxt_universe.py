"""Offline test suite for Universal CCXT 100+ Exchange Discovery, MultiVenueAdapter, Simulator & Wallet Aggregator.

Hard guarantees verified here:
- ZERO live network calls (sockets explicitly blocked during discovery and execution tests).
- `discover_ccxt_venues()` discovers >= 100 venues from installed `ccxt` offline and works with fake modules.
- `UniversalCcxtAdapter` delegates rounding strictly to `price_to_precision` / `amount_to_precision` (GROUND_TRUTH §0.2).
- Hyperliquid automatically receives `CCXT_QUIET = {"builderFee": False, "refSet": True}` (GROUND_TRUTH §1.1).
- `SentJournal` pre-send persistence and timeout-after-accept reconciliation guarantee zero double fills across venues.
- `paper_only=True` default, explicit `allow_live=True` + non-withdrawal capability gate, and `WithdrawalForbiddenError`.
- `VenueHealth.HALTED` / `DEGRADED` and isolated 429 backoff block openings while permitting `reduce_only` and `cancel()`.
- `MultiVenueWalletAggregator` consolidates 6 heterogeneous exchanges, normalizes stablecoins & coin-margined balances,
  computes concentration share & cross-venue net/gross exposure, and scrubs all sensitive fields.
- AST & static audit confirms zero withdrawal calls and zero hardcoded secrets in `apex/desk/ccxt_universe.py`.
"""
from __future__ import annotations

import ast
import inspect
import json
import re
import socket
import types
from pathlib import Path
from typing import Any, Dict, List

import pytest

from apex import venue_profiles as vp
from apex.desk import ccxt_universe as cu
from apex.desk import venue_spine as vs


# ------------------------------------------------------------------------------------------------ helpers
class _NonSimulatedRealLikeExchange:
    """Minimal mock mimicking a real non-simulated CCXT exchange (is_simulated=False)."""

    id = "binance"
    rateLimit = 50
    has = {
        "createOrder": True,
        "cancelOrder": True,
        "fetchOrder": True,
        "fetchOpenOrders": True,
        "fetchBalance": True,
        "fetchPositions": True,
        "fetchMyTrades": True,
        "fetchL2OrderBook": True,
    }
    markets = {
        "BTC/USDT:USDT": {
            "symbol": "BTC/USDT:USDT",
            "base": "BTC",
            "quote": "USDT",
            "settle": "USDT",
            "contractSize": 1.0,
            "precision": {"price": 0.1, "amount": 0.001},
            "limits": {"cost": {"min": 10.0}},
        }
    }

    def __init__(self, permissions: Dict[str, Any] | None = None):
        self.options: Dict[str, Any] = {}
        self.create_order_calls = 0
        self.api_key_permissions = permissions

    def describe(self) -> Dict[str, Any]:
        return {"id": self.id, "name": "Binance", "has": dict(self.has), "rateLimit": self.rateLimit}

    def price_to_precision(self, symbol: str, price: float) -> str:
        return f"{round(float(price), 1):.1f}"

    def amount_to_precision(self, symbol: str, amount: float) -> str:
        return f"{round(float(amount), 3):.3f}"

    def create_order(self, symbol: str, type: str, side: str, amount: str, price: str, params: Dict[str, Any]) -> Dict[str, Any]:
        self.create_order_calls += 1
        return {
            "id": f"live-mock-{self.create_order_calls}",
            "clientOrderId": params.get("clientOrderId"),
            "symbol": symbol,
            "side": side,
            "amount": float(amount),
            "filled": float(amount),
            "remaining": 0.0,
            "price": float(price),
            "average": float(price),
            "status": "closed",
        }


# ------------------------------------------------------------------------------------------------ 1. offline discovery
def test_discover_ccxt_venues_real_installed_offline_over_100(monkeypatch):
    """Installed ccxt must enumerate >= 100 venues deterministically with ZERO socket/network calls."""
    def _block_network(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("Network call attempted during offline discovery!")

    monkeypatch.setattr(socket, "create_connection", _block_network)
    monkeypatch.setattr(socket.socket, "connect", _block_network)

    venues = cu.discover_ccxt_venues()
    assert len(venues) >= 100
    assert list(venues.keys()) == sorted(venues.keys())

    # Tier 1 verified/core venues present and accurately classified
    for eid in ("binance", "hyperliquid", "okx", "bybit", "deribit", "kraken", "coinbase", "kucoin", "gate", "bitget"):
        assert eid in venues, f"expected {eid} in discovered CCXT universe"
        assert venues[eid].tier == 1

    # APEX venue_profiles linkage & verified field accuracy
    for profiled in ("hyperliquid", "binance", "okx", "bybit", "deribit"):
        assert venues[profiled].has_apex_profile is True
        assert venues[profiled].apex_profile_name == profiled
    assert "interval_h" in venues["binance"].apex_verified_fields
    assert "taker_bp" in venues["deribit"].apex_verified_fields
    assert venues["kraken"].has_apex_profile is False
    assert venues["kraken"].apex_verified_fields == ()
    assert venues["binanceusdm"].has_apex_profile is False
    assert venues["binanceusdm"].apex_profile_name == "binance"

    # Hyperliquid DEX + perp capabilities + fee defaults
    hl = venues["hyperliquid"]
    assert hl.is_dex is True
    assert hl.swap is True
    assert hl.funding is True
    assert hl.l2_book is True
    assert hl.swap_maker_bp == pytest.approx(1.5)
    assert hl.swap_taker_bp == pytest.approx(4.5)

    # Summary spans all 3 tiers including Tier 3 DEX venues
    summary = cu.summarize_universe(venues)
    assert summary["total_venues"] == len(venues)
    assert summary["by_tier"][1] >= 10
    assert summary["by_tier"][2] >= 50
    assert summary["by_tier"][3] >= 5
    assert summary["dex_venues"] >= 5
    assert summary["l2_book_venues"] >= 100


def test_discover_ccxt_venues_with_deterministic_fake_module():
    """discover_ccxt_venues works cleanly with an injected fake ccxt module."""
    class FakeAlpha:
        def __init__(self, cfg=None):
            self.cfg = cfg

        def describe(self):
            return {
                "id": "alphaex",
                "name": "AlphaEx",
                "pro": True,
                "dex": False,
                "rateLimit": 75,
                "fees": {"swap": {"maker": 0.0001, "taker": 0.0004}},
                "has": {
                    "spot": True,
                    "swap": True,
                    "future": False,
                    "fetchFundingRate": "emulated",
                    "fetchL2OrderBook": True,
                    "fetchOrder": True,
                    "fetchOpenOrders": True,
                    "createOrder": True,
                    "cancelOrder": True,
                },
            }

    class FakeDexBeta:
        def describe(self):
            return {
                "id": "dexbeta",
                "name": "DexBeta",
                "pro": False,
                "dex": True,
                "rateLimit": 200,
                "fees": {"trading": {"maker": 0.0002, "taker": 0.0005}},
                "has": {
                    "spot": False,
                    "swap": True,
                    "fetchL2OrderBook": True,
                    "fetchOrder": False,
                    "createOrder": True,
                    "cancelOrder": True,
                },
            }

    fake_mod = types.SimpleNamespace(exchanges=["dexbeta", "alphaex"], alphaex=FakeAlpha, dexbeta=FakeDexBeta)
    discovered = cu.discover_ccxt_venues(fake_mod)
    assert list(discovered.keys()) == ["alphaex", "dexbeta"]

    a = discovered["alphaex"]
    assert a.tier == 2 and a.swap and a.spot and a.funding and a.funding_emulated and a.ws and a.l2_book
    assert a.maker_bp == pytest.approx(1.0) and a.taker_bp == pytest.approx(4.0)
    assert a.rate_limit_ms == pytest.approx(75.0)
    assert a.has_apex_profile is False

    b = discovered["dexbeta"]
    assert b.tier == 3 and b.is_dex and b.swap and not b.spot and not b.funding and not b.has_fetch_order
    assert b.maker_bp == pytest.approx(2.0) and b.taker_bp == pytest.approx(5.0)


# ------------------------------------------------------------------------------------------------ 2. HL CCXT_QUIET & cloid
def test_hyperliquid_applies_ccxt_quiet_automatically(tmp_path):
    ex = cu.FakeCcxtExchange("hyperliquid")
    ex.options["builderFee"] = True
    ex.options["refSet"] = False
    journal = cu.UniversalSentJournal(tmp_path / "hl.jsonl")
    ad = cu.UniversalCcxtAdapter(ex, journal)

    assert ex.options["builderFee"] is False
    assert ex.options["refSet"] is True
    assert ad.client_id("c1", "BTC", "0") == vs.encode_client_id("hyperliquid", "c1", "BTC", "0")
    assert re.fullmatch(r"^0x[0-9a-f]{32}$", ad.client_id("c1", "BTC", "0"))


def test_cloid_sanitization_across_profiled_and_arbitrary_venues():
    # Profiled venues match venue_spine.encode_client_id identically
    for v in ("hyperliquid", "binance", "okx", "bybit", "deribit"):
        assert cu.encode_ccxt_client_id(v, "cyc-1", "BTC", "leg-a") == vs.encode_client_id(v, "cyc-1", "BTC", "leg-a")

    # Arbitrary and strict-rule CCXT venues
    gate_cid = cu.encode_ccxt_client_id("gate", "cyc-1", "BTC", "leg-a")
    assert gate_cid.startswith("t-apx") and len(gate_cid) <= 30

    cb_cid = cu.encode_ccxt_client_id("coinbase", "cyc-1", "BTC", "leg-a")
    assert re.fullmatch(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$", cb_cid)

    exotic_cid = cu.encode_ccxt_client_id("obscure_regional_cex", "cyc-1", "ETH", "leg-1")
    assert re.fullmatch(r"^[A-Za-z0-9]{1,32}$", exotic_cid)
    assert cu.sanitize_client_id("obscure_regional_cex", "bad/id with spaces!@#$" * 5) != ""
    assert re.fullmatch(r"^[A-Za-z0-9]{1,32}$", cu.sanitize_client_id("obscure_regional_cex", "bad/id!@#"))


# ------------------------------------------------------------------------------------------------ 3. precision rounding
def test_precision_delegation_via_price_and_amount_to_precision(tmp_path):
    """GROUND_TRUTH §0.2: adapter must ALWAYS delegate rounding to exchange precision methods."""
    for venue_id, raw_px, raw_qty, expected_px, expected_qty in (
        # W2-04: buy limits round down when venue precision would exceed the caller's bound.
        ("binance", 65_123.487654, 0.1234567, 65_123.4, 0.123),
        ("kraken", 3_250.9876, 1.56789, 3_250.98, 1.56),
        ("hyperliquid", 65_432.987, 0.25678, 65_432.0, 0.256),
        ("gate", 162.123456, 4.98765, 162.123, 4.9),
    ):
        ex = cu.FakeCcxtExchange(venue_id)
        journal = cu.UniversalSentJournal(tmp_path / f"{venue_id}_prec.jsonl")
        ad = cu.UniversalCcxtAdapter(ex, journal)
        coin = "BTC" if raw_px > 10_000 else ("ETH" if raw_px > 1_000 else "SOL")

        ex.precision_calls.clear()
        ok, status, lk = ad.submit_order("cyc-prec", coin, "buy", raw_qty, raw_px, reduce_only=False, leg="0")
        assert ok is True and status == "filled" and lk is not None

        # Verify both price_to_precision(sym, raw_px) and amount_to_precision(sym, raw_qty) were invoked by adapter
        assert any(c[0] == "price" and c[2] == raw_px for c in ex.precision_calls)
        assert any(c[0] == "amount" and c[2] == raw_qty for c in ex.precision_calls)
        placed = ex._orders[-1]
        assert placed["price"] == pytest.approx(expected_px)
        assert placed["amount"] == pytest.approx(expected_qty)
        assert lk.filled_qty == pytest.approx(expected_qty)
        # Execution realism: buy fills at ask (> mid), never at exact mid
        mid = ex._sim_markets[placed["symbol"]].mid
        assert lk.avg_px is not None and lk.avg_px > mid

    # Quantity that rounds down to 0 is rejected cleanly without hitting create_order
    ex_zero = cu.FakeCcxtExchange("binance")
    ad_zero = cu.UniversalCcxtAdapter(ex_zero, cu.UniversalSentJournal(tmp_path / "zero.jsonl"))
    ok_z, st_z, lk_z = ad_zero.submit_order("cyc-z", "BTC", "buy", 0.0001, 65_100.0)
    assert ok_z is False and st_z == "rejected" and lk_z is not None and lk_z.detail == "qty_rounded_to_zero"
    assert ex_zero.create_order_calls == 0


# ------------------------------------------------------------------------------------------------ 4. SentJournal & timeout reconciliation
@pytest.mark.parametrize("venue_id", ["binance", "okx", "hyperliquid", "kucoin"])
def test_sent_journal_presend_and_timeout_after_accept_zero_double_fills(tmp_path, venue_id):
    """Pre-send intent is durable before wire send; timeout-after-accept reconciles with ZERO double fills."""
    ex = cu.FakeCcxtExchange(venue_id)
    jpath = tmp_path / f"{venue_id}_journal.jsonl"
    journal = cu.UniversalSentJournal(jpath)
    ad = cu.UniversalCcxtAdapter(ex, journal)

    # Wrap create_order to verify SentJournal ALREADY persisted 'intent' BEFORE wire send
    intent_seen_before_send: List[bool] = []
    orig_create = ex.create_order

    def _spy_create(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        cid = ad.client_id("cyc-t1", "BTC", "open-0")
        latest = journal.latest_by_id().get((venue_id, cid))
        intent_seen_before_send.append(latest is not None and latest.get("status") == "intent")
        return orig_create(*args, **kwargs)

    ex.create_order = _spy_create  # type: ignore[method-assign]

    # Inject timeout AFTER exchange accepts & fills the order
    ex.inject_timeout_after_accept()
    qty = 2.0 if venue_id == "okx" else 0.1
    ok, why, lk = vs.submit_idempotent(ad, journal, "cyc-t1", "BTC", "buy", qty, 65_500.0, reduce_only=False, leg="open-0")
    assert ok is False
    assert "submit_uncertain" in why
    assert lk is None
    assert intent_seen_before_send == [True]
    assert ex.create_order_calls == 1
    assert len(ex._trades) == 1

    # Immediate blind retry MUST be blocked (unknown_outcome_lookup_required)
    ok2, why2, _ = vs.submit_idempotent(ad, journal, "cyc-t1", "BTC", "buy", qty, 65_500.0, reduce_only=False, leg="open-0")
    assert ok2 is False and why2 == "unknown_outcome_lookup_required"
    assert ex.create_order_calls == 1

    # Simulate process restart: new adapter on same journal file MUST still refuse blind retry
    ad_restarted = cu.UniversalCcxtAdapter(ex, cu.UniversalSentJournal(jpath))
    cid = ad_restarted.client_id("cyc-t1", "BTC", "open-0")
    res_direct = ad_restarted.submit(cid, "BTC", "buy", qty, 65_500.0, reduce_only=False)
    assert res_direct.status == "rejected" and res_direct.detail == "unknown_outcome_lookup_required"
    assert ex.create_order_calls == 1

    # Reconcile unknown via lookup() -> discovers filled order and updates journal
    resolved = ad_restarted.reconcile_unknown()
    assert len(resolved) == 1
    assert resolved[0].status == "filled"
    assert resolved[0].filled_qty == pytest.approx(qty)
    assert resolved[0].avg_px is not None and resolved[0].avg_px > 65_000.0

    # Retrying after reconciliation is STILL blocked (`already_filled`) -> ZERO DOUBLE FILLS!
    ok3, why3, _ = vs.submit_idempotent(ad_restarted, cu.UniversalSentJournal(jpath), "cyc-t1", "BTC", "buy", qty, 65_500.0, reduce_only=False, leg="open-0")
    assert ok3 is False and why3 == "already_filled"
    assert ex.create_order_calls == 1
    assert len(ex._trades) == 1


def test_timeout_before_accept_and_lookup_fallback_without_fetch_order(tmp_path):
    """When fetchOrder is unsupported, lookup falls back cleanly to open/closed orders and trades."""
    ex = cu.FakeCcxtExchange("gate", has_overrides={"fetchOrder": False})
    journal = cu.UniversalSentJournal(tmp_path / "gate_fallback.jsonl")
    ad = cu.UniversalCcxtAdapter(ex, journal)

    # W2-01: only the fixture knows the timeout was before accept. The listing miss proves nothing.
    ex.inject_timeout_before_accept()
    ok, why, _ = ad.submit_order("cyc-g1", "ETH", "buy", 1.0, 3_250.0, reduce_only=False, leg="a")
    assert ok is False and "submit_uncertain" in why
    resolved = ad.reconcile_unknown()
    assert len(resolved) == 1 and resolved[0].status == "unknown"

    # Both reusing the ID and advancing to a new leg are blocked while the outcome is uncertain.
    ok_reuse, why_reuse, _ = ad.submit_order("cyc-g1", "ETH", "buy", 1.0, 3_250.0, reduce_only=False, leg="a")
    assert ok_reuse is False and why_reuse == "unknown_outcome_lookup_required"
    assert ad.submit_order("cyc-g1", "ETH", "buy", 1.0, 3_250.0, leg="b")[:2] == (
        False, "unknown_outcome_lookup_required",
    )

    # A separate journal exercises a timeout after accept and the closed-orders fallback.
    ad = cu.UniversalCcxtAdapter(ex, cu.UniversalSentJournal(tmp_path / "gate_accepted.jsonl"))
    ex.inject_timeout_after_accept()
    ok_b, why_b, _ = ad.submit_order("cyc-g1", "ETH", "buy", 1.0, 3_250.0, reduce_only=False, leg="b")
    assert ok_b is False and "submit_uncertain" in why_b
    resolved_b = ad.reconcile_unknown()
    assert len(resolved_b) == 1 and resolved_b[0].status == "filled" and resolved_b[0].filled_qty == pytest.approx(1.0)


def test_partial_fill_and_cancel_lifecycle(tmp_path):
    """Thin L2 depth produces a realistic partial fill resting as open until cancelled."""
    ex = cu.FakeCcxtExchange("bybit")
    ex.set_market_depth("BTC/USDT:USDT", level_qty=0.25)
    journal = cu.UniversalSentJournal(tmp_path / "bybit_partial.jsonl")
    ad = cu.UniversalCcxtAdapter(ex, journal)

    # Limit price crosses only top ask level (0.25 BTC), leaving 0.75 BTC resting open
    book = ad.fetch_l2_book("BTC")
    top_ask = book["best_ask"]
    ok, status, lk = ad.submit_order("cyc-pf", "BTC", "buy", 1.0, top_ask, reduce_only=False, leg="0")
    assert ok is True and status == "open" and lk is not None
    assert 0.0 < lk.filled_qty < 1.0
    assert len(ad.open_orders()) == 1

    assert ad.cancel(lk.client_id) is True
    assert len(ad.open_orders()) == 0
    assert len(ad.fills(0)) == 1


# ------------------------------------------------------------------------------------------------ 5. paper_only & zero withdrawal
def test_paper_only_enforcement_and_withdrawal_forbidden(tmp_path):
    real_ex = _NonSimulatedRealLikeExchange(permissions={"withdraw": False, "trade": True})
    journal = cu.UniversalSentJournal(tmp_path / "safety.jsonl")

    # Default paper_only=True refuses sending real orders
    ad_paper = cu.UniversalCcxtAdapter(real_ex, journal)
    assert ad_paper.paper_only is True and ad_paper.allow_live is False
    with pytest.raises(cu.PaperOnlyModeError):
        ad_paper.submit_order("cyc-live", "BTC", "buy", 0.01, 65_500.0)
    assert real_ex.create_order_calls == 0

    # paper_only=False without allow_live=True refused immediately
    with pytest.raises(cu.PaperOnlyModeError):
        cu.UniversalCcxtAdapter(real_ex, journal, paper_only=False, allow_live=False)

    # withdraw() and transfer() ALWAYS raise WithdrawalForbiddenError
    with pytest.raises(cu.WithdrawalForbiddenError):
        ad_paper.withdraw("USDT", 100.0, "0xdeadbeef")
    with pytest.raises(cu.WithdrawalForbiddenError):
        ad_paper.transfer("USDT", 100.0, "spot", "future")

    # Live mode without non-withdrawal confirmation refused
    real_no_perms = _NonSimulatedRealLikeExchange(permissions=None)
    with pytest.raises(cu.WithdrawalForbiddenError):
        cu.UniversalCcxtAdapter(real_no_perms, journal, paper_only=False, allow_live=True)

    # Live mode with withdrawal-ENABLED API key refused even if non_withdrawal_verified=True
    real_bad_key = _NonSimulatedRealLikeExchange(permissions={"enableWithdrawals": True, "trade": True})
    with pytest.raises(cu.WithdrawalForbiddenError):
        cu.UniversalCcxtAdapter(real_bad_key, journal, paper_only=False, allow_live=True, non_withdrawal_verified=True)

    # Live mode succeeds ONLY with paper_only=False + allow_live=True + verified withdraw=False
    ad_live = cu.UniversalCcxtAdapter(
        real_ex,
        journal,
        paper_only=False,
        allow_live=True,
        key_permission_checker=lambda ex: {"withdraw": False, "trade": True},
    )
    ok, st, lk = ad_live.submit_order("cyc-live-ok", "BTC", "buy", 0.01, 65_500.0)
    assert ok is True and st == "filled" and lk is not None and real_ex.create_order_calls == 1
    # Even in authorized live mode, withdraw() remains unconditionally forbidden
    with pytest.raises(cu.WithdrawalForbiddenError):
        ad_live.withdraw("USDT", 1.0, "0xdeadbeef")


# ------------------------------------------------------------------------------------------------ 6. VenueHealth & rate-limit isolation
def test_venue_health_halted_blocks_openings_but_permits_reductions_and_cancel(tmp_path):
    ex = cu.FakeCcxtExchange(
        "binance",
        positions={"BTC/USDT:USDT": {"signed_contracts": 0.5, "markPrice": 65_000.0}},
    )
    journal = cu.UniversalSentJournal(tmp_path / "health.jsonl")
    ad = cu.UniversalCcxtAdapter(ex, journal)

    # Rest one open order while UP so we can verify cancel() works while HALTED
    book = ad.fetch_l2_book("BTC")
    ok_rest, st_rest, lk_rest = ad.submit_order("cyc-rest", "BTC", "buy", 0.05, book["best_bid"] - 100.0, reduce_only=False)
    assert ok_rest is True and st_rest == "open" and lk_rest is not None

    # Transition to HALTED
    ad.set_health(vs.VenueHealth.HALTED, "manual_kill_switch")
    calls_before = ex.create_order_calls

    # New opening MUST be blocked
    ok_open, why_open, _ = ad.submit_order("cyc-blk", "BTC", "buy", 0.05, 65_500.0, reduce_only=False)
    assert ok_open is False and why_open == "openings_blocked_venue_halted"
    assert ex.create_order_calls == calls_before

    # Cancel MUST succeed while HALTED
    assert ad.cancel(lk_rest.client_id) is True

    # Reduction (reduce_only=True) MUST succeed while HALTED
    ok_red, st_red, lk_red = ad.submit_order("cyc-red", "BTC", "sell", 0.25, 64_500.0, reduce_only=True)
    assert ok_red is True and st_red == "filled" and lk_red is not None and lk_red.filled_qty == pytest.approx(0.25)

    # Stale book & crossed book automatically degrade health
    ex_stale = cu.FakeCcxtExchange("kraken")
    ad_stale = cu.UniversalCcxtAdapter(ex_stale, cu.UniversalSentJournal(tmp_path / "stale.jsonl"), max_book_age_ms=5_000, clock_fn=lambda: 1_760_000_000_000)
    ex_stale.set_book_age_offset_ms(12_000)
    snap = ad_stale.fetch_l2_book("BTC")
    assert snap["stale"] is True and ad_stale.health() == vs.VenueHealth.DEGRADED

    ex_cross = cu.FakeCcxtExchange("kucoin")
    ad_cross = cu.UniversalCcxtAdapter(ex_cross, cu.UniversalSentJournal(tmp_path / "cross.jsonl"))
    ex_cross.inject_crossed_book("ETH/USDT:USDT", True)
    snap_c = ad_cross.fetch_l2_book("ETH")
    assert snap_c["crossed"] is True and ad_cross.health() == vs.VenueHealth.DEGRADED


def test_rate_limit_isolation_and_cross_venue_fanout_flatten(tmp_path):
    now = [1_760_000_000_000]
    ex_a = cu.FakeCcxtExchange("gate", positions={"BTC/USDT:USDT": {"signed_contracts": 0.2, "markPrice": 65_000.0}}, clock_fn=lambda: now[0])
    ex_b = cu.FakeCcxtExchange("bybit", positions={"ETH/USDT:USDT": {"signed_contracts": -2.0, "markPrice": 3_200.0}}, clock_fn=lambda: now[0])
    ad_a = cu.UniversalCcxtAdapter(ex_a, cu.UniversalSentJournal(tmp_path / "a.jsonl"), clock_fn=lambda: now[0])
    ad_b = cu.UniversalCcxtAdapter(ex_b, cu.UniversalSentJournal(tmp_path / "b.jsonl"), clock_fn=lambda: now[0])

    # Trigger 429 on venue A -> degrades & throttles venue A openings ONLY
    ex_a.inject_rate_limit_429(retry_after_ms=2_000)
    ok_a, why_a, _ = ad_a.submit_order("cyc-429", "BTC", "buy", 0.05, 65_500.0, reduce_only=False)
    assert ok_a is False and "VenueRateLimitError" in why_a
    assert ad_a.health() == vs.VenueHealth.DEGRADED
    assert ad_a.rate_limiter.is_opening_throttled() is True

    # Venue B is completely unaffected (isolated health & rate limiter)
    assert ad_b.health() == vs.VenueHealth.UP
    assert ad_b.rate_limiter.is_opening_throttled() is False
    ok_b, st_b, _ = ad_b.submit_order("cyc-b-ok", "ETH", "buy", 0.5, 3_250.0, reduce_only=False)
    assert ok_b is True and st_b == "filled"

    # CrossVenueRiskBook fanout_flatten closes remaining positions across BOTH venues (even throttled/halted venue A!)
    res = vs.CrossVenueRiskBook.fanout_flatten([ad_a, ad_b], reason="global_emergency")
    assert res["gate"]["ok"] is True and res["gate"]["result"]["flattened"] is True
    assert res["bybit"]["ok"] is True and res["bybit"]["result"]["flattened"] is True
    assert ex_a.fetch_positions() == [] and ex_b.fetch_positions() == []


# ------------------------------------------------------------------------------------------------ 7. wallet aggregator (6 exchanges)
def test_multi_venue_wallet_aggregator_consolidates_six_exchanges_and_scrubs_secrets(tmp_path):
    secret_noise = {
        "apiKey": "FAKE_SHOULD_BE_SCRUBBED_KEY",
        "secret": "FAKE_SHOULD_BE_SCRUBBED_SECRET",
        "passphrase": "FAKE_PASSPHRASE",
        "privateKey": "0x" + "ab" * 32,
        "authToken": "tok_secret",
    }

    adapters = [
        cu.UniversalCcxtAdapter(
            cu.FakeCcxtExchange(
                "binance",
                balances={"USDT": {"free": 18_000.0, "used": 2_000.0, "total": 20_000.0}},
                positions={
                    "BTC/USDT:USDT": {"signed_contracts": 0.2, "markPrice": 65_000.0, "initialMargin": 2_000.0},   # +$13,000 BTC
                    "ETH/USDT:USDT": {"signed_contracts": -2.0, "markPrice": 3_200.0, "initialMargin": 640.0},    # -$6,400 ETH
                },
                sensitive_info_noise=secret_noise,
            ),
            cu.UniversalSentJournal(tmp_path / "w_binance.jsonl"),
        ),
        cu.UniversalCcxtAdapter(
            cu.FakeCcxtExchange(
                "hyperliquid",
                balances={
                    "USDC": {"free": 12_000.0, "used": 3_000.0, "total": 15_000.0},
                    # Unified account: perp equity field must NOT be double-counted on top of spot USDC!
                    "PERP_USDC": {"free": 12_000.0, "used": 3_000.0, "total": 15_000.0},
                },
                positions={
                    "BTC/USDC:USDC": {"signed_contracts": -0.2, "markPrice": 65_000.0, "initialMargin": 2_600.0},  # -$13,000 BTC (hedges Binance!)
                },
                unified_account_mode="unifiedAccount",
                sensitive_info_noise=secret_noise,
            ),
            cu.UniversalSentJournal(tmp_path / "w_hl.jsonl"),
        ),
        cu.UniversalCcxtAdapter(
            cu.FakeCcxtExchange(
                "okx",
                balances={"USDT": {"free": 9_000.0, "used": 1_000.0, "total": 10_000.0}},
                positions={
                    # OKX ctVal=0.01 -> 5000 contracts * 0.01 = 50 SOL * $160 = +$8,000 SOL
                    "SOL/USDT:USDT": {"signed_contracts": 5000.0, "markPrice": 160.0, "initialMargin": 800.0},
                },
                sensitive_info_noise=secret_noise,
            ),
            cu.UniversalSentJournal(tmp_path / "w_okx.jsonl"),
        ),
        cu.UniversalCcxtAdapter(
            cu.FakeCcxtExchange(
                "deribit",
                # Coin-margined: 0.2 BTC @ $65,000 = $13,000 equity
                balances={"BTC": {"free": 0.15, "used": 0.05, "total": 0.2}},
                positions={
                    "BTC/BTC:BTC": {"signed_contracts": -0.1, "markPrice": 65_000.0, "initialMargin": 0.05, "marginAsset": "BTC"},
                },
                sensitive_info_noise=secret_noise,
            ),
            cu.UniversalSentJournal(tmp_path / "w_deribit.jsonl"),
        ),
        cu.UniversalCcxtAdapter(
            cu.FakeCcxtExchange(
                "kraken",
                # USD + spot ETH: $5,000 USD + 1.0 ETH @ $3,200 = $8,200 equity
                balances={
                    "USD": {"free": 5_000.0, "used": 0.0, "total": 5_000.0},
                    "ETH": {"free": 1.0, "used": 0.0, "total": 1.0},
                },
                sensitive_info_noise=secret_noise,
            ),
            cu.UniversalSentJournal(tmp_path / "w_kraken.jsonl"),
        ),
        cu.UniversalCcxtAdapter(
            cu.FakeCcxtExchange(
                "coinbase",
                balances={"USDC": {"free": 3_800.0, "used": 0.0, "total": 3_800.0}},
                sensitive_info_noise=secret_noise,
            ),
            cu.UniversalSentJournal(tmp_path / "w_coinbase.jsonl"),
        ),
    ]

    agg = cu.MultiVenueWalletAggregator(max_venue_share=0.40, max_venue_margin_use=0.80)
    report = agg.aggregate_wallets(adapters)

    assert report["venue_count"] == 6
    assert report["errors"] == {}
    # Total equity = 20,000 (binance) + 15,000 (hl, NOT 30k!) + 10,000 (okx) + 13,000 (deribit) + 8,200 (kraken) + 3,800 (coinbase) = 70,000
    assert report["total_equity_usd"] == pytest.approx(70_000.0)
    assert report["per_venue"]["hyperliquid"]["equity_usd"] == pytest.approx(15_000.0)
    assert report["per_venue"]["deribit"]["equity_usd"] == pytest.approx(13_000.0)
    assert report["per_venue"]["kraken"]["equity_usd"] == pytest.approx(8_200.0)

    # Concentration shares sum to ~1.0 and max share is binance (20k / 70k = 0.2857)
    shares = report["venue_concentration_share"]
    assert sum(shares.values()) == pytest.approx(1.0, abs=0.002)
    assert shares["binance"] == pytest.approx(20_000.0 / 70_000.0, abs=1e-4)
    assert report["risk_summary"]["ok"] is True

    # Cross-venue net vs gross exposure:
    # W2-07: Deribit BTC collateral adds $13,000 and Kraken ETH spot adds $3,200.
    assert report["net_exposure_by_asset_usd"]["BTC"] == pytest.approx(6_500.0)
    assert report["gross_exposure_by_asset_usd"]["BTC"] == pytest.approx(45_500.0)
    assert report["net_exposure_by_asset_usd"]["ETH"] == pytest.approx(-3_200.0)
    assert report["net_exposure_by_asset_usd"]["SOL"] == pytest.approx(8_000.0)

    # Strict sensitive-field scrubbing across entire serialized payload
    dumped = json.dumps(report)
    for forbidden in ("FAKE_SHOULD_BE_SCRUBBED", "FAKE_PASSPHRASE", "tok_secret", "apiKey", "privateKey", "passphrase"):
        assert forbidden not in dumped

    # Fault isolation: one failing venue is reported in errors without aborting the other 5
    adapters[-1].exchange.inject_balance_error(RuntimeError("simulated_503"))
    degraded_report = agg.aggregate_wallets(adapters)
    assert degraded_report["venue_count"] == 5
    assert "coinbase" in degraded_report["errors"]
    assert degraded_report["total_equity_usd"] == pytest.approx(66_200.0)


# ------------------------------------------------------------------------------------------------ 8. AST / static security audit
def test_ast_static_security_audit_no_withdrawals_or_hardcoded_keys():
    """Static AST + regex verification of apex/desk/ccxt_universe.py safety boundaries."""
    src_path = Path(cu.__file__)
    source = src_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(src_path))

    # 1. Zero calls to `.withdraw(...)` or `.transfer(...)` anywhere in the module
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in ("withdraw", "transfer", "create_withdrawal"), (
                f"Forbidden call .{node.func.attr}() at line {node.lineno}"
            )

    # 2. Zero hardcoded API keys, private keys, or live auth credentials
    assert re.search(r"0x[0-9a-fA-F]{64}", source) is None, "Found 64-hex private-key-like literal"
    assert re.search(r"(?i)(api_key|api_secret|private_key)\s*=\s*['\"][A-Za-z0-9_\-]{16,}['\"]", source) is None
    assert "sk-" not in source

    # 3. Signature invariants: paper_only defaults True, allow_live defaults False, subclass of MultiVenueAdapter
    assert issubclass(cu.UniversalCcxtAdapter, vs.MultiVenueAdapter)
    sig = inspect.signature(cu.UniversalCcxtAdapter.__init__)
    assert sig.parameters["paper_only"].default is True
    assert sig.parameters["allow_live"].default is False
    assert sig.parameters["non_withdrawal_verified"].default is False
    assert cu.CCXT_QUIET == {"builderFee": False, "refSet": True}


# ------------------------------------------------------------------------------------------------ 9. all-verticals & go-live preflight
def test_all_verticals_classification_and_filtering_offline(monkeypatch):
    """Verify all 5 verticals (spot, perp, future, option, dex) across all 110 CCXT venues with zero network."""
    def _block_network(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("Network call attempted!")

    monkeypatch.setattr(socket, "create_connection", _block_network)
    monkeypatch.setattr(socket.socket, "connect", _block_network)

    venues = cu.discover_ccxt_venues()
    matrix = cu.vertical_matrix(venues)
    assert set(matrix.keys()) == set(cu.ALL_VERTICALS)
    assert matrix["spot"]["count"] >= 80
    assert matrix["perp"]["count"] >= 45
    assert matrix["future"]["count"] >= 15
    assert matrix["option"]["count"] >= 5
    assert matrix["dex"]["count"] >= 10

    # Alias 'swap' maps cleanly to 'perp'
    tier1_perps = cu.filter_venues_by_vertical(venues, "swap", tier_max=1, require_order_path=True, require_l2=True)
    assert "binance" in tier1_perps and "hyperliquid" in tier1_perps and "okx" in tier1_perps
    options_venues = cu.filter_venues_by_vertical(venues, "option", tier_max=1)
    assert "deribit" in options_venues and "okx" in options_venues
    dex_venues = cu.filter_venues_by_vertical(venues, "dex")
    assert "hyperliquid" in dex_venues and "dydx" in dex_venues and "paradex" in dex_venues

    with pytest.raises(ValueError):
        cu.filter_venues_by_vertical(venues, "invalid_vertical")


def test_cross_venue_funding_normalizer_honors_distinct_clocks(tmp_path):
    """GROUND_TRUTH §1.2: 1h HL vs 4h Kraken vs 8h Binance must annualize on each venue's own clock."""
    ex_hl = cu.FakeCcxtExchange("hyperliquid")
    ex_hl.set_funding_rate("BTC/USDC:USDC", 0.0001, interval_h=1)        # 0.0001 * 24 * 365 = 0.876 (87.6% APR)
    ex_bn = cu.FakeCcxtExchange("binance")
    ex_bn.set_funding_rate("BTC/USDT:USDT", 0.0002, interval_h=8)        # 0.0002 * 3 * 365 = 0.219 (21.9% APR)
    ex_kr = cu.FakeCcxtExchange("kraken")
    ex_kr.set_funding_rate("BTC/USD:USD", -0.00005, interval_h=4)        # -0.00005 * 6 * 365 = -0.1095 (-10.95% APR)

    adapters = [
        cu.UniversalCcxtAdapter(ex_hl, cu.UniversalSentJournal(tmp_path / "f_hl.jsonl")),
        cu.UniversalCcxtAdapter(ex_bn, cu.UniversalSentJournal(tmp_path / "f_bn.jsonl")),
        cu.UniversalCcxtAdapter(ex_kr, cu.UniversalSentJournal(tmp_path / "f_kr.jsonl")),
    ]
    scan = cu.scan_cross_venue_funding(adapters, "BTC", maker=False, hold_days=30.0)
    assert scan["errors"] == {}
    assert scan["per_venue"]["hyperliquid"]["annualised_apr"] == pytest.approx(vp.annualised(0.0001, 1), abs=1e-6)
    assert scan["per_venue"]["binance"]["annualised_apr"] == pytest.approx(vp.annualised(0.0002, 8), abs=1e-6)
    assert scan["per_venue"]["kraken"]["annualised_apr"] == pytest.approx(vp.annualised(-0.00005, 4), abs=1e-6)

    # Best carry pair: short Hyperliquid (highest APR even though raw 0.0001 < Binance raw 0.0002!), long Kraken
    best = scan["best_pair"]
    assert best is not None
    assert best["short_venue"] == "hyperliquid"
    assert best["long_venue"] == "kraken"
    expected_gross = vp.funding_gap(0.0001, 1, -0.00005, 4)
    assert best["gross_gap_apr"] == pytest.approx(expected_gross, abs=1e-6)
    assert best["net_gap_apr"] < best["gross_gap_apr"]


def test_cross_venue_l2_quote_scanner_vwap_and_stale_filtering(tmp_path):
    """Finite-depth L2 scanner excludes stale/crossed/HALTED venues and computes fee-adjusted VWAP edge."""
    ex_cheap = cu.FakeCcxtExchange("binance")
    ex_cheap.set_mid_price("BTC/USDT:USDT", 65_000.0)
    ex_rich = cu.FakeCcxtExchange("bybit")
    ex_rich.set_mid_price("BTC/USDT:USDT", 65_250.0)
    ex_stale = cu.FakeCcxtExchange("okx")
    ex_stale.set_mid_price("BTC/USDT:USDT", 64_000.0)   # tempting fake price, but STALE!
    ex_stale.set_book_age_offset_ms(60_000)
    ex_halted = cu.FakeCcxtExchange("gate")
    ex_halted.set_mid_price("BTC/USDT:USDT", 66_000.0)  # tempting fake price, but HALTED!

    ad_cheap = cu.UniversalCcxtAdapter(ex_cheap, cu.UniversalSentJournal(tmp_path / "q1.jsonl"))
    ad_rich = cu.UniversalCcxtAdapter(ex_rich, cu.UniversalSentJournal(tmp_path / "q2.jsonl"))
    ad_stale = cu.UniversalCcxtAdapter(ex_stale, cu.UniversalSentJournal(tmp_path / "q3.jsonl"), max_book_age_ms=10_000)
    ad_halted = cu.UniversalCcxtAdapter(ex_halted, cu.UniversalSentJournal(tmp_path / "q4.jsonl"))
    ad_halted.set_health(vs.VenueHealth.HALTED, "operator_halt")

    res = cu.scan_cross_venue_quotes([ad_cheap, ad_rich, ad_stale, ad_halted], "BTC", qty=1.0)
    assert "okx" in res["excluded"] and "stale" in res["excluded"]["okx"]
    assert "gate" in res["excluded"] and "halted" in res["excluded"]["gate"]
    assert res["best_buy_venue"] == "binance"
    assert res["best_sell_venue"] == "bybit"
    assert res["net_arb_spread_bp"] is not None and res["net_arb_spread_bp"] > 15.0
    # Verify effective prices include fees & spread (no mid fill)
    assert res["quotes"]["binance"]["effective_buy_px"] > 65_000.0
    assert res["quotes"]["bybit"]["effective_sell_px"] < 65_250.0


def test_live_readiness_preflight_gate_blocks_unsafe_and_passes_clean(tmp_path):
    """9-point read-only go-live preflight catches every safety blocker and passes only a clean venue."""
    # 1. Clean Binance venue with non-withdrawal + IP allow-list confirmed
    ex_ok = cu.FakeCcxtExchange("binance", api_key_permissions={"withdraw": False, "ip_restricted": True, "trade": True})
    ad_ok = cu.UniversalCcxtAdapter(ex_ok, cu.UniversalSentJournal(tmp_path / "pf_ok.jsonl"))
    rep_ok = cu.evaluate_live_readiness(ad_ok, probe_symbol="BTC")
    assert rep_ok.ready_for_live is True
    assert rep_ok.blockers == ()
    assert any("unverified" in w for w in rep_ok.warnings)  # Binance fees unverified surfaced loudly!

    # Strict verified-profile mode blocks until all profile fields verified
    rep_strict = cu.evaluate_live_readiness(ad_ok, probe_symbol="BTC", require_verified_profile=True)
    assert rep_strict.ready_for_live is False

    # 2. Withdrawal-enabled key -> HARD BLOCKER
    ex_wd = cu.FakeCcxtExchange("binance", api_key_permissions={"withdraw": True, "ip_restricted": True})
    ad_wd = cu.UniversalCcxtAdapter(ex_wd, cu.UniversalSentJournal(tmp_path / "pf_wd.jsonl"))
    rep_wd = cu.evaluate_live_readiness(ad_wd)
    assert rep_wd.ready_for_live is False
    assert any("non_withdrawal_key" in b for b in rep_wd.blockers)

    # 3. Missing IP allow-list on CEX -> HARD BLOCKER
    ex_noip = cu.FakeCcxtExchange("binance", api_key_permissions={"withdraw": False, "trade": True})
    ad_noip = cu.UniversalCcxtAdapter(ex_noip, cu.UniversalSentJournal(tmp_path / "pf_noip.jsonl"))
    rep_noip = cu.evaluate_live_readiness(ad_noip)
    assert rep_noip.ready_for_live is False
    assert any("ip_allowlist" in b for b in rep_noip.blockers)

    # 4. Pending unknown in SentJournal + HALTED + stale book -> multiple HARD BLOCKERS
    ex_dirty = cu.FakeCcxtExchange("okx", api_key_permissions={"withdraw": False, "ip_restricted": True})
    j_dirty = cu.UniversalSentJournal(tmp_path / "pf_dirty.jsonl")
    j_dirty.record_intent("okx", "apx1234567890", "BTC", "buy", 1.0, False)
    ad_dirty = cu.UniversalCcxtAdapter(ex_dirty, j_dirty)
    ad_dirty.set_health(vs.VenueHealth.HALTED, "maintenance")
    ex_dirty.set_book_age_offset_ms(20_000)
    rep_dirty = cu.evaluate_live_readiness(ad_dirty, max_clock_skew_ms=5_000)
    assert rep_dirty.ready_for_live is False
    assert any("sent_journal_clean" in b for b in rep_dirty.blockers)
    assert any("venue_health" in b for b in rep_dirty.blockers)
    assert any("l2_freshness_and_clock" in b for b in rep_dirty.blockers)

    # 5. Hyperliquid DEX: passes when CCXT_QUIET & non-custodial API wallet confirmed; blocks if builderFee tampered
    ex_hl = cu.FakeCcxtExchange("hyperliquid", api_key_permissions={"withdraw": False, "api_wallet": True, "full_custody": False})
    ad_hl = cu.UniversalCcxtAdapter(ex_hl, cu.UniversalSentJournal(tmp_path / "pf_hl.jsonl"))
    assert cu.evaluate_live_readiness(ad_hl).ready_for_live is True
    ex_hl.options["builderFee"] = True  # simulate external tampering
    rep_hl_bad = cu.evaluate_live_readiness(ad_hl)
    assert rep_hl_bad.ready_for_live is False
    assert any("hyperliquid_ccxt_quiet" in b for b in rep_hl_bad.blockers)


def test_all_five_verticals_wallet_and_exposure_consolidation(tmp_path):
    """Consolidate spot, perp, dated future, delta-adjusted option, and DEX perp exposures cleanly."""
    adapters = [
        # 1. Spot vertical (coinbase: 0.1 BTC spot @ $65k = $6,500 spot exposure + $3,500 USDC)
        cu.UniversalCcxtAdapter(
            cu.FakeCcxtExchange(
                "coinbase",
                include_all_verticals=True,
                balances={"USDC": {"free": 3_500.0, "used": 0.0, "total": 3_500.0}, "BTC": {"free": 0.1, "used": 0.0, "total": 0.1}},
            ),
            cu.UniversalSentJournal(tmp_path / "v_spot.jsonl"),
        ),
        # 2. Perp vertical (binance: +0.2 BTC perp = +$13,000)
        cu.UniversalCcxtAdapter(
            cu.FakeCcxtExchange(
                "binance",
                include_all_verticals=True,
                balances={"USDT": {"free": 10_000.0, "used": 1_300.0, "total": 11_300.0}},
                positions={"BTC/USDT:USDT": {"signed_contracts": 0.2, "markPrice": 65_000.0, "initialMargin": 1_300.0}},
            ),
            cu.UniversalSentJournal(tmp_path / "v_perp.jsonl"),
        ),
        # 3. Dated Future vertical (okx: -10 contracts * ctVal 0.01 = -0.1 BTC @ $66,100 = -$6,610)
        cu.UniversalCcxtAdapter(
            cu.FakeCcxtExchange(
                "okx",
                include_all_verticals=True,
                balances={"USDT": {"free": 10_000.0, "used": 661.0, "total": 10_661.0}},
                positions={"BTC/USDT:USDT-261225": {"signed_contracts": -10.0, "markPrice": 66_100.0, "initialMargin": 661.0}},
            ),
            cu.UniversalSentJournal(tmp_path / "v_fut.jsonl"),
        ),
        # 4. Option vertical (deribit: long 0.2 BTC call with delta=+0.5 -> +$6,500 delta-adjusted notional)
        cu.UniversalCcxtAdapter(
            cu.FakeCcxtExchange(
                "deribit",
                include_all_verticals=True,
                balances={"BTC": {"free": 0.2, "used": 0.05, "total": 0.25}},
                positions={"BTC/BTC:BTC-261225-70000-C": {"signed_contracts": 0.2, "markPrice": 65_000.0, "delta": 0.5, "initialMargin": 0.02, "marginAsset": "BTC"}},
            ),
            cu.UniversalSentJournal(tmp_path / "v_opt.jsonl"),
        ),
        # 5. DEX vertical (hyperliquid: -0.15 BTC perp = -$9,750)
        cu.UniversalCcxtAdapter(
            cu.FakeCcxtExchange(
                "hyperliquid",
                include_all_verticals=True,
                balances={"USDC": {"free": 9_000.0, "used": 1_000.0, "total": 10_000.0}},
                positions={"BTC/USDC:USDC": {"signed_contracts": -0.15, "markPrice": 65_000.0, "initialMargin": 1_000.0}},
            ),
            cu.UniversalSentJournal(tmp_path / "v_dex.jsonl"),
        ),
    ]

    agg = cu.MultiVenueWalletAggregator(max_venue_share=0.50, max_venue_margin_use=0.80)
    rep = agg.aggregate_wallets(adapters)

    assert rep["venue_count"] == 5 and rep["errors"] == {}
    ev = rep["exposure_by_vertical_usd"]
    assert set(ev.keys()) == {"spot", "perp", "future", "option", "dex"}
    # Spot/collateral non-stable balances = $6,500 Coinbase (0.1 BTC) + $16,250 Deribit (0.25 BTC coin-margined collateral) = $22,750
    assert ev["spot"]["net_usd"] == pytest.approx(22_750.0)
    assert rep["per_venue"]["coinbase"]["vertical_exposure_usd"]["spot"]["net"] == pytest.approx(6_500.0)
    assert rep["per_venue"]["deribit"]["vertical_exposure_usd"]["spot"]["net"] == pytest.approx(16_250.0)
    assert ev["perp"]["net_usd"] == pytest.approx(13_000.0)
    assert ev["future"]["net_usd"] == pytest.approx(-6_610.0)
    assert ev["option"]["net_usd"] == pytest.approx(6_500.0)
    assert ev["dex"]["net_usd"] == pytest.approx(-9_750.0)
    # W2-07: $3,140 of net BTC derivative exposure plus $22,750 of BTC spot inventory.
    assert rep["net_exposure_by_asset_usd"]["BTC"] == pytest.approx(25_890.0)

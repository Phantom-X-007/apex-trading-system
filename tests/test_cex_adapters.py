"""Offline deterministic tests for Multi-Venue CEX OMS Adapters (Binance, Bybit, OKX, Deribit).

Covers:
1. Profile-driven client order ID alphabet and max-length compliance across all 4 venues.
2. Durable pre-send SentJournal persistence + timeout-after-accept reconciliation with ZERO double fills.
3. open_only IOC resend refusal on Binance and OKX (contrasted with FakeCexTransport double-fill realism,
   Bybit forever deduplication, and Deribit label non-uniqueness).
4. Tick/lot Decimal quantization, OKX ctVal conversion, Deribit inverse coin-margined accounting,
   non-mid spread/fee execution realism, min-notional checks, partial fills, and 429/10028 rate-limit handling.
5. VenueHealth.HALTED and DEGRADED blocking openings while ALWAYS permitting reduce-only and cancel orders.
6. MultiVenueDeskRouter CrossVenueRiskBook aggregation + fault-tolerant halt_all() and flatten_all() fan-out
   continuing across all healthy venues (including Hyperliquid/Intafaced stubs) when one venue raises.
7. paper_only=True safety lock rejecting non-fake transports unless explicit allow_live=True is passed.
8. AST static safety audit ensuring zero live HTTP/socket/signing/key/URL code in apex/desk/cex_adapters.py.
"""
from __future__ import annotations

import ast
import inspect
from pathlib import Path
import re
from typing import Any, Dict, List

import pytest

from apex import venue_profiles as vp
from apex.desk import cex_adapters as ca
from apex.desk import venue_spine as vs


FOUR_VENUES = ("binance", "bybit", "okx", "deribit")
FACTORIES = {
    "binance": ca.make_binance_adapter,
    "bybit": ca.make_bybit_adapter,
    "okx": ca.make_okx_adapter,
    "deribit": ca.make_deribit_adapter,
}


# ------------------------------------------------------------------------------------------------ 1. Cloid compliance


@pytest.mark.parametrize("venue", FOUR_VENUES)
def test_cloid_alphabet_and_max_length_compliance(tmp_path, venue):
    journal = vs.SentJournal(tmp_path / f"{venue}_sent.jsonl")
    adapter = FACTORIES[venue](journal=journal)
    prof = vp.profile(venue)

    assert adapter.profile == prof
    assert adapter.venue_name == venue

    seen = set()
    for cycle in ("cyc-20261122-00", "cyc-20261122-08", "flatten-1"):
        for coin in ("BTC", "ETH", "SOL"):
            for leg in ("", "0", "r1", "close_final"):
                cid = adapter.client_id(cycle, coin, leg)
                assert len(cid) <= prof.cloid_max_len
                assert re.fullmatch(prof.cloid_alphabet, cid), (venue, cid)
                adapter.validate_client_id(cid)
                seen.add(cid)
    assert len(seen) == 3 * 3 * 4

    # Oversized ID rejected by validate_client_id and submit
    too_long = "a" * (prof.cloid_max_len + 1)
    with pytest.raises(ValueError, match="violates profile alphabet"):
        adapter.validate_client_id(too_long)
    with pytest.raises(ValueError, match="violates profile alphabet"):
        adapter.submit(too_long, "BTC", "buy", 0.01, 105_000.0, reduce_only=False)

    # Illegal characters rejected
    with pytest.raises(ValueError, match="violates profile alphabet"):
        adapter.validate_client_id("bad id with spaces!")


def test_okx_rejects_hyperliquid_hex_and_hyphenated_cloids(tmp_path):
    journal = vs.SentJournal(tmp_path / "okx_sent.jsonl")
    okx = ca.make_okx_adapter(journal=journal)

    hl_cid = vs.encode_client_id("hyperliquid", "c1", "BTC", "0")
    bn_cid = vs.encode_client_id("binance", "c1", "BTC", "0")
    okx_cid = okx.client_id("c1", "BTC", "0")

    assert len(hl_cid) == 34 and len(bn_cid) == 36
    assert len(okx_cid) == 32 and okx_cid.isalnum()

    with pytest.raises(ValueError):
        okx.validate_client_id(hl_cid)
    with pytest.raises(ValueError):
        okx.validate_client_id(bn_cid)
    with pytest.raises(ValueError):
        okx.validate_client_id("apx-abc123")


# ------------------------------------------------------------------------------------------------ 2. Pre-send journal & timeout-after-accept


@pytest.mark.parametrize("venue", FOUR_VENUES)
def test_presend_journal_and_timeout_after_accept_zero_double_fills(tmp_path, venue):
    journal = vs.SentJournal(tmp_path / f"{venue}_sent.jsonl")
    seen_intent_before_transport: List[str] = []

    def assert_intent_already_on_disk(v: str, cid: str) -> None:
        latest = journal.latest_by_id().get((v, cid))
        assert latest is not None, "SentJournal intent MUST be persisted BEFORE transport call"
        assert latest["status"] == "intent"
        seen_intent_before_transport.append(cid)

    transport = ca.FakeCexTransport(venue_name=venue, on_before_submit=assert_intent_already_on_disk)
    adapter = FACTORIES[venue](journal=journal, transport=transport)

    # Inject timeout-after-accept: exchange fills the order, then raises TransportTimeoutError
    transport.inject_timeout_after_accept(1)
    ok, status, lk = vs.submit_idempotent(adapter, journal, "cyc-t1", "BTC", "buy", 0.05, 105_000.0, reduce_only=False)
    assert ok is False
    assert status == "submit_uncertain_TransportTimeoutError"
    assert lk is None
    assert len(seen_intent_before_transport) == 1
    assert transport.execution_count() == 1  # Exchange actually filled it once!

    cid = adapter.client_id("cyc-t1", "BTC", "")
    assert journal.latest_by_id()[(venue, cid)]["status"] == "unknown"

    # Blind resend with SAME client_id via submit_idempotent MUST be refused
    ok2, status2, _ = vs.submit_idempotent(adapter, journal, "cyc-t1", "BTC", "buy", 0.05, 105_000.0, reduce_only=False)
    assert ok2 is False and status2 == "unknown_outcome_lookup_required"
    assert transport.execution_count() == 1

    # Direct adapter.submit() with SAME client_id MUST also be refused without overwriting 'unknown'
    direct_res = adapter.submit(cid, "BTC", "buy", 0.05, 105_000.0, reduce_only=False)
    assert direct_res.status == "rejected"
    assert "unknown_outcome_lookup_required" in direct_res.detail
    assert journal.latest_by_id()[(venue, cid)]["status"] == "unknown"
    assert transport.execution_count() == 1

    # Naive new-leg retry on SAME coin before reconciliation MUST also be refused!
    ok3, status3, _ = adapter.submit_order("cyc-t1", "BTC", "buy", 0.05, 105_000.0, reduce_only=False, leg="retry1")
    assert ok3 is False and "pending_unknown_coin_lookup_required" in status3
    assert transport.execution_count() == 1

    # Now reconcile via lookup(): discovers the exchange fill cleanly
    resolved = adapter.reconcile_unknown()
    assert len(resolved) == 1
    assert resolved[0].client_id == cid
    assert resolved[0].status == "filled"
    assert resolved[0].filled_qty > 0
    assert journal.pending_unknown(venue) == []
    assert journal.latest_by_id()[(venue, cid)]["status"] == "filled"

    # Re-attempting after reconciliation MUST remain blocked -> ZERO double fills
    ok4, status4, _ = adapter.submit_order("cyc-t1", "BTC", "buy", 0.05, 105_000.0, reduce_only=False)
    assert ok4 is False and "already_filled" in status4
    assert transport.execution_count() == 1
    assert transport.execution_count(cid) == 1


def test_crash_after_intent_and_torn_tail_recovery(tmp_path):
    journal_path = tmp_path / "binance_crash.jsonl"
    journal = vs.SentJournal(journal_path)
    transport = ca.FakeCexTransport("binance")
    adapter = ca.make_binance_adapter(journal=journal, transport=transport)

    # Simulate crash immediately after record_intent + a torn partial outcome line (no newline)
    cid = adapter.client_id("cyc-crash", "ETH", "0")
    journal.record_intent("binance", cid, "ETH", "buy", 1.0, reduce_only=False)
    with open(journal_path, "ab") as fh:
        fh.write(b'{"venue":"binance","client_id":"' + cid.encode("ascii") + b'","status":"fil')  # torn tail!

    # Torn line ignored; latest status remains 'intent' -> direct submit MUST refuse
    res = adapter.submit(cid, "ETH", "buy", 1.0, 3_600.0, reduce_only=False)
    assert res.status == "rejected" and "unknown_outcome_lookup_required" in res.detail
    assert transport.execution_count() == 0

    # Reconcile discovers order never reached exchange ('not_found')
    resolved = adapter.reconcile_unknown()
    assert len(resolved) == 1 and resolved[0].status == "not_found"
    assert journal.pending_unknown("binance") == []

    # Old client_id stays retired on open_only venue, while a fresh leg succeeds cleanly
    ok_old, why_old, _ = adapter.submit_order("cyc-crash", "ETH", "buy", 1.0, 3_600.0, reduce_only=False, leg="0")
    assert ok_old is False and "open_only_ioc_resend_blocked" in why_old

    ok_new, st_new, lk_new = adapter.submit_order("cyc-crash", "ETH", "buy", 1.0, 3_600.0, reduce_only=False, leg="1")
    assert ok_new is True and st_new == "filled" and lk_new is not None and lk_new.filled_qty == pytest.approx(1.0)
    assert transport.execution_count() == 1


# ------------------------------------------------------------------------------------------------ 3. open_only IOC resend refusal


@pytest.mark.parametrize("venue", ("binance", "okx"))
def test_open_only_ioc_resend_refusal_on_binance_and_okx(tmp_path, venue):
    # First prove that FakeCexTransport faithfully models the real Binance/OKX V02 hazard:
    # resending a filled IOC cloid directly to the raw transport WOULD double-fill!
    raw_transport = ca.FakeCexTransport(venue_name=venue)
    assert raw_transport.cloid_mode == "open_only"
    raw_cid = vs.encode_client_id(venue, "raw-1", "ETH", "0")
    r1 = raw_transport.submit(raw_cid, "ETH", "buy", 1.0, 3_600.0, reduce_only=False, tif="IOC")
    r2 = raw_transport.submit(raw_cid, "ETH", "buy", 1.0, 3_600.0, reduce_only=False, tif="IOC")
    assert r1.status == "filled" and r2.status == "filled"
    assert raw_transport.execution_count(raw_cid) == 2  # Raw open_only venue double-filled!

    # Now prove ProfiledCexAdapter + SentJournal blocks every blind IOC resend on Binance & OKX
    journal = vs.SentJournal(tmp_path / f"{venue}_ioc.jsonl")
    transport = ca.FakeCexTransport(venue_name=venue)
    adapter = FACTORIES[venue](journal=journal, transport=transport)

    # (a) Filled IOC cannot be resent
    ok1, st1, lk1 = adapter.submit_order("cyc-ioc-1", "ETH", "buy", 1.0, 3_600.0, reduce_only=False, tif="IOC")
    assert ok1 is True and st1 == "filled" and lk1 is not None
    ok2, st2, _ = adapter.submit_order("cyc-ioc-1", "ETH", "buy", 1.0, 3_600.0, reduce_only=False, tif="IOC")
    assert ok2 is False and st2.startswith("open_only_ioc_resend_blocked:")
    assert transport.execution_count() == 1

    # (b) Cancelled (unmatched) IOC also cannot reuse the same cloid blindly
    ok3, st3, _ = adapter.submit_order("cyc-ioc-2", "ETH", "buy", 1.0, 3_000.0, reduce_only=False, tif="IOC")
    assert ok3 is False and st3 == "cancelled"
    ok4, st4, _ = adapter.submit_order("cyc-ioc-2", "ETH", "buy", 1.0, 3_600.0, reduce_only=False, tif="IOC")
    assert ok4 is False and st4.startswith("open_only_ioc_resend_blocked:")
    assert transport.execution_count() == 1

    # (c) Open GTC resting order deduplicates on open_only transport if duplicated at exchange layer
    gtc_cid = vs.encode_client_id(venue, "gtc-1", "ETH", "0")
    g1 = raw_transport.submit(gtc_cid, "ETH", "buy", 1.0, 3_000.0, reduce_only=False, tif="GTC")
    g2 = raw_transport.submit(gtc_cid, "ETH", "buy", 1.0, 3_000.0, reduce_only=False, tif="GTC")
    assert g1.status == "open" and g2.status == "rejected" and g2.detail == "duplicate_client_id_open"


def test_bybit_forever_and_deribit_none_cloid_semantics(tmp_path):
    # Bybit transport uses forever/account deduplication
    bybit_t = ca.FakeCexTransport("bybit")
    assert bybit_t.cloid_mode == "forever"
    bcid = vs.encode_client_id("bybit", "b1", "BTC", "0")
    b1 = bybit_t.submit(bcid, "BTC", "buy", 0.01, 105_000.0, reduce_only=False, tif="IOC")
    b2 = bybit_t.submit(bcid, "BTC", "buy", 0.01, 105_000.0, reduce_only=False, tif="IOC")
    assert b1.status == "filled" and b2.status == "rejected" and b2.detail == "duplicate_client_id_forever"
    assert bybit_t.execution_count(bcid) == 1

    # Deribit transport has NO label deduplication ('none') -> adapter SentJournal is the sole guard!
    deribit_raw = ca.FakeCexTransport("deribit")
    assert deribit_raw.cloid_mode == "none"
    dcid = vs.encode_client_id("deribit", "d1", "BTC", "0")
    d1 = deribit_raw.submit(dcid, "BTC", "buy", 0.01, 105_000.0, reduce_only=False, tif="IOC")
    d2 = deribit_raw.submit(dcid, "BTC", "buy", 0.01, 105_000.0, reduce_only=False, tif="IOC")
    assert d1.status == "filled" and d2.status == "filled" and deribit_raw.execution_count(dcid) == 2

    # Behind ProfiledCexAdapter, Deribit double-fill is completely prevented
    journal = vs.SentJournal(tmp_path / "deribit_sent.jsonl")
    deribit_ad = ca.make_deribit_adapter(journal=journal)
    ok1, st1, _ = deribit_ad.submit_order("d1", "BTC", "buy", 0.01, 105_000.0, reduce_only=False)
    ok2, st2, _ = deribit_ad.submit_order("d1", "BTC", "buy", 0.01, 105_000.0, reduce_only=False)
    assert ok1 is True and st1 == "filled"
    assert ok2 is False and st2 == "already_filled"
    assert deribit_ad.transport.execution_count() == 1


# ------------------------------------------------------------------------------------------------ 4. Execution realism & rate limits


def test_execution_realism_rounding_min_notional_partial_fills_and_margin_models(tmp_path):
    # Binance: exact lot rounding, non-mid spread + fee, min-notional rejection, partial IOC fill
    bn_j = vs.SentJournal(tmp_path / "bn.jsonl")
    bn_t = ca.FakeCexTransport("binance", initial_equity_usd=50_000.0)
    bn = ca.make_binance_adapter(journal=bn_j, transport=bn_t)

    # Below $10 min notional rejected
    ok_small, st_small, lk_small = bn.submit_order("c-small", "ETH", "buy", 0.001, 3_600.0, reduce_only=False)
    assert ok_small is False and st_small == "rejected" and lk_small is not None and "below_min_notional" in lk_small.detail

    # Partial IOC fill + lot-size quantization (1.23456 * 0.5 -> quantized to 0.001 step = 0.617 ETH)
    bn_t.set_partial_fill_ratio("ETH", 0.5)
    ok_p, st_p, lk_p = bn.submit_order("c-part", "ETH", "buy", 1.23456, 3_600.0, reduce_only=False)
    assert ok_p is True and st_p == "filled" and lk_p is not None
    assert lk_p.filled_qty == pytest.approx(0.617)
    assert lk_p.avg_px is not None and lk_p.avg_px > bn_t.mid_px("ETH")  # No fills at mid!
    assert "partial_fill_ioc" in lk_p.detail
    fills = bn.fills(0)
    assert len(fills) == 1
    expected_fee = lk_p.filled_qty * lk_p.avg_px * (vp.profile("binance").taker_bp / 10_000.0)
    assert fills[0]["fee"] == pytest.approx(expected_fee)

    # OKX: contract_ctVal sizing (BTC ctVal=0.01, lot_size=0.01 -> 0.0001 BTC step)
    okx_j = vs.SentJournal(tmp_path / "okx.jsonl")
    okx = ca.make_okx_adapter(journal=okx_j)
    ok_o, st_o, lk_o = okx.submit_order("c-okx", "BTC", "buy", 0.01239, 105_000.0, reduce_only=False)
    assert ok_o is True and st_o == "filled" and lk_o is not None
    assert lk_o.filled_qty == pytest.approx(0.0123)  # quantized down to 1.23 contracts * 0.01 BTC/contract
    assert okx.fills(0)[0]["contracts"] == pytest.approx(1.23)

    # Deribit: inverse USD coin-margined PnL and $10 contract quantization
    dr_j = vs.SentJournal(tmp_path / "dr.jsonl")
    dr_t = ca.FakeCexTransport("deribit", initial_equity_usd=100_000.0)
    dr = ca.make_deribit_adapter(journal=dr_j, transport=dr_t)
    btc_before = dr_t.collateral_coin["BTC"]
    ok_d, st_d, lk_d = dr.submit_order("c-dr-open", "BTC", "buy", 0.10004, 105_000.0, reduce_only=False)
    assert ok_d is True and st_d == "filled" and lk_d is not None
    assert dr.fills(0)[0]["notional_usd"] == pytest.approx(10_000.0)  # $10,004 quantized down to $10 step = $10,000
    assert dr.fills(0)[0]["fee_currency"] == "BTC"

    # Price rallies 25% -> closing long earns positive BTC coin-margined PnL!
    dr_t.set_mid_px("BTC", 125_000.0)
    pos_btc = dr_t.positions()["BTC"]
    ok_close, st_close, _ = dr.submit_order("c-dr-close", "BTC", "sell", pos_btc, 120_000.0, reduce_only=True)
    assert ok_close is True and st_close == "filled"
    assert dr_t.positions() == {}
    assert dr_t.collateral_coin["BTC"] > btc_before  # Realized coin profit > taker fees


def test_rate_limit_429_simulation_and_deribit_10028_degradation(tmp_path):
    # Bybit 10006 rate-limit injection leaves unknown outcome and degrades health
    by_j = vs.SentJournal(tmp_path / "bybit_rl.jsonl")
    by_t = ca.FakeCexTransport("bybit")
    by = ca.make_bybit_adapter(journal=by_j, transport=by_t)
    by_t.inject_rate_limit(1, status_code=429, venue_code="10006")
    ok, st, _ = by.submit_order("c-rl-1", "BTC", "buy", 0.01, 105_000.0, reduce_only=False)
    assert ok is False and st == "submit_uncertain_RateLimitError"
    assert by.health() == vs.VenueHealth.DEGRADED  # Auto-degraded on critical code 10006

    # Deribit 10028 terminates session and auto-degrades health
    dr_j = vs.SentJournal(tmp_path / "deribit_rl.jsonl")
    dr_t = ca.FakeCexTransport("deribit")
    dr = ca.make_deribit_adapter(journal=dr_j, transport=dr_t)
    dr_t.inject_rate_limit(1, status_code=429, venue_code="10028", session_terminated=True)
    ok_d, st_d, _ = dr.submit_order("c-dr-rl", "BTC", "buy", 0.01, 105_000.0, reduce_only=False)
    assert ok_d is False and st_d == "submit_uncertain_RateLimitError"
    assert dr_t.session_terminated is True
    assert dr.health() == vs.VenueHealth.DEGRADED

    # Budget exhaustion: opening hits 80% reserve cap while reduce-only still gets reserved headroom
    bn_j = vs.SentJournal(tmp_path / "bn_budget.jsonl")
    tight_rl = ca.RateLimitSpec(max_weight=10, weight_window_ms=60_000, max_orders=5, order_window_ms=10_000, reserve_ratio=0.20)
    bn_t = ca.FakeCexTransport("binance", rate_limit_spec=tight_rl)
    bn = ca.make_binance_adapter(journal=bn_j, transport=bn_t)
    # 4 openings consume 4/5 orders (80% non-reserved limit)
    for i in range(4):
        ok_i, st_i, _ = bn.submit_order(f"c-open-{i}", "ETH", "buy", 0.1, 3_600.0, reduce_only=False)
        assert ok_i is True and st_i == "filled"
    # 5th opening is throttled (429) to protect reserve headroom
    ok_5, st_5, _ = bn.submit_order("c-open-4", "ETH", "buy", 0.1, 3_600.0, reduce_only=False)
    assert ok_5 is False and st_5 == "submit_uncertain_RateLimitError"
    # Reduce-only close uses the 20% reserved slot and SUCCEEDS!
    ok_red, st_red, _ = bn.submit_order("c-red-0", "ETH", "sell", 0.1, 3_400.0, reduce_only=True)
    assert ok_red is True and st_red == "filled"


# ------------------------------------------------------------------------------------------------ 5. VenueHealth gating


@pytest.mark.parametrize("venue", FOUR_VENUES)
@pytest.mark.parametrize("bad_health", (vs.VenueHealth.HALTED, vs.VenueHealth.DEGRADED))
def test_venue_health_blocks_openings_but_allows_reductions_and_cancels(tmp_path, venue, bad_health):
    journal = vs.SentJournal(tmp_path / f"{venue}_{bad_health.value}.jsonl")
    adapter = FACTORIES[venue](journal=journal)

    # Open a position and place a resting GTC order while UP
    ok_open, _, _ = adapter.submit_order("c-init", "BTC", "buy", 0.05, 105_000.0, reduce_only=False)
    assert ok_open is True
    ok_gtc, st_gtc, lk_gtc = adapter.submit_order("c-rest", "BTC", "buy", 0.01, 80_000.0, reduce_only=False, tif="GTC")
    assert ok_gtc is True and st_gtc == "open" and lk_gtc is not None
    assert len(adapter.open_orders()) == 1

    # Transition to HALTED or DEGRADED
    adapter.set_health(bad_health, reason="test_gate")
    fills_before = adapter.transport.execution_count()

    # Opening order MUST be blocked (via both submit_order and submit_idempotent and direct submit)
    ok_blk1, why_blk1, _ = adapter.submit_order("c-blk1", "BTC", "buy", 0.02, 105_000.0, reduce_only=False)
    assert ok_blk1 is False and why_blk1 == f"openings_blocked_venue_{bad_health.value}"
    ok_blk2, why_blk2, _ = vs.submit_idempotent(adapter, journal, "c-blk2", "BTC", "buy", 0.02, 105_000.0, reduce_only=False)
    assert ok_blk2 is False and why_blk2 == f"openings_blocked_venue_{bad_health.value}"
    assert adapter.transport.execution_count() == fills_before

    # Cancel MUST still succeed
    assert adapter.cancel(lk_gtc.client_id) is True
    assert adapter.open_orders() == []

    # Reduce-only close MUST still succeed
    ok_red, st_red, lk_red = adapter.submit_order("c-red", "BTC", "sell", 0.02, 95_000.0, reduce_only=True)
    assert ok_red is True and st_red == "filled" and lk_red is not None and lk_red.filled_qty > 0


# ------------------------------------------------------------------------------------------------ 6. MultiVenueDeskRouter fan-out


class _ExternalVenueStub(vs.MultiVenueAdapter):
    """Minimal MultiVenueAdapter stub representing Hyperliquid or Intafaced alongside CEX adapters."""

    def __init__(self, venue_name: str, equity_usd: float = 50_000.0, pos_btc_usd: float = 0.0, fail_flatten: bool = False):
        self.venue_name = venue_name
        self.equity_usd = equity_usd
        self.pos_btc_usd = pos_btc_usd
        self.fail_flatten = fail_flatten
        self._health = vs.VenueHealth.UP
        self.halted = False
        self.flattened = False

    def instrument(self, symbol: str) -> vs.InstrumentSpec:
        return vs.InstrumentSpec(self.venue_name, symbol, 0.1, 0.001, 10.0, margin_currency="USDC")

    def lookup(self, client_id: str) -> vs.OrderLookup:
        return vs.OrderLookup(client_id=client_id, status="not_found")

    def open_orders(self) -> List[Dict[str, Any]]:
        return []

    def fills(self, since_ms: int) -> List[Dict[str, Any]]:
        return []

    def cancel(self, client_id: str) -> bool:
        return True

    def health(self) -> vs.VenueHealth:
        return self._health

    def submit(self, client_id: str, coin: str, side: str, qty: float, limit_px: float, reduce_only: bool) -> vs.OrderLookup:
        return vs.OrderLookup(client_id=client_id, status="filled", filled_qty=qty, avg_px=limit_px)

    def halt(self, reason: str) -> Dict[str, Any]:
        if self.fail_flatten:
            raise ConnectionError(f"{self.venue_name}: simulated halt outage")
        self._health = vs.VenueHealth.HALTED
        self.halted = True
        return {"venue": self.venue_name, "halted": True, "reason": reason}

    def flatten(self, reason: str) -> Dict[str, Any]:
        if self.fail_flatten:
            raise ConnectionError(f"{self.venue_name}: simulated flatten outage")
        self._health = vs.VenueHealth.HALTED
        self.pos_btc_usd = 0.0
        self.flattened = True
        return {"venue": self.venue_name, "status": "flattened", "flattened": True, "reason": reason}

    def snapshot(self) -> vs.VenueSnapshot:
        return vs.VenueSnapshot(
            venue=self.venue_name,
            equity_usd=self.equity_usd,
            margin_used_usd=abs(self.pos_btc_usd) / 10.0,
            positions_usd={"BTC": self.pos_btc_usd} if abs(self.pos_btc_usd) > 0 else {},
            health=self._health,
        )


def test_router_cross_venue_risk_and_fault_tolerant_flatten_all(tmp_path):
    shared_j = vs.SentJournal(tmp_path / "desk_sent.jsonl")
    hl = _ExternalVenueStub("hyperliquid", equity_usd=50_000.0, pos_btc_usd=20_000.0)
    intafaced = _ExternalVenueStub("intafaced", equity_usd=50_000.0, pos_btc_usd=-10_000.0)
    bn = ca.make_binance_adapter(journal=shared_j, transport=ca.FakeCexTransport("binance", initial_equity_usd=50_000.0))
    by = ca.make_bybit_adapter(journal=shared_j, transport=ca.FakeCexTransport("bybit", initial_equity_usd=50_000.0))
    okx = ca.make_okx_adapter(journal=shared_j, transport=ca.FakeCexTransport("okx", initial_equity_usd=50_000.0))
    dr = ca.make_deribit_adapter(journal=shared_j, transport=ca.FakeCexTransport("deribit", initial_equity_usd=50_000.0))

    router = ca.MultiVenueDeskRouter(
        adapters=[hl, intafaced, bn, by, okx, dr],
        risk_book=vs.CrossVenueRiskBook(max_venue_share=0.70, max_venue_margin_use=0.80),
        shared_journal=shared_j,
    )
    assert set(router.venues()) == {"hyperliquid", "intafaced", "binance", "bybit", "okx", "deribit"}

    # Open hedged positions across all 4 CEX venues
    assert router.route_order("binance", "r1", "BTC", "sell", 0.10, 95_000.0, reduce_only=False)[0] is True
    assert router.route_order("bybit", "r1", "BTC", "buy", 0.05, 105_000.0, reduce_only=False)[0] is True
    assert router.route_order("okx", "r1", "BTC", "sell", 0.05, 95_000.0, reduce_only=False)[0] is True
    assert router.route_order("deribit", "r1", "BTC", "buy", 0.05, 105_000.0, reduce_only=False)[0] is True
    # Also place a resting GTC order on Binance to confirm flatten cancels open orders
    assert router.route_order("binance", "r1-gtc", "ETH", "buy", 1.0, 2_500.0, reduce_only=False, tif="GTC")[0] is True
    assert len(bn.open_orders()) == 1

    # CrossVenueRiskBook summarizes all 6 venues independently
    summary = router.risk_summary()
    assert summary["ok"] is True
    assert set(summary["per_venue"]) == {"hyperliquid", "intafaced", "binance", "bybit", "okx", "deribit"}
    assert summary["gross_by_asset_usd"]["BTC"] > 50_000.0

    # Inject a hard outage on OKX so its flatten() raises ConnectionError
    okx.transport.inject_disconnect(True)

    res = router.flatten_all("global_kill_test")
    # OKX failure is reported cleanly
    assert res["okx"]["ok"] is False
    assert "ConnectionError" in res["okx"]["error"]

    # EVERY OTHER VENUE MUST STILL HAVE FLATTENED COMPLETELY!
    for healthy in ("hyperliquid", "intafaced", "binance", "bybit", "deribit"):
        assert res[healthy]["ok"] is True, (healthy, res[healthy])
        assert res[healthy]["result"]["flattened"] is True, (healthy, res[healthy])

    assert hl.flattened is True and intafaced.flattened is True
    assert bn.transport.positions() == {} and bn.open_orders() == []
    assert by.transport.positions() == {}
    assert dr.transport.positions() == {}
    assert bn.health() == vs.VenueHealth.HALTED
    assert by.health() == vs.VenueHealth.HALTED
    assert dr.health() == vs.VenueHealth.HALTED

    # Router is now halted: new openings blocked everywhere
    ok_after, why_after, _ = router.route_order("binance", "r2", "BTC", "buy", 0.01, 105_000.0, reduce_only=False)
    assert ok_after is False and why_after == "openings_blocked_router_halted"


def test_router_halt_all_fault_isolation(tmp_path):
    shared_j = vs.SentJournal(tmp_path / "halt_sent.jsonl")
    broken_hl = _ExternalVenueStub("hyperliquid", fail_flatten=True)
    bn = ca.make_binance_adapter(journal=shared_j)
    dr = ca.make_deribit_adapter(journal=shared_j)
    router = ca.MultiVenueDeskRouter([broken_hl, bn, dr], shared_journal=shared_j)

    res = router.halt_all("operator_emergency")
    assert res["hyperliquid"]["ok"] is False and "ConnectionError" in res["hyperliquid"]["error"]
    assert res["binance"]["ok"] is True and bn.health() == vs.VenueHealth.HALTED
    assert res["deribit"]["ok"] is True and dr.health() == vs.VenueHealth.HALTED


# ------------------------------------------------------------------------------------------------ 7. paper_only safety lock


class _DummyNonFakeTransport:
    """Offline mock standing in for a non-fake live transport (makes zero network calls)."""

    is_fake = False

    def instrument(self, symbol: str) -> vs.InstrumentSpec:
        return vs.InstrumentSpec("binance", symbol, 0.1, 0.001, 10.0, margin_currency="USDT")

    def lookup(self, client_id: str) -> vs.OrderLookup:
        return vs.OrderLookup(client_id=client_id, status="not_found")

    def open_orders(self) -> List[Dict[str, Any]]:
        return []

    def fills(self, since_ms: int) -> List[Dict[str, Any]]:
        return []

    def cancel(self, client_id: str) -> bool:
        return True

    def submit(self, client_id: str, coin: str, side: str, qty: float, limit_px: float, reduce_only: bool) -> vs.OrderLookup:
        return vs.OrderLookup(client_id=client_id, status="filled", filled_qty=qty, avg_px=limit_px)


@pytest.mark.parametrize("venue", FOUR_VENUES)
def test_paper_only_safety_lock_refuses_non_fake_transport_by_default(tmp_path, venue):
    journal = vs.SentJournal(tmp_path / f"{venue}_lock.jsonl")

    # Default factory adapter is paper_only=True, allow_live=False
    default_ad = FACTORIES[venue](journal=journal)
    assert default_ad.paper_only is True
    assert default_ad.allow_live is False
    assert isinstance(default_ad.transport, ca.FakeCexTransport)

    non_fake = _DummyNonFakeTransport()

    # Default flags -> REFUSED
    with pytest.raises(ca.PaperOnlyViolationError):
        FACTORIES[venue](journal=journal, transport=non_fake)

    # Even paper_only=False without explicit allow_live=True -> REFUSED
    with pytest.raises(ca.PaperOnlyViolationError):
        FACTORIES[venue](journal=journal, transport=non_fake, paper_only=False)

    # Explicit allow_live=True unlocks custom transport
    unlocked = FACTORIES[venue](journal=journal, transport=non_fake, allow_live=True)
    assert unlocked.allow_live is True and unlocked.paper_only is False
    assert unlocked.transport is non_fake


# ------------------------------------------------------------------------------------------------ 8. AST static safety audit


def test_ast_static_safety_zero_live_http_signing_keys_or_urls():
    src_path = Path(inspect.getfile(ca))
    source = src_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(src_path))

    forbidden_modules = {
        "requests",
        "urllib",
        "urllib3",
        "http",
        "httpx",
        "aiohttp",
        "socket",
        "ssl",
        "websockets",
        "websocket",
        "ccxt",
        "hmac",
        "cryptography",
        "eth_account",
        "nacl",
        "ecdsa",
        "subprocess",
        "os",
    }

    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported.add(node.module.split(".")[0])

    overlap = imported & forbidden_modules
    assert not overlap, f"cex_adapters.py must not import network/signing/os modules: {sorted(overlap)}"

    # Inspect every string literal and raw source for live URLs, live hosts, or key/secret handling
    forbidden_substrings = (
        "http://",
        "https://",
        "ws://",
        "wss://",
        "fapi.binance.com",
        "api.binance.com",
        "testnet.binancefuture.com",
        "api.bybit.com",
        "api-testnet.bybit.com",
        "www.okx.com",
        "www.deribit.com",
        "test.deribit.com",
        "api.hyperliquid.xyz",
        "api_secret",
        "private_key",
        "passphrase",
        "mnemonic",
        "seed_phrase",
        "getenv",
        "environ",
    )

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            low = node.value.lower()
            for bad in forbidden_substrings:
                assert bad not in low, f"forbidden string {bad!r} found in AST literal of cex_adapters.py"

    low_src = source.lower()
    for bad in forbidden_substrings:
        assert bad not in low_src, f"forbidden token {bad!r} found in cex_adapters.py source"

    # Confirm venue_profiles order_path remains ORDER_NONE for all 4 CEX venues
    for v in FOUR_VENUES:
        assert vp.profile(v).order_path == vp.ORDER_NONE

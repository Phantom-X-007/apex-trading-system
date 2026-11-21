"""Regression tests for OMS & execution hardening:
- OMS M1: Executioner stale-mid cutoff (apex/desk/execution.py)
- DST-6: clock-skew-safe batch expiresAfter (apex/desk/execution.py)
- OMS M4: OrderGate rolling per-minute order-rate breaker (apex/live/order_gate.py)
"""
from __future__ import annotations

from types import SimpleNamespace

import pandas as pd
import pytest

from apex.desk import execution as E
from apex.desk.execution import Executioner, Fill, Order, Venue, is_venue_skip
from apex.desk.risk import RiskDecision
from apex.live import order_gate as og
from tests.test_batch_orders import Info, cid, legs3, ok_answer, real_exchange


NOW = pd.Timestamp("2026-11-21 01:00:00")


# ------------------------------------------------------------------------------------------------ OMS M1
class SlowVenue(Venue):
    name = "slow"

    def __init__(self, fail_refresh: bool = False, drop_coin: str = ""):
        self.t = 0.0
        self.read_at = 0.0
        self.ages = []
        self.submitted = []
        self._m = None
        self.refreshes = 0
        self.fail_refresh = fail_refresh
        self.drop_coin = drop_coin

    def account(self):
        return 10_000.0, {}

    def mids(self):
        if self._m is None:
            if self.fail_refresh and self.refreshes > 0:
                raise ConnectionError("allMids down")
            price = 100.0 + self.refreshes
            self._m = {f"C{i}": price for i in range(10) if f"C{i}" != self.drop_coin or self.refreshes == 0}
            self.read_at = self.t
        return self._m

    def refresh(self):
        self.refreshes += 1
        self._m = None

    def tradable(self):
        return {f"C{i}" for i in range(10)}

    def submit(self, o: Order) -> Fill:
        self.ages.append(self.t - self.read_at)
        self.submitted.append(o)
        self.t += 4.0
        return Fill(o.coin, True, o.qty, o.mid)


def test_m1_refreshes_mid_when_older_than_max_mid_age_s():
    v = SlowVenue()
    d = RiskDecision(True, {f"C{i}": 0.05 for i in range(10)}, cycle_id="c1")
    out = Executioner(v, band=0.0, min_notional=1.0, max_mid_age_s=10.0, clock=lambda: v.t).execute(d, 10_000.0, {}, v.mids())
    assert out["failed"] == 0
    assert len(v.ages) == 10 and max(v.ages) <= 10.0, v.ages
    assert v.refreshes >= 3
    # Orders after a refresh carry the refreshed mid, not the stale plan mid
    assert v.submitted[-1].mid > 100.0


def test_m1_skips_opening_without_fresh_quote_but_never_blocks_reduction(tmp_path):
    """When refresh fails after max_mid_age_s, opening orders skip cleanly (and release gate quota),
    while reduce_only orders still go at the old mid."""
    v = SlowVenue(fail_refresh=True)
    # C0 reduces an existing position (goes first, t=0->4); C1 opens (t=4->8); C2 opens (t=8->12);
    # C3 (reduce? no, reductions sort first!). Put 3 reductions then 2 openings so refresh hits at order 4 (opening)
    # and also verify a late reduction after staleness still goes.
    pos = {"C0": 5.0, "C1": 5.0, "C2": 5.0, "C3": 5.0}
    targets = {"C0": 0.0, "C1": 0.0, "C2": 0.0, "C3": 0.0, "C4": 0.05}
    d = RiskDecision(True, targets, cycle_id="c2")
    gate = og.OrderGate(tmp_path, NOW, 0.40, 10_000.0, 0.03)
    out = Executioner(v, band=0.0, min_notional=1.0, gate=gate, max_mid_age_s=10.0, clock=lambda: v.t).execute(d, 10_000.0, pos, v.mids())
    # C0 (t=0), C1 (t=4), C2 (t=8), C3 (t=12 -> stale! refresh fails, but reduce_only MUST still submit!)
    # C4 (t=16 -> stale! refresh fails, opening MUST be skipped as venue_skip, NOT submitted!)
    submitted_coins = [o.coin for o in v.submitted]
    assert "C3" in submitted_coins, "stale refresh must never block a reduce_only order"
    assert "C4" not in submitted_coins, "stale refresh must skip an opening order"
    assert "C4" in out["skipped"] and E.VENUE_SKIP in out["skipped"]["C4"]
    assert out["failed"] == 0
    assert gate.sent_today() == 4  # C4's reservation was released


def test_m1_off_by_default_preserves_legacy_behavior(monkeypatch):
    monkeypatch.delenv("APEX_MID_MAX_AGE_S", raising=False)
    v = SlowVenue()
    d = RiskDecision(True, {f"C{i}": 0.05 for i in range(5)}, cycle_id="c3")
    Executioner(v, band=0.0, min_notional=1.0, clock=lambda: v.t).execute(d, 10_000.0, {}, v.mids())
    assert v.refreshes == 0


# ------------------------------------------------------------------------------------------------ DST-6
def test_dst6_batch_request_bumps_expires_by_clamped_positive_clock_offset():
    ex, _, _ = real_exchange([])
    req_pos = E.batch_request(ex, legs3(), clock_offset_ms=20_000)
    assert req_pos["expiresAfter"] == req_pos["nonce"] + int(E.BATCH_EXPIRES_S * 1000) + 20_000
    req_neg = E.batch_request(ex, legs3(), clock_offset_ms=-15_000)
    assert req_neg["expiresAfter"] == req_neg["nonce"] + int(E.BATCH_EXPIRES_S * 1000)
    req_huge = E.batch_request(ex, legs3(), clock_offset_ms=999_999)
    assert req_huge["expiresAfter"] == req_huge["nonce"] + int(E.BATCH_EXPIRES_S * 1000) + E.MAX_CLOCK_OFFSET_MS


def test_dst6_send_batch_learns_clock_offset_on_action_expired_and_succeeds_next():
    """DST-6: when local clock lags exchange by 20 s, first batch gets 'Action expired.', proves
    expiry immediately on the exchange's clock (no 18 s sleep), caches the offset, and the second
    batch signs expiresAfter ahead of exchange time and fills."""
    skew_ms = 20_000
    ex, addr, sent = real_exchange([
        {"status": "err", "response": "Action expired."},
        ok_answer([
            {"filled": {"totalSz": "0.001", "avgPx": "76000", "oid": 1}},
            {"filled": {"totalSz": "0.5", "avgPx": "3000", "oid": 2}},
            {"filled": {"totalSz": "2.0", "avgPx": "150", "oid": 3}},
        ]),
    ])
    E._CLOCK_OFFSET_CACHE.clear()
    waits = []
    local_ms = lambda: int(sent[0]["nonce"]) if sent else 1_700_000_000_000
    info = Info(clock=lambda: local_ms() + skew_ms)

    out1 = E.send_batch(ex, legs3(), lambda: None, info, addr, sleep=waits.append, clock_ms=local_ms)
    assert [r.state for r in out1] == [E.LEG_UNSENT] * 3
    assert not waits, f"exchange already past dead_at, should not sleep locally: {waits}"

    out2 = E.send_batch(ex, legs3(), lambda: None, info, addr, sleep=waits.append, clock_ms=local_ms)
    assert [r.state for r in out2] == [E.LEG_FILLED] * 3
    assert sent[1]["expiresAfter"] >= sent[1]["nonce"] + int(E.BATCH_EXPIRES_S * 1000) + skew_ms


# ------------------------------------------------------------------------------------------------ OMS M4
def test_m4_rolling_minute_cap_blocks_runaway_repeated_cycles(tmp_path):
    coins = [f"C{i}" for i in range(100)]
    d = SimpleNamespace(targets={c: 0.01 for c in coins}, cycle_id="x")
    passed = 0
    blocked_reasons = []
    for k in range(6):
        g = og.OrderGate(tmp_path, NOW + pd.Timedelta(seconds=5 * k), 0.40, 10_000.0, 0.03)
        orders = [Order(c, 1, 0.5, False, 1.0, f"0x{k:02d}{i:030d}") for i, c in enumerate(coins)]
        ok, blk, _ = g.check(orders, d, 10_000.0, {})
        passed += len(ok)
        blocked_reasons.extend(blk.values())
    assert passed <= og.MAX_ORDERS_MINUTE, passed
    assert passed == og.MAX_ORDERS_MINUTE
    assert any("minute" in r for r in blocked_reasons)


def test_m4_minute_window_recovers_after_60_seconds(tmp_path):
    coins = [f"C{i}" for i in range(100)]
    d = SimpleNamespace(targets={c: 0.01 for c in coins}, cycle_id="x")
    for k in range(2):
        g = og.OrderGate(tmp_path, NOW + pd.Timedelta(seconds=5 * k), 0.40, 10_000.0, 0.03)
        orders = [Order(c, 1, 0.5, False, 1.0, f"0x{k:02d}{i:030d}") for i, c in enumerate(coins)]
        assert len(g.check(orders, d, 10_000.0, {})[0]) == 100

    # At t+66s both previous cycles are older than 60 s -> fresh minute budget
    g3 = og.OrderGate(tmp_path, NOW + pd.Timedelta(seconds=66), 0.40, 10_000.0, 0.03)
    orders3 = [Order(c, 1, 0.5, False, 1.0, f"0x99{i:030d}") for i, c in enumerate(coins)]
    assert len(g3.check(orders3, d, 10_000.0, {})[0]) == 100


def test_m4_reductions_are_never_blocked_by_minute_cap(tmp_path):
    coins = [f"C{i}" for i in range(100)]
    d = SimpleNamespace(targets={c: 0.01 for c in coins}, cycle_id="x")
    for k in range(2):
        g = og.OrderGate(tmp_path, NOW + pd.Timedelta(seconds=5 * k), 0.40, 10_000.0, 0.03)
        orders = [Order(c, 1, 0.5, False, 1.0, f"0x{k:02d}{i:030d}") for i, c in enumerate(coins)]
        g.check(orders, d, 10_000.0, {})

    # Minute cap is full (200/200), yet a reduce_only order MUST pass
    g_red = og.OrderGate(tmp_path, NOW + pd.Timedelta(seconds=15), 0.40, 10_000.0, 0.03)
    red_order = Order("BTC", -1, 1.0, True, 100.0, cid(999))
    ok, blk, _ = g_red.check([red_order], SimpleNamespace(targets={}, cycle_id="r"), 10_000.0, {"BTC": 1.0})
    assert ok == [red_order] and not blk


def test_m4_release_returns_minute_quota_on_venue_skip(tmp_path):
    g = og.OrderGate(tmp_path, NOW, 0.40, 10_000.0, 0.03, max_orders_minute=10)
    d = SimpleNamespace(targets={f"C{i}": 0.01 for i in range(10)}, cycle_id="x")
    orders = [Order(f"C{i}", 1, 0.5, False, 1.0, f"0x01{i:030d}") for i in range(10)]
    ok, _, _ = g.check(orders, d, 10_000.0, {})
    assert len(ok) == 10
    g.release(4)  # 4 orders skipped by venue at submit

    g2 = og.OrderGate(tmp_path, NOW + pd.Timedelta(seconds=5), 0.40, 10_000.0, 0.03, max_orders_minute=10)
    orders2 = [Order(f"C{i}", 1, 0.5, False, 1.0, f"0x02{i:030d}") for i in range(4)]
    ok2, blk2, _ = g2.check(orders2, d, 10_000.0, {})
    assert len(ok2) == 4 and not blk2

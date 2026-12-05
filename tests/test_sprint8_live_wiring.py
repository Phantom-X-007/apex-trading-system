"""Sprint 8 final live-path guardrail wiring tests (offline, fakes only, no network).

Covers EVERY Sprint 8 guardrail in BOTH states:
  - Switched OFF: every switch False preserves the pre-audit behavior bit-for-bit (each test pins the state it tests; since the owner's
    launch sign-off of 2026-12-01 the file ships 19 of 21 ON, STAGGER_FULL_PASS and TESTNET_HALT_PER_ORDER OFF).
  - Switched ON: every single guardrail fires cleanly on synthetic scenarios, edge cases, and failure paths:
      * Mainnet: E09 (adjust_risk_for_transfers), E17 + L3 + V03 (foreign_fills_watermark + fail-closed + skew),
                 OMS M2 (margin includes order), OMS M7 (sub-$10 rounded opening -> VENUE_SKIP),
                 E10 (foreign-fill HALT only_reduce pass + host-staggered full-pass minute)
      * Testnet: DST-1 (save_owned retry on own-coin lag only), OMS M2 (_geared_submit + _submit_batch),
                 OMS M6 (prune accounted_fill_ids < at_ms), OMS L2 (HALT per order in single + batch)
      * hl_core_exec: DST-4 (cycle_id suffix on closed cloids, base kept for crash-restart),
                      DST-5 (newline-guarded journal/fills append + tolerant testnet_health read),
                      OMS M5 (due exits on turnover hold), OMS L1 (flatten without HYPE price),
                      OMS L7 (tripped risk.json.bak is sticky)
      * stack_exec: B6 (enforce_carry_net_caps), B8 (stepped_reentry_weights)
      * hl_shadow: S10 (filter_canonical_spot_pairs), fsutil.replace_retry in save_targets
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
import requests

from apex import fsutil
from apex.desk.execution import (
    BATCH_FILE,
    MARGIN_SKIP,
    VENUE_SKIP,
    Fill,
    Order,
    PaperVenue,
    _cloid,
    is_venue_skip,
)
from apex.desk.risk import RiskLimits
from apex.fund import hl_shadow as hs
from apex.live import hl_core_exec as hx
from apex.live import inflight
from apex.live import mainnet as M
from apex.live import oms_switches as sw
from apex.live import stack_exec as se
from apex.live import stack_testnet as tn
from tests.test_mainnet import ADDR, FakeEx, Resp, fake_post
from tests.test_mainnet_e2e import env_ok, ready, world  # noqa: F401  (world fixture)
from tests.test_order_recovery_controls import build as build_recovery
from tests.test_stack_exec import _no_venue_meta  # noqa: F401  (autouse fixture)

NOW = pd.Timestamp("2026-11-21 10:00:00")


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    from apex import hl_status
    monkeypatch.setattr(hl_status, "popup", lambda *a, **k: {})
    monkeypatch.setenv("APEX_RATELIMIT", "off")


def _ms(t: pd.Timestamp) -> int:
    t = t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")
    return int(t.timestamp() * 1000)


# ------------------------------------------------------------------------------------------------ 0. The owner's launch posture
LAUNCH_OFF = {"STAGGER_FULL_PASS", "TESTNET_HALT_PER_ORDER"}       # owner sign-off 2026-12-01: every other switch ships ON


def test_all_sprint8_switches_ship_in_the_owners_launch_posture():
    switches = [
        "FRESH_MID",
        "EXIT_BAND",
        "FUNDING_STOP_BY_LEVERAGE",
        "TRANSFER_ADJUST",
        "FOREIGN_WATERMARK",
        "MARGIN_INCLUDE_ORDER",
        "SUBMIN_VENUE_SKIP",
        "FOREIGN_HALT_REDUCE",
        "STAGGER_FULL_PASS",
        "OWNED_RETRY",
        "PRUNE_ACCOUNTED_FILLS",
        "TESTNET_HALT_PER_ORDER",
        "CYCLE_ID_SUFFIX",
        "TURNOVER_ALLOW_EXITS",
        "FLATTEN_WITHOUT_HYPE",
        "BAK_TRIP_STICKY",
        "CARRY_NET_CAPS",
        "STEPPED_REENTRY",
        "CANONICAL_SPOT_ONLY",
    ]
    for name in switches:
        assert getattr(sw, name) is (name not in LAUNCH_OFF), f"{name} must ship {'OFF' if name in LAUNCH_OFF else 'ON'}"
    names = [n for n, v in vars(sw).items() if n.isupper() and type(v) is bool]
    assert len(names) == 21 and {n for n in names if not getattr(sw, n)} == LAUNCH_OFF      # the whole file, not only sprint 8's
    assert sw.TRANSFER_ADJUST or not sw.DAY_STOP_ACROSS_GAP      # the gap rule needs transfers adjusted (review of #122)


# ------------------------------------------------------------------------------------------------ 1. Mainnet E09: transfer-adjusted risk
def _world_with_ledger(world, transfers):
    base_post = world.post

    def post(url, json=None, timeout=None):
        if json and json.get("type") == "userNonFundingLedgerUpdates":
            return Resp(list(transfers))
        return base_post(url, json=json, timeout=timeout)

    return post


def _arm_utc_world():
    """Replace world fixture's naive 'now' string with a real UTC ISO timestamp (as arm() writes)."""
    M._save(M.ARMED, {"at": (pd.Timestamp.now(tz="UTC") - pd.Timedelta(minutes=5)).isoformat(), "host": M.host_id()})


@pytest.mark.parametrize("enabled", [False, True])
def test_e09_withdrawal_does_not_trigger_false_flatten_when_enabled(world, monkeypatch, enabled):
    ready(world, monkeypatch)
    _arm_utc_world()
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    monkeypatch.setattr(hx, "CONFIRM_S", 0)
    monkeypatch.setattr(sw, "TRANSFER_ADJUST", enabled)

    # First pass opens the book at $5,000 equity and writes risk.json peak=5000, day_start=5000.
    post = _world_with_ledger(world, [])
    first = M.one_pass(env=env_ok(), post=post)
    assert first["status"] == "traded" and world.pos

    # Owner withdraws $1,000 -> account drops $5,000 -> $4,000 (20% drop > 10% DD and 3% day stop).
    world.equity = 4000.0
    t_withdraw = _ms(pd.Timestamp.now(tz="UTC") + pd.Timedelta(seconds=10))
    transfers = [{"time": t_withdraw, "hash": "0xwd1", "delta": {"type": "withdraw", "usdc": "1000"}}]
    out = M.one_pass(env=env_ok(), post=_world_with_ledger(world, transfers), limits_only=True)

    if enabled:
        assert out["status"] == "watched", out
        assert world.pos, "positions must stay open after an owner withdrawal"
        assert not M.risk_tripped()
        risk = M._load(M.RISK)
        assert risk["peak"] == pytest.approx(4000.0)
        assert risk["day_start"] == pytest.approx(4000.0)
        assert risk["real"]["peak"] == pytest.approx(4000.0)
        assert risk["real"]["day_start"] == pytest.approx(4000.0)
        assert out.get("transfer_adjust_usd") == pytest.approx(-1000.0)
    else:
        assert out["status"] == "flattened", out
        assert world.pos == {}
        assert M.risk_tripped()


def test_e09_deposit_cannot_mask_real_trading_loss_and_clamps_capped_peak(world, monkeypatch):
    ready(world, monkeypatch)
    _arm_utc_world()
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    monkeypatch.setattr(hx, "CONFIRM_S", 0)
    monkeypatch.setattr(sw, "TRANSFER_ADJUST", True)

    M.one_pass(env=env_ok(), post=_world_with_ledger(world, []))
    assert world.pos

    # Account loses $250 trading ($5000 -> $4750, -5% > 3% day limit) AND owner deposits $1000 -> $5750 real equity.
    # Without transfer adjustment, $5750 > $5000 would hide the loss. With E09, real.peak & real.day_start move to $6000,
    # so $5750 / $6000 = -4.17% still trips the 3% day stop on real equity (while capped peak stays clamped to cap $5000).
    world.equity = 5750.0
    t_dep = _ms(pd.Timestamp.now(tz="UTC") + pd.Timedelta(seconds=10))
    transfers = [{"time": t_dep, "hash": "0xdep1", "delta": {"type": "deposit", "usdc": "1000"}}]
    out = M.one_pass(env=env_ok(), post=_world_with_ledger(world, transfers), limits_only=True)
    assert out["status"] == "flattened", out
    assert "day loss" in M.risk_tripped()
    risk = M._load(M.RISK)
    assert risk["peak"] <= 5000.0 + 1e-6


def test_e09_never_clears_sticky_tripped(world, monkeypatch):
    ready(world, monkeypatch)
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    monkeypatch.setattr(sw, "TRANSFER_ADJUST", True)
    M._save(M.RISK, {"peak": 5000.0, "day": str(NOW.date()), "day_start": 5000.0, "tripped": "drawdown 11.0%"})
    t_dep = _ms(pd.Timestamp.now(tz="UTC") + pd.Timedelta(seconds=10))
    transfers = [{"time": t_dep, "hash": "0xdep2", "delta": {"type": "deposit", "usdc": "2000"}}]
    M._adjust_risk_for_transfers(SimpleNamespace(non_funding_ledger=lambda since: transfers), M.config(), pd.Timestamp.now(tz="UTC").tz_localize(None))
    assert M._load(M.RISK).get("tripped") == "drawdown 11.0%"


# ------------------------------------------------------------------------------------------------ 2. Mainnet E17 + L3 + V03: foreign_fills_watermark
@pytest.mark.parametrize("enabled", [False, True])
def test_e17_catches_foreign_fill_across_long_outage(tmp_path, monkeypatch, enabled):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APEX_HOST_ID", "pc-host")
    monkeypatch.setattr(M, "_alert", lambda msg, nid=None: True)
    monkeypatch.setattr(sw, "FOREIGN_WATERMARK", enabled)

    t0 = pd.Timestamp("2026-11-25 01:00")
    M._save(M.ARMED, {"at": (t0 - pd.Timedelta(days=1)).tz_localize("UTC").isoformat(), "host": "pc-host"})
    M.STATE.mkdir(parents=True, exist_ok=True)
    M.SENT.write_text(json.dumps({"since": _ms(t0 - pd.Timedelta(days=1))}) + "\n")

    other = M.order_cloid("x", host="machine-b")
    fills = [{"cloid": other, "time": _ms(t0 + pd.Timedelta(minutes=10)), "coin": "SOL", "tid": 1}]
    venue = SimpleNamespace(recent_fills=lambda since: [f for f in fills if f["time"] >= since])

    # Clean pass at 01:00 writes last_ok_ms when enabled.
    assert M._foreign_fills(SimpleNamespace(recent_fills=lambda since: []), t0) == []
    # 7-hour outage (> 6h FILLS_LOOKBACK_H): pass resumes at 08:00.
    got = M._foreign_fills(venue, t0 + pd.Timedelta(hours=7))
    if enabled:
        assert got == [other]
        assert M.HALT.exists()
        assert M._load(M.FOREIGN_CHECK).get("last_ok_ms") == _ms(t0)
    else:
        assert got == []
        assert not M.HALT.exists()


@pytest.mark.parametrize("enabled", [False, True])
def test_e17_fails_closed_limits_only_when_fills_unreadable(world, monkeypatch, enabled):
    ready(world, monkeypatch)
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    monkeypatch.setattr(sw, "FOREIGN_WATERMARK", enabled)

    base_post = world.post

    def broken_fills(url, json=None, timeout=None):
        if json and json.get("type") == "userFillsByTime":
            raise requests.ConnectionError("fills endpoint down")
        return base_post(url, json=json, timeout=timeout)

    out = M.one_pass(env=env_ok(), post=broken_fills, limits_only=False)
    if enabled:
        assert out["full"] is False
        assert out.get("foreign_check_failed") is True
        assert world.pos == {}, "must not open new positions when fills are unreadable"
    else:
        assert out["full"] is True
        assert world.pos, "default OFF keeps legacy fail-open behavior"


def test_e17_composes_with_l3_clock_skew_and_v03_key_guard(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APEX_HOST_ID", "pc-host")
    monkeypatch.setattr(M, "_alert", lambda msg, nid=None: True)
    monkeypatch.setattr(sw, "FOREIGN_WATERMARK", True)

    t0 = pd.Timestamp("2026-11-25 01:00")
    armed_ms = _ms(t0)
    M._save(M.ARMED, {"at": t0.tz_localize("UTC").isoformat(), "host": "pc-host"})
    M.STATE.mkdir(parents=True, exist_ok=True)
    M.SENT.write_text(json.dumps({"since": armed_ms - 3_600_000}) + "\n")
    Path("state/fund").mkdir(parents=True, exist_ok=True)
    Path("state/fund/health.json").write_text(json.dumps({"clock": {"skew_s": 60.0, "at": t0.isoformat()}}))

    # OMS L3: foreign fill 30 s before PC's armed timestamp is caught when skew is 60 s.
    other = "0x" + "f" * 32
    v1 = SimpleNamespace(recent_fills=lambda since: [f for f in [{"cloid": other, "time": armed_ms - 30_000, "coin": "BTC"}] if f["time"] >= since])
    assert M._foreign_fills(v1, t0 + pd.Timedelta(minutes=10)) == [other]

    # V03 KEY_GUARD: missing-cloid fill flagged, liquidation exempted, MANUAL exempts hand fill.
    M.HALT.unlink(missing_ok=True)
    M.KEY_GUARD.write_text("on")
    liq = {"cloid": None, "tid": 8, "time": armed_ms + 1_000, "coin": "SOL", "liquidation": {"method": "market"}}
    assert M._foreign_fills(SimpleNamespace(recent_fills=lambda since: [liq]), t0 + pd.Timedelta(minutes=11)) == []
    bare = {"cloid": None, "tid": 9, "time": armed_ms + 2_000, "coin": "SOL"}
    assert M._foreign_fills(SimpleNamespace(recent_fills=lambda since: [bare]), t0 + pd.Timedelta(minutes=12)) == ["no-id:9"]
    assert M.HALT.exists()


# ------------------------------------------------------------------------------------------------ 3. Mainnet OMS M2 & M7
@pytest.mark.parametrize("enabled", [False, True])
def test_mainnet_m2_margin_includes_order_own_margin(tmp_path, monkeypatch, enabled):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APEX_HOST_ID", "test-host")
    monkeypatch.setattr(M, "_alert", lambda msg, nid=None: True)
    monkeypatch.setattr(M, "sent_price", lambda ex, sym, mid, side, slippage=None: mid)
    monkeypatch.setattr(sw, "MARGIN_INCLUDE_ORDER", enabled)
    M._save(M.ARMED, {"at": NOW.isoformat(), "by": "owner", "host": "test-host"})

    ex = FakeEx()
    v = M.MainnetVenue(ex, ADDR, 5000.0, fake_post(equity=1000.0))
    monkeypatch.setattr(v, "real_account", lambda: (1000.0, {}, 0.79))
    # $200 at 1x on $1,000 equity -> 0.79 + 0.20 = 0.99 > 0.80 MARGIN_MAX
    f = v.submit(Order("BTC", 1, 0.002, False, 100000.0, "0x1"))
    if enabled:
        assert not f.ok and f.error.startswith(MARGIN_SKIP) and not ex.sent
        # Reduce-only still goes even when margin is high.
        assert v.submit(Order("BTC", -1, 0.001, True, 100000.0, "0x2")).ok
        # Small opening inside ceiling (0.79 + 0.005 = 0.795 <= 0.80) still goes.
        monkeypatch.setattr(v, "real_account", lambda: (1000.0, {}, 0.70))
        v._use = None
        assert v.submit(Order("BTC", 1, 0.0005, False, 100000.0, "0x3")).ok
    else:
        assert f.ok and len(ex.sent) == 1


@pytest.mark.parametrize("enabled", [False, True])
def test_mainnet_m7_submin_rounded_opening_is_venue_skip(tmp_path, monkeypatch, enabled):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APEX_HOST_ID", "test-host")
    monkeypatch.setattr(M, "_alert", lambda msg, nid=None: True)
    monkeypatch.setattr(M, "sent_price", lambda ex, sym, mid, side, slippage=None: mid)
    monkeypatch.setattr(sw, "SUBMIN_VENUE_SKIP", enabled)
    M._save(M.ARMED, {"at": NOW.isoformat(), "by": "owner", "host": "test-host"})

    class StepEx(FakeEx):
        def amount_to_precision(self, sym, q):
            step = 0.00003
            return round(q / step) * step

    v = M.MainnetVenue(StepEx(), ADDR, 5000.0, fake_post(equity=1000.0))
    monkeypatch.setattr(v, "real_account", lambda: (1000.0, {}, 0.10))
    # $10.40 planned rounds to 0.00009 BTC = $9.00 < $10
    f = v.submit(Order("BTC", 1, 0.000104, False, 100000.0, "0x1"))
    assert not f.ok
    if enabled:
        assert is_venue_skip(f) and f.error.startswith(VENUE_SKIP)
    else:
        assert not is_venue_skip(f) and f.error == "below venue minimum 10"


# ------------------------------------------------------------------------------------------------ 4. Mainnet E10: foreign-halt reduce & stagger
def test_e10_stagger_full_pass_minute_off_and_on(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sw, "STAGGER_FULL_PASS", False)
    assert M.full_pass_minute("host-alpha") == M.LOOP_MINUTE == 25
    assert M.full_pass_minute("host-beta") == 25

    monkeypatch.setattr(sw, "STAGGER_FULL_PASS", True)
    mins = {h: M.full_pass_minute(h) for h in ("host-alpha", "host-beta", "host-gamma", "server-tokyo", "pc-bali")}
    assert all(M.LOOP_MINUTE <= m < M.LOOP_MINUTE + sw.STAGGER_WINDOW_MIN for m in mins.values())
    assert len(set(mins.values())) >= 2, f"expected distinct staggered minutes, got {mins}"
    # Deterministic per host and enforced by full_due
    monkeypatch.setenv("APEX_HOST_ID", "host-alpha")
    m = M.full_pass_minute()
    if m > M.LOOP_MINUTE:
        assert M.full_due(pd.Timestamp(f"2026-11-21 10:{m - 1:02d}:00")) is False
    assert M.full_due(pd.Timestamp(f"2026-11-21 10:{m:02d}:00")) is True


@pytest.mark.parametrize("enabled", [False, True])
def test_e10_foreign_halt_runs_only_reduce_towards_target(world, monkeypatch, enabled):
    ready(world, monkeypatch)
    _arm_utc_world()
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    monkeypatch.setattr(sw, "FOREIGN_HALT_REDUCE", enabled)

    # First pass opens normal target book.
    first = M.one_pass(env=env_ok(), post=world.post)
    assert first["status"] == "traded" and world.pos
    target_pos = dict(world.pos)

    # Simulate second machine doubling every position and leaving a foreign fill.
    for c in list(world.pos):
        world.pos[c] *= 2.0
    other = M.order_cloid("dup", host="second-machine")
    world.fills.append({"cloid": other, "time": _ms(pd.Timestamp.now(tz="UTC") + pd.Timedelta(seconds=1)), "coin": "BTC", "tid": 999})

    sent_before = len(world.sent)
    out = M.one_pass(env=env_ok(), post=world.post, limits_only=True)
    assert M.HALT.exists()
    assert out["full"] is False
    new_orders = world.sent[sent_before:]

    if enabled:
        assert out.get("only_reduce") is True
        assert new_orders, "must send reduce-only orders to bring doubled positions back toward target"
        assert all(o["reduce"] is True for o in new_orders), "NEVER send an opening order under HALT"
        for c, orig_q in target_pos.items():
            assert abs(world.pos.get(c, 0.0)) < abs(orig_q * 2.0), f"{c} should have been reduced toward target"
            assert abs(world.pos.get(c, 0.0) - orig_q) <= abs(orig_q) * 0.15 + 1e-6
    else:
        assert not new_orders
        for c, orig_q in target_pos.items():
            assert world.pos[c] == pytest.approx(orig_q * 2.0)


def test_e10_manual_halt_does_not_trigger_foreign_reduce(world, monkeypatch):
    ready(world, monkeypatch)
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    monkeypatch.setattr(sw, "FOREIGN_HALT_REDUCE", True)
    M.one_pass(env=env_ok(), post=world.post)
    for c in list(world.pos):
        world.pos[c] *= 2.0
    M.HALT.write_text("operator manual halt\n", encoding="utf-8")
    sent_before = len(world.sent)
    out = M.one_pass(env=env_ok(), post=world.post, limits_only=True)
    assert not out.get("only_reduce")
    assert len(world.sent) == sent_before


# ------------------------------------------------------------------------------------------------ 5. Testnet DST-1, M2, M6, L2
@pytest.mark.parametrize("enabled", [False, True])
def test_dst1_save_owned_retries_only_on_own_sent_coin_lag(tmp_path, monkeypatch, enabled):
    monkeypatch.setattr(sw, "OWNED_RETRY", enabled)
    venue, spot, ex = build_recovery(tmp_path)
    venue.submit(Order("BTC", 1, 1.0, False, 100.0, "0xaa"))
    assert "BTC" in venue.__dict__.get("pass_owned_coins", set())

    # Simulate fill listing lag: first 2 user_fills reads return [], 3rd lists the fill.
    real_fills = list(ex.fills)
    calls = {"n": 0}

    def lagged_fills(since):
        calls["n"] += 1
        return [] if calls["n"] <= 2 else real_fills

    monkeypatch.setattr(venue, "user_fills", lagged_fills)
    waits = []
    if enabled:
        tn.save_owned(venue, spot, venue.state, pause=waits.append)
        assert len(waits) == 2 and all(w == sw.OWNED_RETRY_WAIT_S for w in waits)
        saved = hx._load(venue.state / tn.OWNED)
        assert saved["perp"]["BTC"] == pytest.approx(1.0)
    else:
        with pytest.raises(tn.Refused, match="BTC held"):
            tn.save_owned(venue, spot, venue.state, pause=waits.append)
        assert waits == []


def test_dst1_save_owned_never_retries_on_foreign_coin(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "OWNED_RETRY", True)
    venue, spot, ex = build_recovery(tmp_path)
    venue.submit(Order("BTC", 1, 1.0, False, 100.0, "0xaa"))
    ex.pos["ETH"] = 5.0  # Foreign coin NOT sent by this pass
    waits = []
    with pytest.raises(tn.Refused, match="ETH held"):
        tn.save_owned(venue, spot, venue.state, pause=waits.append)
    assert waits == [], "must fail immediately without retrying when a foreign coin mismatches"


@pytest.mark.parametrize("enabled", [False, True])
def test_testnet_m6_prunes_old_accounted_fill_ids(tmp_path, monkeypatch, enabled):
    monkeypatch.setattr(sw, "PRUNE_ACCOUNTED_FILLS", enabled)
    cid = "0x" + "1" * 32
    fills = {1: {"cloid": cid, "coin": "BTC", "tid": 1, "time": 1_000, "side": "B", "sz": "1"}}
    held = {"BTC": 1.0}
    venue = SimpleNamespace(
        real_account=lambda: (1000.0, dict(held)),
        address=ADDR,
        ex=SimpleNamespace(fetch_open_orders=lambda: []),
        user_fills=lambda since: [f for f in fills.values() if f["time"] >= since],
    )
    hx._save(tmp_path / tn.OWNED, {"cloids": [cid], "perp": {}, "at_ms": 0, "accounted_fill_ids": []})
    first = tn._check_owned(venue, None, tmp_path, False)
    hx._save(tmp_path / tn.OWNED, {"cloids": [cid], **first})
    held["BTC"] = 2.0
    fills[2] = {"cloid": cid, "coin": "BTC", "tid": 2, "time": 2_000, "side": "B", "sz": "1"}
    second = tn._check_owned(venue, None, tmp_path, False)
    assert second["at_ms"] == 2_000
    if enabled:
        assert "BTC:1" not in second["accounted_fill_ids"]
        assert "BTC:2" in second["accounted_fill_ids"]
        # Re-checking at at_ms=2000 (inclusive) must not double-count BTC:2.
        hx._save(tmp_path / tn.OWNED, {"cloids": [cid], **second})
        third = tn._check_owned(venue, None, tmp_path, False)
        assert third["perp"]["BTC"] == pytest.approx(2.0)
    else:
        assert "BTC:1" in second["accounted_fill_ids"]


@pytest.mark.parametrize("enabled", [False, True])
def test_testnet_m2_and_l2_single_and_batch(tmp_path, monkeypatch, enabled):
    venue, _, ex = build_recovery(tmp_path)
    venue.gear = 2.0
    monkeypatch.setattr(venue, "real_margin_share", lambda: 0.75)
    monkeypatch.setattr(venue, "_margin_reading", lambda: (750.0, 1000.0, {"BTC": 1.0}))
    monkeypatch.setattr(tn, "sent_price", lambda ex_, sym, mid, side, slippage=None: mid)

    # --- M2 single order (_geared_submit): $100 * gear 2 = $200 on $1000 -> 0.75 + 0.20 = 0.95 > 0.80
    monkeypatch.setattr(sw, "MARGIN_INCLUDE_ORDER", enabled)
    f = venue.submit(Order("BTC", 1, 1.0, False, 100.0, "0x11"))
    if enabled:
        assert not f.ok and f.error.startswith(tn.GEAR_SKIP)
        assert not ex.calls
    else:
        assert f.ok and len(ex.calls) == 1

    # --- M2 batch (_submit_batch)
    monkeypatch.setattr(tn, "batch_on", lambda: True)
    ex.calls.clear()
    orders = [Order("BTC", 1, 1.0, False, 100.0, "0x21"), Order("BTC", -1, 0.5, True, 100.0, "0x22")]
    monkeypatch.setattr(venue, "_send_legs", lambda ords, legs, out: [out.__setitem__(i, Fill(l.order.coin, True, l.amount / venue.gear, 100.0)) for i, l in legs])
    res = venue.submit_many(orders)
    if enabled:
        assert not res[0].ok and res[0].error.startswith(tn.GEAR_SKIP)
        assert res[1].ok  # reduce-only still goes!
    else:
        assert res[0].ok and res[1].ok

    # --- L2 HALT checked per order in _geared_submit and _submit_batch
    monkeypatch.setattr(sw, "MARGIN_INCLUDE_ORDER", False)
    monkeypatch.setattr(sw, "TESTNET_HALT_PER_ORDER", enabled)
    (venue.state / "HALT").write_text("halted\n", encoding="utf-8")
    ex.calls.clear()
    f_open = venue._geared_submit(Order("BTC", 1, 1.0, False, 100.0, "0x31"))
    f_red = venue._geared_submit(Order("BTC", -1, 0.5, True, 100.0, "0x32"))
    res_batch = venue._submit_batch([Order("BTC", 1, 1.0, False, 100.0, "0x33"), Order("BTC", -1, 0.5, True, 100.0, "0x34")])
    if enabled:
        assert not f_open.ok and "halted" in f_open.error
        assert f_red.ok
        assert not res_batch[0].ok and "halted" in res_batch[0].error
        assert res_batch[1].ok
    else:
        assert f_open.ok and f_red.ok
        assert res_batch[0].ok and res_batch[1].ok


# ------------------------------------------------------------------------------------------------ 6. hl_core_exec DST-4, DST-5, M5, L1, L7
def _targets(as_of="2026-11-20", perps=None):
    return {"as_of": as_of, "binance_sleeve_perps": perps or {}, "hype_sleeve": {"spot_HYPE": 0.0, "perp_HYPE": 0.0}}


@pytest.mark.parametrize("enabled", [False, True])
def test_dst4_cycle_id_suffix_on_closed_cloids_and_keeps_base_on_open(tmp_path, monkeypatch, enabled):
    monkeypatch.setattr(sw, "CYCLE_ID_SUFFIX", enabled)
    mids = {"HYPE": 10.0, "BTC": 100.0}
    v = PaperVenue(tmp_path, lambda: mids, equity=10_000.0, cost_bp=0.0)
    spot = hx.PaperSpot(tmp_path, cost_bp=0.0)
    t = _targets(as_of="2026-11-20", perps={"BTC": 0.10})
    base_id = f"hlcore-2026-11-20-{NOW.strftime('%Y%m%d%H')}"
    cid1 = _cloid(base_id, "BTC", "add")

    # Case A: open record with NO close (crash-restart) -> ALWAYS keeps base_id for venue dedupe!
    inflight.record_open(tmp_path / inflight.INFLIGHT, [{"cloid": cid1, "coin": "BTC", "side": 1, "qty": 10.0}], now_ms=1000)
    assert hx._next_cycle_id(base_id, ["BTC"], tmp_path, v) == base_id

    # Case B: close pass 1 as filled -> second intended pass in same UTC hour gets -2 when enabled!
    inflight.record_close(tmp_path / inflight.INFLIGHT, cid1, inflight.FILL, now_ms=2000)
    r2 = hx.cycle(v, spot, t, tmp_path, NOW)
    if enabled:
        assert r2["cycle"] == f"{base_id}-2"
        assert r2["orders"][0]["cloid"] != cid1
        # Close -2 as well -> third pass gets -3!
        cid2 = _cloid(f"{base_id}-2", "BTC", "add")
        inflight.record_open(tmp_path / inflight.INFLIGHT, [{"cloid": cid2, "coin": "BTC", "side": 1, "qty": 10.0}], now_ms=3000)
        inflight.record_close(tmp_path / inflight.INFLIGHT, cid2, inflight.REJECT, now_ms=4000)
        assert hx._next_cycle_id(base_id, ["BTC"], tmp_path, v) == f"{base_id}-3"
    else:
        assert r2["cycle"] == base_id


def test_dst5_newline_guarded_journal_and_tolerant_testnet_health(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    # 1. Torn journal line without trailing newline: next hx.cycle must insert newline first, never glue onto torn line.
    state = tmp_path / "state" / "hl_core_exec" / "stack_core" / "testnet"
    state.mkdir(parents=True)
    (state / "journal.jsonl").write_bytes(b'{"cycle": "torn-mid-write')
    v = PaperVenue(state, lambda: {"HYPE": 10.0, "BTC": 100.0}, equity=10_000.0, cost_bp=0.0)
    r = hx.cycle(v, hx.PaperSpot(state, cost_bp=0.0), _targets(perps={"BTC": 0.1}), state, NOW)
    assert r["status"] == "traded"
    lines = (state / "journal.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert json.loads(lines[1])["cycle"] == r["cycle"]

    # 2. stack_testnet._append also newline-guards fills jsonl.
    fills_p = state / "testnet_fills.jsonl"
    fills_p.write_bytes(b'{"t": "half')
    tn._append(fills_p, {"t": "ok", "coin": "BTC"})
    flines = fills_p.read_text(encoding="utf-8").splitlines()
    assert len(flines) == 2 and json.loads(flines[1])["coin"] == "BTC"

    # 3. mainnet.testnet_health skips torn line and stays healthy instead of blocking for 200 passes. The cycle line is marked as the
    #    testnet copy's own venue: a paper venue's fills are no testnet trade (Track 2 P1, PR #259 review).
    rec = json.loads(lines[1])
    (state / "journal.jsonl").write_text(lines[0] + "\n" + json.dumps({**rec, "venue": "hyperliquid-testnet"}) + "\n", encoding="utf-8")
    (state / "testnet_status.json").write_text(json.dumps({"ran": NOW.isoformat(), "status": "ok"}))
    ok, why = M.testnet_health(NOW, "stack_core", root=tmp_path / "state" / "hl_core_exec")
    assert ok and "1 torn line(s) skipped" in why, (ok, why)

    # 4. Completely corrupt journal with zero valid lines still fails closed as unreadable.
    (state / "journal.jsonl").write_bytes(b"not-json-at-all\n{also-broken")
    ok2, why2 = M.testnet_health(NOW, "stack_core", root=tmp_path / "state" / "hl_core_exec")
    assert not ok2 and "unreadable" in why2


@pytest.mark.parametrize("enabled", [False, True])
def test_oms_m5_due_exit_allowed_on_turnover_hold(tmp_path, monkeypatch, enabled):
    monkeypatch.setattr(sw, "TURNOVER_ALLOW_EXITS", enabled)
    mids = {"HYPE": 10.0, "BTC": 100.0, "ETH": 50.0, "SOL": 100.0, "DOGE": 1.0}
    v = PaperVenue(tmp_path, lambda: mids, equity=10_000.0, cost_bp=0.0)
    v.s["qty"] = {"BTC": 30.0, "ETH": 80.0, "SOL": 40.0, "DOGE": 4000.0}
    v.s["px"] = dict(mids)
    t = _targets(as_of="2026-11-20", perps={"BTC": 0.0, "ETH": -0.4, "SOL": -0.4, "DOGE": -0.4})
    r = hx.cycle(v, hx.PaperSpot(tmp_path, cost_bp=0.0), t, tmp_path, NOW, exits=["BTC"])
    assert r["reason"].startswith("turnover")
    if enabled:
        assert r["status"] == "exited"
        assert "BTC" not in v.account()[1]
        assert v.account()[1]["ETH"] == pytest.approx(80.0)  # non-exit legs untouched
    else:
        assert r["status"] == "held"
        assert "BTC" in v.account()[1]


@pytest.mark.parametrize("enabled", [False, True])
def test_oms_l1_flatten_without_hype_price(tmp_path, monkeypatch, enabled):
    monkeypatch.setattr(sw, "FLATTEN_WITHOUT_HYPE", enabled)
    monkeypatch.setattr(hx, "CONFIRM_S", 0)
    v = PaperVenue(tmp_path, lambda: {"BTC": 100.0}, equity=10_000.0, cost_bp=0.0)
    v.s["qty"], v.s["px"] = {"BTC": 10.0}, {"BTC": 100.0}
    (tmp_path / "FLATTEN").write_text("owner", encoding="utf-8")
    spot = hx.PaperSpot(tmp_path, cost_bp=0.0)

    trig, px = hx.watch(v, spot, tmp_path, NOW)
    r = hx.cycle(v, spot, hx.flat_targets(NOW), tmp_path, NOW)
    if enabled:
        assert trig == "operator flatten" and px == 0.0
        assert r["status"] == "flattened" and "BTC" not in v.account()[1]
    else:
        assert trig is None
        assert r["status"] == "held" and r["reason"] == "no HYPE price"
        assert "BTC" in v.account()[1]


def test_oms_l1_non_flatten_still_holds_without_hype_price(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "FLATTEN_WITHOUT_HYPE", True)
    v = PaperVenue(tmp_path, lambda: {"BTC": 100.0}, equity=10_000.0, cost_bp=0.0)
    r = hx.cycle(v, hx.PaperSpot(tmp_path, cost_bp=0.0), _targets(perps={"BTC": 0.1}), tmp_path, NOW)
    assert r["status"] == "held" and r["reason"] == "no HYPE price"


@pytest.mark.parametrize("enabled", [False, True])
def test_oms_l7_tripped_bak_is_sticky(tmp_path, monkeypatch, enabled):
    monkeypatch.setattr(sw, "BAK_TRIP_STICKY", enabled)
    p = tmp_path / "risk.json"
    hx._save(p, {"peak": 10_000.0, "day": "2026-11-21", "day_start": 10_000.0})
    real = fsutil.replace_retry

    def refuse_main(src, dst, *a, **k):
        if Path(dst).name == "risk.json":
            raise PermissionError("[WinError 32] locked")
        return real(src, dst, *a, **k)

    monkeypatch.setattr(fsutil, "replace_retry", refuse_main)
    with pytest.raises(PermissionError):
        hx._save(p, {"peak": 10_000.0, "day": "2026-11-21", "day_start": 10_000.0, "tripped": "drawdown 10.4%"})
    monkeypatch.setattr(fsutil, "replace_retry", real)

    # Review of #633 (R-016): the process that failed to save the trip holds it either way (hx._TRIP_UNSAVED) ...
    assert hx._load(p).get("tripped") == "drawdown 10.4%" and M.risk_tripped(p) == "drawdown 10.4%"
    monkeypatch.setattr(hx, "_TRIP_UNSAVED", {})      # ... so the .bak rule is checked as a restart sees it: a new process
    loaded = hx._load(p)
    mn_trip = M.risk_tripped(p)
    if enabled:
        assert loaded.get("tripped") == "drawdown 10.4%"
        assert mn_trip == "drawdown 10.4%"
    else:
        assert not loaded.get("tripped")
        assert mn_trip == ""


# ------------------------------------------------------------------------------------------------ 7. stack_exec B6 & B8
def _write_targets(path: Path, perps: dict, as_of: str = "2026-11-20"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"as_of": as_of, "binance_sleeve_perps": perps, "hype_sleeve": {"spot_HYPE": 0.0, "perp_HYPE": 0.0}}),
        encoding="utf-8",
    )


@pytest.mark.parametrize("enabled", [False, True])
def test_b6_carry_net_caps_in_stack_exec(tmp_path, monkeypatch, enabled):
    monkeypatch.setattr(sw, "CARRY_NET_CAPS", enabled)
    # stack_targets doubles binance_sleeve_perps: file weights sum to -0.35 -> -0.70 net short alts (over 0.25 cap).
    tp = tmp_path / "targets.json"
    _write_targets(tp, {"SOL": -0.20, "AVAX": -0.20, "DOGE": 0.05})
    mids = {"HYPE": 10.0, "SOL": 100.0, "AVAX": 25.0, "DOGE": 0.20}
    v = se.FundedPaperVenue(tmp_path, lambda: mids, lambda: {}, NOW, equity=10_000.0)
    spot = hx.PaperSpot(tmp_path, cost_bp=0.0)
    rec = se.run(
        state=tmp_path,
        now=NOW,
        force=True,
        built=(v, spot),
        targets_path=tp,
        limits=RiskLimits(max_gross=4.0, max_coin=1.0, max_turnover=4.0, max_data_age_h=48.0),
        hedge=False,
    )
    assert rec["status"] == "traded", rec
    eq, pos = v.account()
    w = {c: q * mids[c] / eq for c, q in pos.items()}
    net = sum(w.values())
    if enabled:
        assert abs(net) <= sw.CARRY_MAX_NET_DOLLAR + 1e-3, w
        assert any("carry net cap" in n for n in rec.get("notes") or [])
    else:
        assert net < -0.50, w  # uncapped (-0.70)


@pytest.mark.parametrize("enabled", [False, True])
def test_b8_stepped_reentry_avoids_cold_start_turnover_hold(tmp_path, monkeypatch, enabled):
    monkeypatch.setattr(sw, "STEPPED_REENTRY", enabled)
    # 8 coins, each doubled by stack_targets to ±0.35 (under OrderGate's 0.40/order cap): total gross 2.80, dollar-neutral,
    # against max_turnover=2.0 -> cold start is held when OFF, stepped cleanly in 2 passes when ON!
    perps = {"C1": 0.175, "C2": 0.175, "C3": 0.175, "C4": 0.175, "C5": -0.175, "C6": -0.175, "C7": -0.175, "C8": -0.175}
    tp = tmp_path / "targets.json"
    _write_targets(tp, perps)
    mids = {"HYPE": 10.0, **{c: 100.0 for c in perps}}
    v = se.FundedPaperVenue(tmp_path, lambda: mids, lambda: {}, NOW, equity=10_000.0)
    spot = hx.PaperSpot(tmp_path, cost_bp=0.0)
    lim = RiskLimits(max_gross=4.0, max_coin=0.50, max_turnover=2.0, max_data_age_h=48.0)

    r1 = se.run(state=tmp_path, now=NOW, force=True, built=(v, spot), targets_path=tp, limits=lim, hedge=False)
    if enabled:
        assert r1["status"] == "traded", r1
        assert any("stepped re-entry" in n for n in r1.get("notes") or [])
        eq1, pos1 = v.account()
        w1 = {c: q * mids[c] / eq1 for c, q in pos1.items()}
        # Step 1 trades cleanly inside 2.0 * 0.95 = 1.90 turnover and preserves dollar-neutrality!
        assert 1.80 <= sum(abs(x) for x in w1.values()) <= 1.91
        assert abs(sum(w1.values())) <= 1e-2
        # Multi-step re-entry leaves last_traded unset so next hour finishes step 2 automatically!
        assert hx._load(tmp_path / "last_run.json").get("last_traded") is None

        # Step 2 (1 hour later, unforced) reaches the full 2.80 gross target and marks done!
        r2 = se.run(state=tmp_path, now=NOW + pd.Timedelta(hours=1), built=(v, spot), targets_path=tp, limits=lim, hedge=False)
        assert r2["status"] == "traded", r2
        eq2, pos2 = v.account()
        w2 = {c: q * mids[c] / eq2 for c, q in pos2.items()}
        assert sum(abs(x) for x in w2.values()) == pytest.approx(2.80, abs=0.05)
        assert hx._load(tmp_path / "last_run.json").get("last_traded") is not None
    else:
        assert r1["status"] == "held" and "turnover" in r1["reason"]
        assert v.account()[1] == {}


# ------------------------------------------------------------------------------------------------ 8. hl_shadow S10 & replace_retry
def test_hl_shadow_save_targets_retries_permission_error(tmp_path, monkeypatch):
    path = tmp_path / "hl_core_targets.json"
    real_replace = os.replace
    tries = {"n": 0}

    def flaky_replace(src, dst):
        tries["n"] += 1
        if tries["n"] < 3:
            raise PermissionError("[WinError 32] reader holds file")
        return real_replace(src, dst)

    monkeypatch.setattr(fsutil.os, "replace", flaky_replace)
    monkeypatch.setattr(fsutil.time, "sleep", lambda s: None)
    hs.save_targets(path, {"as_of": "2026-11-20", "ok": True})
    assert tries["n"] == 3
    assert json.loads(path.read_text(encoding="utf-8")) == {"as_of": "2026-11-20", "ok": True}


@pytest.mark.parametrize("enabled", [False, True])
def test_s10_refresh_pairs_filters_non_canonical_and_depegged_spot_pairs(tmp_path, monkeypatch, enabled):
    monkeypatch.setattr(sw, "CANONICAL_SPOT_ONLY", enabled)
    idx = pd.date_range("2026-11-18", periods=2, freq="D")

    def mk_frame(spot_px, perp_px):
        df = pd.DataFrame({"spot": [spot_px, spot_px], "usd": [500_000.0, 500_000.0], "perp": [perp_px, perp_px], "h": [perp_px, perp_px], "l": [perp_px, perp_px]}, index=idx)
        df.attrs["funding"] = pd.Series([0.0001, 0.0001], index=idx)
        return df

    base = {
        "HYPE": mk_frame(20.0, 20.0),      # canonical & pegged
        "XMR": mk_frame(0.5, 350.0),       # non-canonical wrapped Wagyu.xyz XMR1 (-99.86% crash!)
        "PURR": mk_frame(0.10, 0.20),      # canonical but 50% basis depeg (>5% cap)
    }
    monkeypatch.setattr(hs, "load_pairs", lambda quiet=True: base)

    spot_meta = {
        "tokens": [
            {"index": 0, "name": "USDC", "isCanonical": True},
            {"index": 1, "name": "HYPE", "isCanonical": True, "fullName": "Hyperliquid"},
            {"index": 2, "name": "XMR1", "isCanonical": False, "fullName": "Wagyu.xyz XMR"},
            {"index": 3, "name": "PURR", "isCanonical": True, "fullName": "Purr"},
        ],
        "universe": [
            {"name": "@1", "tokens": [1, 0]},
            {"name": "@2", "tokens": [2, 0]},
            {"name": "@3", "tokens": [3, 0]},
        ],
    }
    sctx = [
        {"coin": "@1", "dayNtlVlm": "5000000", "midPx": "20.1"},
        {"coin": "@2", "dayNtlVlm": "500000", "midPx": "0.5"},
        {"coin": "@3", "dayNtlVlm": "500000", "midPx": "0.10"},
    ]
    t_candle = int(pd.Timestamp("2026-11-19").timestamp() * 1000)

    def fake_fetch(body):
        typ = body["type"]
        if typ == "spotMetaAndAssetCtxs":
            return [spot_meta, sctx]
        if typ == "allMids":
            return {"HYPE": "20.0", "XMR": "350.0", "PURR": "0.20"}
        if typ == "candleSnapshot":
            return [{"t": t_candle, "c": "20.0", "v": "10000", "h": "21.0", "l": "19.0"}]
        if typ == "fundingHistory":
            return [{"time": t_candle, "fundingRate": "0.0001"}]
        raise AssertionError(typ)

    now_ms = int(pd.Timestamp("2026-11-20 12:00").timestamp() * 1000)
    # W53: canonical spot is the default; the switch-off parity path is the explicit legacy opt-out only
    out = hs.refresh_pairs(now_ms, fake_fetch, root=tmp_path / "pairs", require_canonical_spot=enabled)
    if enabled:
        assert set(out.keys()) == {"HYPE"}
        acc, rej, _ = hs.canonical_spot_filter({"HYPE": "HYPE", "XMR": "XMR1", "PURR": "PURR"}, fake_fetch, base)
        assert acc == {"HYPE": "HYPE"}
        assert "non-canonical" in rej["XMR"]
        assert "basis depeg" in rej["PURR"]
    else:
        assert set(out.keys()) == {"HYPE", "XMR", "PURR"}

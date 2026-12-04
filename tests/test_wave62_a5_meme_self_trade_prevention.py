"""Wave 62 A5 (Lane A): meme desk-wide self-trade prevention (netting per token per slot across strategies, venues, wallets)."""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal as D

import pytest

from apex.meme_desk.copy_grad_rot import PerpListing, RotEvidence, plan_short_rot
from apex.meme_desk.shadow_runner import STP_REFUSAL, DeskSelfTradeGuard, MarketTick, ReplayBatch, ShadowRunner, replay
from apex.meme_shield import Instrument
from tests.test_meme_shield_and_desk import batch, clean, quote, stamp, tick

PERP = Instrument("solana", "hyperliquid", "mint")      # same token (chain, asset) as the pump.fun launch, other venue


def short_signal(at):
    listing = PerpListing(stamp(), "hl-listing", PERP, True)
    return plan_short_rot(at, listing, RotEvidence(at, "rot", D(".3"), D(".4"), D(20), D(1), True, True))


def long_tape():
    view, fill = clean(), stamp(300)
    return (batch(tick(view)), batch(tick(replace(view, decision=fill), quote(fill))))


def short_tape():
    view, fill = clean(), stamp(300)
    signal = short_signal(view.decision)
    assert signal is not None
    return (batch(MarketTick(PERP, view, signals=(signal,))), batch(MarketTick(PERP, replace(view, decision=fill), quote(fill))))


def test_one_runner_never_buys_and_sells_the_same_token_in_one_slot():
    (l1, l2), (s1, s2) = long_tape(), short_tape()
    runner = replay((ReplayBatch(l1.ms, l1.ticks + s1.ticks), ReplayBatch(l2.ms, l2.ticks + s2.ticks)))
    entries = [f for f in runner.fills if f.reason == "entry"]
    assert len(entries) == 1 and entries[0].market == PERP          # markets are sorted: the perp short fills first
    assert [m for m in runner.misses if m[1] == STP_REFUSAL] and len(runner.stp_guard.refusals) == 1
    book, chain, asset, slot, side, against = runner.stp_guard.refusals[0]
    assert (chain, asset, slot, side) == ("solana", "mint", 100, "buy") and against == ("meme:M5",)


def test_shared_guard_nets_across_wallet_runners():
    guard = DeskSelfTradeGuard()
    wallet_a = replay(long_tape(), book_id="wallet_a", stp_guard=guard)
    wallet_b = replay(short_tape(), book_id="wallet_b", stp_guard=guard)
    assert [f.reason for f in wallet_a.fills] == ["entry"] and not wallet_b.fills
    assert guard.refusals[0][0] == "wallet_b:M5" and guard.refusals[0][-1] == ("wallet_a:M1",)


def test_separate_desks_do_not_interfere():
    a = replay(long_tape(), book_id="a")
    b = replay(short_tape(), book_id="b")
    assert a.fills and b.fills


def test_same_side_and_other_slot_are_allowed():
    g = DeskSelfTradeGuard()
    g.record(PERP, 100, "buy", "x:M1")
    assert g.opposite_books(PERP, 100, "buy") == ()
    assert g.opposite_books(PERP, 101, "sell") == ()
    assert g.opposite_books(Instrument("solana", "pump.fun", "other"), 100, "sell") == ()
    assert g.opposite_books(Instrument("solana", "pump.fun", "mint"), 100, "sell") == ("x:M1",)


def test_exits_are_never_refused_but_are_recorded():
    guard = DeskSelfTradeGuard()
    guard.record(Instrument("solana", "pump.fun", "mint"), 101, "buy", "other:M3")   # another book buys in the exit slot
    view, fill, drain, liquid = clean(), stamp(300), stamp(500, 101), stamp(800, 101)
    runner = replay((
        batch(tick(view)),
        batch(tick(replace(view, decision=fill), quote(fill))),
        batch(tick(replace(view, decision=drain), liquidity_drained=True)),
        batch(tick(replace(view, decision=liquid), quote(liquid))),
    ), stp_guard=guard)
    assert runner.fills[-1].reason == "liquidity_drained"                       # the sell went, despite the buy in slot 101
    assert guard.opposite_books(Instrument("solana", "pump.fun", "mint"), 101, "buy") == ("meme:M1",)


def test_guard_prunes_old_slots_and_validates():
    g = DeskSelfTradeGuard(keep_slots=2)
    g.record(PERP, 10, "buy", "a")
    g.record(PERP, 13, "buy", "a")
    assert g.opposite_books(PERP, 10, "sell") == () and g.opposite_books(PERP, 13, "sell") == ("a",)
    with pytest.raises(ValueError):
        g.record(PERP, 14, "hold", "a")
    with pytest.raises(ValueError):
        DeskSelfTradeGuard(keep_slots=0)
    with pytest.raises(ValueError):
        ShadowRunner(stp_guard=object())
    with pytest.raises(ValueError):
        ShadowRunner(book_id="")


def test_existing_replays_unchanged_without_conflicts():
    runner = replay(long_tape())
    assert runner.summary()["open_positions"] == 1 and runner.stp_guard.refusals == []

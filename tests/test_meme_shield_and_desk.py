"""Fixture replay for Wave 21-B."""
from dataclasses import replace
from decimal import Decimal as D

import pytest

from apex.meme_desk import LIVE_ORDER_CAPABLE, MEME_DESK_LIVE_ARMED, PAPER_SHADOW_ONLY
from apex.meme_desk.copy_grad_rot import (
    ExchangeFlow, FollowTrade, KOLRoster, ListingAnnouncement, Migration, PerpListing,
    RotEvidence, UnlockSchedule, plan_forensic_short, plan_graduation, plan_listing,
    plan_short_rot, plan_unlock_short, plan_wallet_copy, rank_wallets,
)
from apex.meme_desk.recorder import Recorder, ScoredSnapshot, normalize_launch
from apex.meme_desk.shadow_runner import (
    DeskLimits, ExecutableQuote, FundingCashflow, MarketTick, ReplayBatch, replay,
)
from apex.meme_desk.sniper_engine import (
    FactoryLatency, TipFloor, exit_ladder, plan_factory_ride, plan_sniper,
)
from apex.meme_shield import (
    Authority, BundlerProjection, Buy, FundingLink, Holders, Instrument, Launch,
    LaunchHistory, Liquidity, Sell, ShieldSnapshot, Social, Stamp, Transfer,
    WashStatus, WashTrade, WashWindow, evaluate_exit_triggers, evaluate_fast_gate,
    score_wash_volume, snapshot_at, track_bundler_overhang,
)


def stamp(ms=0, slot=100, index=0):
    return Stamp(slot, 1_800_000_000_000 + ms, index)


def snapshot(*events, decision=None, factory_seeds=(), complete=False, **kwargs):
    launch = Launch(stamp(), "create", "mint", "dev", D("100"), **kwargs)
    return ShieldSnapshot(launch, decision or stamp(2_000, 105), tuple(events), factory_seeds, complete)


@pytest.mark.parametrize(
    ("event", "flag"),
    [
        (Buy(stamp(250), "b1", "other", D("11"), bundle="dev"), "same_block_bundle"),
        (Buy(stamp(250), "b1", "other", D("1")), "same_block_bundle"),
        (Buy(stamp(750, 102), "b2", "other", D("11"), sniper=True), "sniper_share"),
        (Buy(stamp(500, 101), "b3", "dev", D("21")), "deployer_self_buy"),
        (Transfer(stamp(1500, 103), "x", "dev", "peer", D("26")), "supply_handoff"),
        (Holders(stamp(750, 102), "h", (("top", D("31")),)), "concentration"),
        (Liquidity(stamp(750, 102), "q", D("16"), D("1")), "fdv_to_real_liq"),
        (Authority(stamp(250), "a", True, False, True), "authorities"),
        (Authority(stamp(250), "a", False, True, True), "authorities"),
        (Authority(stamp(250), "a", False, False, False), "authorities"),
        (Sell(stamp(1500, 103), "s", "dev", D("1")), "dump_clock"),
        (Social(stamp(1500, 103), "s", "influencer"), "social_timing"),
    ],
)
def test_shield_check(event, flag):
    report = evaluate_exit_triggers(snapshot(event))
    assert flag in report.flags
    assert event.ref in report.evidence[flag]
    assert report.exit_required == (flag != "social_timing")


@pytest.mark.parametrize(
    "event",
    [
        Buy(stamp(750, 102), "b", "sniper", D("10"), sniper=True),
        Buy(stamp(500, 101), "b", "dev", D("20")),
        Buy(stamp(750, 102), "b", "desk", D("90"), bundle="dev", own_fill=True),
        Transfer(stamp(1500, 103), "x", "dev", "peer", D("25")),
        Holders(stamp(750, 102), "h", (("top", D("30")),)),
        Liquidity(stamp(750, 102), "q", D("15"), D("1")),
        Sell(stamp(60_001, 260), "s", "dev", D("1")),
    ],
)
def test_exact_boundaries_and_own_fill(event):
    assert not evaluate_exit_triggers(snapshot(event, decision=stamp(61_000, 270))).exit_required


@pytest.mark.parametrize("event", [
    Buy(stamp(10, 106), "future_slot", "dev", D("1")),
    Buy(stamp(2_001, 105), "future_ms", "dev", D("1")),
    Buy(stamp(2_000, 105, 1), "future_index", "dev", D("1")),
    Buy(stamp(200, 100), "late_arrival", "dev", D("1"), seen=stamp(2_500, 106)),
])
def test_strict_shield_refuses_future_observations(event):
    for evaluate in (evaluate_fast_gate, evaluate_exit_triggers):
        with pytest.raises(ValueError, match="future"):
            evaluate(snapshot(event))


def test_kimchi_flags_before_dump():
    view = snapshot(
        Buy(stamp(0, 100, 1), "kimchi_self_buy", "dev", D("79")),
        Transfer(stamp(57_000, 242), "kimchi_handoff", "dev", "kimchi", D("75")),
        Liquidity(stamp(57_000, 242, 1), "kimchi_pool", D("21500000"), D("1300000")),
        decision=stamp(57_000, 242, 1),
    )
    assert "deployer_self_buy" in evaluate_fast_gate(view).flags
    report = evaluate_exit_triggers(view)
    assert {"deployer_self_buy", "supply_handoff", "fdv_to_real_liq"} <= set(report.flags)
    assert "dump_clock" not in report.flags
    assert report.exit_required


def test_v2_43_wallet_factory_flags_before_three_second_dump():
    actors = ["vault", "relay", "dev", *(f"issuer-{i}" for i in range(40))]
    links = tuple(
        FundingLink(stamp(-10_000, 75), f"fund-{i}", parent, actor)
        for i, (parent, actor) in enumerate(zip(["vault", "relay", *["vault"] * 40], actors[1:]))
    )
    history = tuple(
        LaunchHistory(stamp(-86_400_000 + i, 2), f"mint-{i}", "dev")
        for i in range(30)
    )
    view = snapshot(*links, *history, factory_seeds=("vault",))
    assert len(actors) == 43
    assert {"deployer_history", "network_membership"} <= set(evaluate_fast_gate(view).flags)
    dump = Sell(stamp(3_000, 107), "factory-dump", "dev", D("10"))
    assert "dump_clock" in evaluate_exit_triggers(
        replace(view, decision=dump.at, events=view.events + (dump,)),
    ).flags


def test_libra_synthetic_bundle_clusters_before_dump():
    view = snapshot(
        Buy(stamp(250), "bundle-in", "insider", D("16"), bundle="launch"),
        Buy(stamp(450, 101), "early-sniper", "router", D("12"), sniper=True),
        FundingLink(stamp(-1_000, 90), "fund1", "source", "insider"),
        FundingLink(stamp(-1_000, 90), "fund2", "source", "insider2"),
        Holders(stamp(450, 101), "holders", (("insider", D("16")), ("insider2", D("16")))),
    )
    report = evaluate_exit_triggers(view)
    assert {"same_block_bundle", "sniper_share", "cluster_share"} <= set(report.flags)
    assert report.exit_required

def clean(*events, decision=None, asset="mint", **kwargs):
    launch = Launch(stamp(), "create-" + asset, asset, "dev", D("100"),
                    earlier_success=True, metadata_quality=D(".9"), socials_present=True, **kwargs)
    auth = Authority(stamp(), "safe-auth", False, False, True)
    return ShieldSnapshot(launch, decision or stamp(100), (auth, *events), complete=True)


def test_gate_starts_fast_and_uses_slow_triggers_after_entry():
    view = clean(Holders(stamp(), "holders", (("whale", D("31")),)))
    assert evaluate_fast_gate(view).allowed
    assert evaluate_exit_triggers(view).exit_required


@pytest.mark.parametrize("hops", [1, 2, 3, 4])
def test_network_membership_is_three_hops(hops):
    wallets = ("dev", *[str(i) for i in range(hops)])
    edges = tuple(FundingLink(stamp(-1, 99), str(i), a, b)
                  for i, (a, b) in enumerate(zip(wallets, wallets[1:])))
    report = evaluate_fast_gate(replace(clean(*edges), factory_seeds=(wallets[-1],)))
    assert ("network_membership" in report.flags) == (hops <= 3)


@pytest.mark.parametrize("count", [19, 20, 21])
def test_factory_parent_history_threshold(count):
    parent = FundingLink(stamp(-1, 99), "parent", "funder", "dev")
    recent = tuple(LaunchHistory(stamp(-2_000 - i, 90), f"p-{i}", "funder") for i in range(count))
    old = LaunchHistory(stamp(-31 * 86_400_000, 1), "too-old", "funder")
    assert ("deployer_history" in evaluate_fast_gate(clean(parent, old, *recent)).flags) == (count >= 20)


def test_holder_exclusions_and_split_handoffs():
    frame = Holders(stamp(500, 101), "holders", (("p", D("80")), ("holder", D("20"))), ("p",))
    transfers = (
        Transfer(stamp(1_000, 102), "out-1", "dev", "target", D("13")),
        Transfer(stamp(2_000, 104), "out-2", "dev", "target", D("13")),
    )
    view = clean(frame, *transfers, decision=stamp(2_000, 104))
    report = evaluate_exit_triggers(view)
    assert report.flags == ("supply_handoff",)
    assert report.metrics["concentration"] == D(".20")


def test_sniper_share_respects_sales():
    view = clean(
        Buy(stamp(450, 101), "in", "router", D("17"), sniper=True),
        Sell(stamp(850, 102), "out", "router", D("7")),
        decision=stamp(850, 102),
    )
    assert evaluate_fast_gate(view).metrics["sniper_share"] == D(".10")
    assert "sniper_share" not in evaluate_fast_gate(view).flags


def wash_windows():
    previous = WashWindow(stamp(1_000, 102), "old-volume", stamp().ms, 12)
    later = (
        WashTrade(stamp(1_100, 103), "wash-1", "a", "b", D("10")),
        WashTrade(stamp(1_200, 103), "wash-2", "b", "a", D("10")),
        WashTrade(stamp(1_300, 103), "wash-3", "a", "b", D("10")),
    )
    transfers = (
        Transfer(stamp(1_400, 103), "cycle-out", "a", "b", D("1")),
        Transfer(stamp(1_600, 104), "cycle-back", "b", "a", D("1")),
    )
    current = WashWindow(stamp(2_000, 105), "new-volume", previous.at.ms, 12, later, transfers)
    links = (
        FundingLink(stamp(), "shared-1", "funder", "a"),
        FundingLink(stamp(), "shared-2", "funder", "b"),
    )
    return previous, current, links


@pytest.mark.parametrize("origin", ["volume_per_trader", "circular_flows", "shared_funder",
                                  "flat_holders_rising_volume", "round_size_repeat"])
def test_h1_each_wash_flag(origin):
    previous, current, links = wash_windows()
    radar = score_wash_volume(current.at, previous, current, links)
    assert origin in radar.flags
    assert radar.volume_per_trader == 15
    assert radar.blacklist and not radar.short_signal


@pytest.mark.parametrize(("listed", "busted", "ceased", "short"), [
    (True, True, False, True), (False, True, False, False),
    (True, False, True, True), (True, False, False, False),
])
def test_h1_perp_requires_cessation_or_enforcement(listed, busted, ceased, short):
    previous, current, links = wash_windows()
    decision = current.at
    radar = score_wash_volume(decision, previous, current, links,
                               WashStatus(decision, "status", ceased, busted), perp_listed=listed)
    assert radar.short_signal == short
    assert ("busted_market_maker" in radar.flags) == busted
    assert bool(plan_forensic_short(decision, perp(decision), radar)) == short


@pytest.mark.parametrize(("remaining", "listed", "exit_ms", "short", "cover"), [
    ("25", True, 3_000, True, False), ("25", False, 3_000, False, False),
    ("10", True, 3_000, False, True), ("25", True, 65_000, False, False),
    ("25", True, 1_000, False, True),
])
def test_h2_remaining_not_original_bundle(remaining, listed, exit_ms, short, cover):
    decision = stamp(2_000, 105)
    view = clean(Buy(stamp(), "bundle", "one", D("45"), bundle="bundle"),
                 Buy(stamp(), "our", "ours", D("15"), bundle="bundle", own_fill=True),
                 Holders(decision, "balances", (("one", D(remaining)), ("ours", D("15")))),
                 decision=decision)
    report = track_bundler_overhang(view, BundlerProjection(stamp(500, 101), "forecast", stamp(exit_ms).ms),
                                     perp_listed=listed)
    assert report.wallets == ("one",)
    assert report.remaining_share == D(remaining) / 100
    assert report.short_signal == short
    assert report.cover_signal == cover
    assert bool(plan_forensic_short(decision, perp(decision), report)) == short


@pytest.mark.parametrize(("chain", "venue", "canonical", "strategy"), [
    ("solana", "pump.fun", "pump.fun", "M1"), ("solana", "Bonk.fun", "letsbonk", "M7"),
    ("base", "Zora.co", "zora", "M7"), ("base", "clanker", "clanker", "M7"),
    ("bsc", "four.meme", "four.meme", "M7"),
])
def test_m1_m7_launchpad_and_dynamic_tip(chain, venue, canonical, strategy):
    view = clean(chain=chain, venue=venue)
    view = replace(view, launch=normalize_launch(view.launch))
    entry = plan_sniper(view, tip_floor=TipFloor(stamp(), "floor", D(".01")))
    assert entry.strategy == strategy
    assert entry.market.venue == canonical
    assert entry.tip_budget_sol == (D(".0115") if chain == "solana" else None)


@pytest.mark.parametrize("reason", ["metadata", "social", "reputation", "blacklist", "late", "dev_buy"])
def test_m1_entry_filters(reason):
    view = clean()
    changes = {"metadata": {"metadata_quality": D(".69")}, "social": {"socials_present": False},
               "reputation": {"earlier_success": False}}
    view = replace(view, launch=replace(view.launch, **changes.get(reason, {})))
    if reason == "late":
        view = replace(view, decision=stamp(800, 102))
    if reason == "dev_buy":
        view = replace(view, events=view.events + (Buy(stamp(), "large-dev", "dev", D("8")),))
    assert plan_sniper(view, factory_blacklist=frozenset({"dev"} if reason == "blacklist" else ())) is None


@pytest.mark.parametrize(("ms", "price", "peak", "half_taken", "graduated", "reason"), [
    (900, "2", "1", False, False, "take_profit"), (900, "2", "1", True, False, "hold"),
    (900, "1.30", "2", True, False, "trailing_stop"), (900, "1.31", "2", True, False, "hold"),
    (600_400, "1", "1", False, False, "time_stop"), (600_400, "1", "1", False, True, "hold"),
])
def test_m1_exit_ladder(ms, price, peak, half_taken, graduated, reason):
    decision = stamp(ms, 101 + ms // 400)
    view = clean(decision=decision)
    signal = plan_sniper(clean())
    result = exit_ladder(signal, view, entered=stamp(400, 101), entry_price=D(1),
                         mark=D(price), peak=D(peak), half_taken=half_taken, graduated=graduated)
    assert result.reason == reason
    assert result.fraction_of_original == {"take_profit": D(".5"), "hold": D(0)}.get(reason, D(1))


@pytest.mark.parametrize(("latency", "enabled"), [((2_000, 3_000), True), ((3_000,), False),
                                                         ((4_000,), False), ((), False)])
def test_m2_latency_gate_and_inverse(latency, enabled):
    view = replace(clean(Buy(stamp(), "same-bundle", "known", D("11"), bundle="factory")),
                   factory_seeds=("dev",))
    plan = plan_factory_ride(view, FactoryLatency(stamp(), "measure", latency, (3_000,)))
    assert bool(plan.entry) == enabled
    assert plan.blacklist == (frozenset() if enabled else frozenset({"dev"}))
    if enabled:
        later = replace(view, decision=stamp(500, 101))
        result = exit_ladder(plan.entry, later, entered=stamp(200), entry_price=D(1),
                             mark=D(1), peak=D(1), half_taken=False)
        assert result.reason == "factory_exit"


def wallets(decision=None):
    return rank_wallets(decision or stamp(), (
        FollowTrade(stamp(-1, 99), "good", "smart", D(1), 3_000, 50),
        FollowTrade(stamp(-2, 99), "good-sacrifice", "smart", D("-.2"), 5_000, 50),
        FollowTrade(stamp(-2, 99), "exclude", "factory", D(9), 1, 50),
        FollowTrade(stamp(-2, 99), "exclude-bundle", "bundler", D(8), 1, 50),
        FollowTrade(stamp(-2, 99), "wrong-lag", "fake-edge", D(7), 1, 10),
    ), follow_delay_ms=50, factory_wallets=frozenset({"factory"}), bundler_wallets=frozenset({"bundler"}))


@pytest.mark.parametrize(("lag", "kol", "blocked", "strategy"), [
    (50, False, False, "M3"), (49, False, False, None), (50, True, False, "M9"),
    (100, False, True, None), (100, True, True, None),
])
def test_m3_m9_rank_at_actual_delay(lag, kol, blocked, strategy):
    buy = Buy(stamp(500, 101), "smart-buy", "smart", D(1))
    view = clean(buy, decision=stamp(500 + lag, 101))
    ranking = wallets()
    assert [row.wallet for row in ranking.wallets] == ["smart"]
    signal = plan_wallet_copy(view, buy, ranking,
                              factory_blacklist=frozenset({"smart"} if blocked else ()),
                              kol_roster=KOLRoster(stamp(), "kol", ("smart",)) if kol else None)
    assert (signal.strategy if signal else None) == strategy


@pytest.mark.parametrize(("balance", "pool", "blocked", "expected"), [
    ("29", "pumpswap", False, True), ("29", "raydium", False, True),
    ("30", "pumpswap", False, False), ("29", "other", False, False),
    ("29", "pumpswap", True, False),
])
def test_m4_clean_graduation(balance, pool, blocked, expected):
    decision = stamp(2_000, 105)
    view = clean(Holders(decision, "holders", (("whale", D(balance)),)), decision=decision)
    signal = plan_graduation(view, Migration(decision, "migration", pool),
                             factory_blacklist=frozenset({"dev"} if blocked else ()))
    assert bool(signal) == expected


def perp(decision=None, active=True):
    return PerpListing(decision or stamp(), "hl-listing", Instrument("hyperliquid", "hyperliquid", "mint"), active)


@pytest.mark.parametrize(("share", "team", "active", "expected"), [
    (".36", True, True, True), (".35", True, True, False), (".36", False, True, False),
    (".36", True, False, False),
])
def test_m5_rot_requires_causal_spot_evidence(share, team, active, expected):
    decision = stamp(2_000, 105)
    evidence = RotEvidence(stamp(1_000, 103), "rot", D(".3"), D(share), D(20), D(1), True, team)
    signal = plan_short_rot(decision, perp(active=active), evidence, delta_multiplier=D(".4"))
    assert bool(signal) == expected
    if signal:
        assert signal.side == "short" and signal.size_multiplier == D(".4")


@pytest.mark.parametrize(("exchange", "lag", "official", "expected"), [
    ("binance", 1000, True, True), ("upbit", 5_000, True, True),
    ("coinbase", 5_001, True, False), ("bybit", 100, False, False),
    ("okx", 100, True, True), ("unknown", 100, True, False),
])
def test_m8_public_listing_and_opening_exit(exchange, lag, official, expected):
    announced = stamp(1_000, 103)
    decision = stamp(1_000 + lag, 120)
    opening = stamp(8_000, 125)
    view = clean(decision=decision)
    signal = plan_listing(view, ListingAnnouncement(announced, "listing", exchange, "mint", opening.ms, official),
                          view.launch.instrument)
    assert bool(signal) == expected
    if signal:
        result = exit_ladder(signal, replace(view, decision=opening), entered=decision, entry_price=D(1),
                             mark=D(1), peak=D(1), half_taken=False)
        assert result.reason == "scheduled_exit"


@pytest.mark.parametrize(("amount", "exchange_flow", "due", "expected"), [
    (".01", True, 10_000, True), (".009", True, 10_000, False),
    (".01", False, 10_000, False), (".01", True, 90_000_000, False),
])
def test_m10_unlock_size_timing_and_exchange_flow(amount, exchange_flow, due, expected):
    decision = stamp(2_000, 105)
    event = UnlockSchedule(stamp(), "schedule", "mint", stamp(due).ms, D(amount))
    flow = ExchangeFlow(stamp(200, 101), "transfer", "mint", exchange_flow)
    assert bool(plan_unlock_short(decision, perp(), event, flow)) == expected


def quote(at, bid="1", ask="1", bid_depth="10", ask_depth="10", **fees):
    return ExecutableQuote(at, f"quote-{at.ms}", D(bid), D(ask), D(bid_depth), D(ask_depth), D(".001"), **fees)


def tick(view, q=None, **kwargs):
    return MarketTick(view.launch.instrument, view, q, **kwargs)


def batch(*ticks):
    return ReplayBatch(ticks[0].view.decision.ms, tuple(ticks))


def test_shadow_matched_control_net_includes_all_costs_and_partial_exit():
    fees = {"priority_fee_sol": D(".002"), "jito_tip_sol": D(".003"),
            "venue_fee_fraction": D(".01"), "buy_impact_fraction": D(".02"), "sell_impact_fraction": D(".03")}
    decision, fill, half, sell, open_book = stamp(100), stamp(200), stamp(400, 101), stamp(800, 102), stamp(900, 102)
    base = clean(decision=decision, asset="trade")
    control = clean(decision=decision, asset="benchmark")
    control = replace(control, launch=replace(control.launch, earlier_success=False))
    cash = quote(fill, bid=".95", **fees)
    late_sell = Sell(sell, "creator-sell", "dev", D(".5"))
    data = (
        batch(tick(base), tick(control)),
        batch(tick(replace(base, decision=fill), cash), tick(replace(control, decision=fill), cash)),
        batch(tick(replace(base, decision=half), quote(half, bid="2", ask="2", **fees)),
              tick(replace(control, decision=half), quote(half, **fees))),
        batch(tick(replace(base, decision=sell, events=base.events + (late_sell,)),
                   quote(sell, bid="1.50", ask="1.51", bid_depth=".010", **fees)),
              tick(replace(control, decision=sell, events=control.events + (late_sell,)),
                   quote(sell, bid=".80", ask=".81", **fees))),
        batch(tick(replace(base, decision=open_book, events=base.events + (late_sell,)),
                   quote(open_book, bid="1.49", ask="1.50", **fees))),
    )
    runner = replay(data)
    trade = [fill for fill in runner.fills if fill.strategy == "M1"]
    assert [fill.reason for fill in trade] == ["entry", "take_profit", "shield", "shield"]
    assert trade[0].quantity == D(".189")
    assert trade[0].costs_sol == D(".01067")
    assert trade[1].quantity == D(".094")
    assert trade[2].quantity == D(".01")
    assert trade[3].quantity == D(".085")
    assert runner.summary()["matched_pairs"] == 1
    assert runner.summary()["matched_net_sol"] == sum(fill.pnl_delta_sol for fill in trade)
    assert runner.summary()["matched_control_net_sol"] < 0 < runner.summary()["matched_net_sol"]


def test_shadow_confluence_doubles_clean_same_slot_m1_size():
    buy = Buy(stamp(500, 101), "copied", "smart", D(1))
    view = clean(buy, decision=stamp(550, 101))
    copy = plan_wallet_copy(view, buy, wallets())
    assert copy is not None
    later = stamp(600, 101)
    runner = replay((batch(tick(view, signals=(copy,))), batch(tick(replace(view, decision=later), quote(later)))))
    assert runner.fills[0].quantity == D(".4")
    assert runner.fills[0].strategy == "M1"


@pytest.mark.parametrize(("depth", "tip", "fill_slot", "expect_fill"), [
    ("1", ".0001", 100, True), (".1", ".0001", 100, False),
    ("1", ".02", 100, False), ("1", ".0001", 102, False),
])
def test_shadow_models_depth_jito_and_slot_expiry(depth, tip, fill_slot, expect_fill):
    before = clean()
    fill = stamp(300, fill_slot)
    expired = stamp(1200, 103)
    runner = replay((
        batch(tick(before, tip_floor=TipFloor(stamp(), "tip", D(".001")))),
        batch(tick(replace(before, decision=fill), quote(fill, ask_depth=depth, jito_tip_sol=D(tip)))),
        batch(tick(replace(before, decision=expired))),
    ))
    assert bool(runner.fills) == expect_fill
    assert runner.summary()["missed_entries"] == (0 if expect_fill else 1)


@pytest.mark.parametrize(("max_concurrent", "daily_cap", "expected"), [
    (1, ".5", 1), (3, ".2", 1), (3, ".39", 1), (3, ".4", 2), (3, ".19", 0),
])
def test_shadow_risk_reserves_pending_and_open(max_concurrent, daily_cap, expected):
    first, second = clean(asset="a"), clean(asset="b")
    fill = stamp(300)
    runner = replay((
        batch(tick(first), tick(second)),
        batch(tick(replace(first, decision=fill), quote(fill)), tick(replace(second, decision=fill), quote(fill))),
    ), limits=DeskLimits(daily_loss_cap_sol=D(daily_cap), max_concurrent=max_concurrent))
    assert runner.summary()["open_positions"] == expected


def loss_tape(prices, day=0):
    offset = 0
    for index, price in enumerate(prices):
        asset = f"loss-{day}-{index}"
        launch = stamp(day + offset, 10 * index + 100)
        launch_view = clean(asset=asset)
        launch_view = replace(
            launch_view, launch=replace(launch_view.launch, at=launch),
            events=(replace(launch_view.events[0], at=launch),), decision=launch,
        )
        buy = Stamp(launch.slot, launch.ms + 100)
        sell = Stamp(launch.slot + 1, launch.ms + 300)
        dump = Sell(sell, "risk-sell", "dev", D(1))
        yield batch(tick(launch_view))
        yield batch(tick(replace(launch_view, decision=buy), quote(buy)))
        yield batch(tick(replace(launch_view, decision=sell, events=launch_view.events + (dump,)),
                         quote(sell, bid=price, ask=price)))
        offset += 5_000


def test_shadow_five_losses_no_longer_kill_a_module_for_the_run():
    """W62: the five-loss latch (0.995 likely by chance over 100 trades at a 35 % win rate) is replaced by a CUSUM with a one-day
    cooldown (apex/meme_desk/kill_rule.py; tests/test_w62_c1_meme_cusum_kill_rule.py covers the rule itself)."""
    runner = replay((*loss_tape([".5"] * 6), *loss_tape([".5"], 86_400_000)))
    assert len(runner.closed) == 7
    assert not runner.killed
    assert runner.summary()["consecutive_losses"] == 7
    assert runner.summary()["net_sol"] == D("-.7")


def test_shadow_counts_consecutive_losses_and_resets_after_win():
    runner = replay(loss_tape([".5"] * 4 + ["1.2"] + [".5"] * 4))
    assert len(runner.closed) == 9
    assert not runner.killed
    assert runner.summary()["consecutive_losses"] == 4


def test_shadow_daily_loss_cap_reopens_next_utc_day():
    runner = replay((*loss_tape([".5"] * 3), *loss_tape([".5"], 86_400_000)),
                    limits=DeskLimits(daily_loss_cap_sol=D(".25")))
    assert len(runner.closed) == 2
    assert runner.summary()["net_sol"] == D("-.2")


def test_shadow_short_uses_bid_entry_ask_cover_and_funding():
    time = stamp(2_000, 105)
    view = clean(decision=time)
    listing = perp()
    rot = RotEvidence(time, "rot", D(".3"), D(".4"), D(20), D(1), True, True)
    signal = plan_short_rot(time, listing, rot)
    later, funding_at, stop = stamp(2_100, 105), stamp(2_300, 105), stamp(2_500, 106)
    cashflow = FundingCashflow(funding_at, "funding", D("-.01"))
    runner = replay((
        batch(MarketTick(listing.market, view, signals=(signal,))),
        batch(MarketTick(listing.market, replace(view, decision=later), quote(later, ask="1.01"))),
        batch(MarketTick(listing.market, replace(view, decision=funding_at), funding=(cashflow,))),
        batch(MarketTick(listing.market, replace(view, decision=stop), quote(stop, bid="1.04", ask="1.05"),
                         funding=(cashflow,))),
    ))
    assert [fill.reason for fill in runner.fills] == ["entry", "funding", "price_stop"]
    assert runner.closed[0].net_sol == D("-.008")


def test_shadow_exits_even_if_new_entries_are_unavailable():
    view, fill, drain, liquid = clean(), stamp(300), stamp(500, 101), stamp(800, 102)
    runner = replay((
        batch(tick(view)),
        batch(tick(replace(view, decision=fill), quote(fill))),
        batch(tick(replace(view, decision=drain), liquidity_drained=True)),
        batch(tick(replace(view, decision=liquid), quote(liquid))),
    ))
    assert runner.fills[-1].reason == "liquidity_drained"
    assert runner.summary()["open_positions"] == 0


def test_shadow_expires_unseen_markets():
    initial = clean()
    runner = replay((batch(tick(initial)), ReplayBatch(stamp(5_101, 112).ms, ())))
    assert runner.summary()["pending_entries"] == 0
    assert runner.summary()["missed_entries"] == 1


@pytest.mark.parametrize("suffix", [("3", "2", ".01"), (".2", "1.1", "3"), ("1", "6", "1")])
def test_covering_tape_future_changes_preserve_prefix_sha256(suffix):
    first, fill = clean(), stamp(200)
    future = stamp(2_000, 105)
    future_rows = [
        Buy(stamp(1200, 103), "future-buy", "router", D(99), sniper=True),
        Holders(stamp(1600, 104), "future-balances", (("rug", D(99)),)),
    ]
    prefix = (batch(tick(first)), batch(tick(replace(first, decision=fill), quote(fill))))
    rows = [batch(tick(replace(first, decision=future),
                       quote(future, bid=price, ask=price))) for price in suffix]
    expected = replay(prefix)
    result = replay((*prefix, *rows[::-1]), through_ms=fill.ms)
    assert result.prefix_sha256 == expected.prefix_sha256
    assert result.fills == expected.fills
    at_prefix = snapshot_at(first.launch, first.decision, (*reversed(future_rows), *first.events), complete=True)
    assert evaluate_fast_gate(at_prefix).snapshot_sha256 == evaluate_fast_gate(first).snapshot_sha256


@pytest.mark.parametrize("kind", ["ranking", "migration", "rot", "listing", "unlock", "wash", "bundler"])
def test_every_signal_rejects_future_receipts(kind):
    decision, next_stamp = stamp(2000, 105), stamp(2400, 106)
    view = clean(decision=decision)
    previous, current, links = wash_windows()
    future = {
        "ranking": lambda: rank_wallets(decision, (
            FollowTrade(stamp(200), "late", "wallet", D(1), 0, 50, seen=next_stamp),), follow_delay_ms=50),
        "migration": lambda: plan_graduation(view, Migration(next_stamp, "late", "pumpswap")),
        "rot": lambda: plan_short_rot(decision, perp(),
                                      RotEvidence(next_stamp, "late", D(".3"), D(".4"), D(20), D(1), True, True)),
        "listing": lambda: plan_listing(view, ListingAnnouncement(next_stamp, "late", "okx", "mint", stamp(9000).ms),
                                       view.launch.instrument),
        "unlock": lambda: plan_unlock_short(decision, perp(), UnlockSchedule(next_stamp, "late", "mint",
                                                                            stamp(9000).ms, D(".05")),
                                                 ExchangeFlow(decision, "flow", "mint", True)),
        "wash": lambda: score_wash_volume(decision, previous, current, links,
                                         WashStatus(next_stamp, "late", True)),
        "bundler": lambda: track_bundler_overhang(view, BundlerProjection(next_stamp, "late", stamp(9000).ms)),
    }[kind]
    with pytest.raises(ValueError, match="future"):
        future()


def test_recorder_replays_batched_typed_tape(tmp_path):
    recorder = Recorder(tmp_path / "launches.jsonl")
    first, fill = clean(), stamp(200)
    batches = (batch(tick(first)), batch(tick(replace(first, decision=fill), quote(fill))))
    report = recorder.record_snapshot(first)
    for row in batches:
        recorder.append(row)
    assert list(recorder) == [ScoredSnapshot(first, report), *batches]
    assert replay(recorder.batches()).fills == replay(batches).fills
    assert replay(recorder.batches()).prefix_sha256 == replay(batches).prefix_sha256


@pytest.mark.parametrize("bad", [b"{}", b"{}\n", b'{"schema": "s", "schema": "s"}\n', b"NaN\n"])
def test_recorder_rejects_torn_or_invalid_rows(tmp_path, bad):
    path = tmp_path / "torn.jsonl"
    path.write_bytes(bad)
    with pytest.raises(ValueError, match="invalid recorder row 1"):
        list(Recorder(path))


def test_desk_stays_disarmed():
    assert MEME_DESK_LIVE_ARMED is LIVE_ORDER_CAPABLE is False
    assert PAPER_SHADOW_ONLY is True


def test_top_five_sell_uses_holder_frame_known_at_sale():
    entered = stamp(200)
    holders = Holders(stamp(300), "holders-at-sale", (("top", D(5)), ("lower", D(4))))
    sell = Sell(stamp(450, 101), "top-sell", "top", D(1))
    updated = Holders(stamp(700, 101), "new-balances", (("lower", D(4)),))
    after = clean(holders, sell, updated, decision=updated.at)
    assert not evaluate_exit_triggers(after).exit_required
    result = exit_ladder(plan_sniper(clean()), after, entered=entered, entry_price=D(1),
                         mark=D(1), peak=D(1), half_taken=False)
    assert result.reason == "dev_or_top5_sell"


def test_shadow_pending_copy_cancels_on_vetted_wallet_sale():
    buy = Buy(stamp(500, 101), "buy", "smart", D(1))
    view = clean(buy, decision=stamp(550, 101))
    signal = plan_wallet_copy(view, buy, wallets(), kol_roster=KOLRoster(stamp(), "roster", ("smart",)))
    sell = Sell(stamp(600, 101), "sell", "smart", D(1))
    # Make this a copy-only candidate so a separate M1 setup cannot consume the slot.
    view = replace(view, launch=replace(view.launch, earlier_success=False))
    runner = replay((
        batch(tick(view, signals=(signal,))),
        batch(tick(replace(view, decision=sell.at, events=view.events + (sell,)), quote(sell.at))),
    ))
    assert not runner.fills
    assert [reason for _, reason in runner.misses] == ["risk"]


def test_copy_drops_new_factory_labels_after_ranking():
    buy = Buy(stamp(500, 101), "buy", "smart", D(1))
    decision = stamp(550, 101)
    funding = FundingLink(stamp(300), "factory-funding", "known-factory", "smart")
    view = replace(clean(buy, funding, decision=decision), factory_seeds=("known-factory",))
    assert plan_wallet_copy(view, buy, wallets()) is None


def test_m4_vetoes_small_connected_holder_cluster():
    now = stamp(1000, 102)
    view = clean(
        FundingLink(stamp(), "link", "a", "b"),
        Holders(now, "holders", (("a", D(5)), ("b", D(5)))), decision=now,
    )
    assert not evaluate_exit_triggers(view).exit_required
    assert plan_graduation(view, Migration(now, "migration", "pumpswap")) is None


@pytest.mark.parametrize("decay", [False, True])
def test_shadow_factory_executes_only_while_measured_latency_qualifies(decay):
    view = replace(clean(Buy(stamp(), "bundle", "bundler", D("11"), bundle="factory")),
                   factory_seeds=("dev",))
    baseline = FactoryLatency(stamp(), "fast", (2_000,), (3_000,))
    fill, exit_at = stamp(200), stamp(500, 101)
    latest = FactoryLatency(fill, "slow", (3_000,), (3_000,)) if decay else None
    runner = replay((
        batch(tick(view, factory_latency=baseline)),
        batch(tick(replace(view, decision=fill), quote(fill), factory_latency=latest)),
        batch(tick(replace(view, decision=exit_at), quote(exit_at))),
    ))
    if decay:
        assert runner.fills == [] and runner.factory_blacklist == frozenset({"dev"})
    else:
        assert [(fill.strategy, fill.reason) for fill in runner.fills] == [
            ("M2", "entry"), ("M2", "factory_exit"),
        ]


def test_shadow_factory_inverse_filters_other_launchpads_and_copy():
    late = stamp(550, 101)
    factory = replace(clean(Buy(stamp(), "bundle", "bundler", D("11"), bundle="factory"),
                            decision=late, asset="factory"), factory_seeds=("dev",))
    buy = Buy(stamp(500, 101), "smart-buy", "smart", D(1))
    other = clean(buy, decision=late, chain="base", venue="clanker", asset="other")
    copy = plan_wallet_copy(other, buy, wallets())
    runner = replay((batch(tick(factory, factory_latency=FactoryLatency(stamp(), "slow", (3_000,), (3_000,))),
                           tick(other, signals=(copy,))),))
    assert runner.factory_blacklist == frozenset({"dev"})
    assert runner.summary()["pending_entries"] == 0


def test_snapshot_hash_is_stable_under_evidence_ordering():
    view = clean(FundingLink(stamp(), "link", "a", "b"), Social(stamp(), "social", "influencer"))
    reordered = replace(view, events=view.events[::-1])
    assert evaluate_exit_triggers(reordered) == evaluate_exit_triggers(view)

"""W70: the owner's switch account_snapshot (mainnet.MainnetVenue.real_account). OFF by default.

A pass read the whole account 15 times, 12 of them back to back before its first order: six requests and weight 66 a read. On, one
reading serves the reads made within ACCOUNT_SNAPSHOT_S of it while nothing has been sent and no new look was asked for.
Real stack_exec.run / hl_core_exec.cycle / MainnetVenue on the repo's stand-in exchange (tests/test_mainnet_e2e.World). Pinned:
  off     every call reads the exchange, as before (the default; nothing changes for a config that does not set the switch);
  on      the same orders, at the same sizes, under the same client ids, from under a third of the account reads;
  rejection   a new look (refresh) and anything sent always read again, so a limit still trips only on a second, fresh reading, and a
              bad print still does not trip;
  reduction   a FLATTEN and a tripped limit close everything with the switch on, exactly as with it off;
  idempotency the reading handed out is a copy: a caller changing it cannot change what the next caller is given."""
from __future__ import annotations

import pytest

from apex.desk.execution import Order
from apex.live import hl_core_exec as hx
from apex.live import mainnet as M
from tests.test_mainnet_e2e import ADDR, NOW, World, run, world  # noqa: F401  (world is a fixture)

ACCOUNT_READ_WEIGHT = 66          # clearinghouseState x2 (2 + 2), spot (2), userAbstraction, extraAgents, subAccounts (20 each)


def reads(w) -> list:
    """Counts the account readings from now on: one per main clearinghouseState request (each account_read makes exactly one)."""
    seen, real = [], w.post

    def post(url, json=None, timeout=None):
        if json.get("type") == "clearinghouseState" and not json.get("dex"):
            seen.append(1)
        return real(url, json=json, timeout=timeout)
    w.post = post
    return seen


def switch(on: bool) -> None:
    M._save(M.CONFIG, {**M._load(M.CONFIG), "account_snapshot": on})


def venue(w, clock=None) -> M.MainnetVenue:
    v = M.MainnetVenue(w, ADDR, 5000.0, w.post)
    if clock is not None:
        v.clock = clock
    return v


def test_it_ships_off_and_is_one_of_the_owners_switches(world):
    assert M.DEFAULTS["account_snapshot"] is False and "account_snapshot" in M.SWITCHES and M.ACCOUNT_SNAPSHOT_S == 1.0
    assert venue(world).snapshot is False
    assert M.set_config({"account_snapshot": True})["account_snapshot"] is True and venue(world).snapshot is True
    with pytest.raises(ValueError):
        M.set_config({"account_snapshot": "true"})          # only the JSON value true, as every switch
    M._save(M.CONFIG, {**M._load(M.CONFIG), "account_snapshot": 1})
    assert venue(world).snapshot is False


def test_off_every_call_reads_the_exchange_as_before(world):
    n = reads(world)
    v = venue(world)
    for _ in range(5):
        v.real_account()
    v.account()
    v.limit_equity()
    assert len(n) == 7 and v._snap is None


def test_on_a_pass_sends_the_same_orders_from_under_a_third_of_the_account_reads(world, tmp_path, monkeypatch):
    n = reads(world)
    off = run(world, NOW)
    off_reads, off_sent = len(n), [dict(x) for x in world.sent]
    assert off["status"] == "traded" and off["failed"] == 0 and off_reads >= 12
    # the same book again, flat, from a fresh folder: only the switch differs
    monkeypatch.chdir(tmp_path / "..")
    w2 = World()
    w2.said = []
    work = tmp_path / "on"
    (work / "state/fund/hl_shadow").mkdir(parents=True)
    monkeypatch.chdir(work)
    from tests.test_mainnet_e2e import HOST, targets
    targets(NOW)
    M._save(M.ARMED, {"at": "now", "host": HOST})
    M.BOOK.mkdir(parents=True, exist_ok=True)
    switch(True)
    n2 = reads(w2)
    on = run(w2, NOW)
    assert on["status"] == "traded" and on["failed"] == 0
    assert w2.sent == off_sent and w2.pos == world.pos               # the same orders, sizes and client ids; the same book after
    assert len(n2) * 3 <= off_reads and len(n2) <= 4
    assert len(n2) * ACCOUNT_READ_WEIGHT * 2 <= off_reads * ACCOUNT_READ_WEIGHT      # the request weight of the account reads at least halves


def test_on_a_reading_is_handed_out_again_only_while_it_is_young_and_nothing_was_sent_or_asked_anew(world):
    switch(True)
    t = [100.0]
    n = reads(world)
    v = venue(world, clock=lambda: t[0])
    first = v.real_account()
    assert v.real_account() == first and v.account()[1] == first[1] and len(n) == 1
    t[0] += M.ACCOUNT_SNAPSHOT_S                                     # at the limit: still the same reading
    v.real_account()
    assert len(n) == 1
    t[0] += 0.001                                                    # past it: read again
    v.real_account()
    assert len(n) == 2
    v.refresh()                                                      # a new look was asked for (the second look before a limit trips)
    v.real_account()
    assert len(n) == 3
    t[0] -= 50.0                                                     # a clock that went back is never taken for a young reading
    v.real_account()
    assert len(n) == 4


def test_on_anything_sent_makes_the_next_reading_a_new_one(world):
    switch(True)
    n = reads(world)
    v = venue(world)
    v.real_account()
    f = v.submit(Order("BTC", 1, 0.001, False, 100000.0, "0x" + "1" * 32))
    assert f.ok and len(n) == 1                                      # its margin check took the reading under a second old (margin_use
    k = len(n)                                                       # itself keeps one for MARGIN_TTL_S, 5 s, and adds each order sent)
    eq, pos, _ = v.real_account()
    assert len(n) == k + 1 and pos == {"BTC": 0.001}                 # the fill is seen: never the reading from before the order
    v.real_account()
    assert len(n) == k + 1


def test_on_the_reading_handed_out_is_a_copy(world):
    switch(True)
    world.pos = {"BTC": 0.01}
    v = venue(world)
    _, pos, _ = v.real_account()
    pos["BTC"] = 999.0
    pos["ETH"] = 1.0
    assert v.real_account()[1] == {"BTC": 0.01} and v._held == {"BTC": 0.01}


@pytest.mark.parametrize("on", [False, True])
def test_a_bad_print_does_not_trip_and_a_real_loss_trips_on_a_second_fresh_reading(world, monkeypatch, on):
    """hl_core_exec.confirmed_halt: the first look may be the reading the pass already holds; the look that confirms is always new."""
    switch(on)
    world.pos = {"BTC": 0.01}
    st = {"peak": 5000.0, "day": str(NOW.date()), "day_start": 5000.0}
    v = venue(world)
    v.real_account()                                                 # the reading the pass holds: healthy
    script = iter([4000.0, 5000.0])                                  # one bad print (a 20 % fall), then the truth

    def equity_then(n):
        world.equity = next(script, 5000.0)
    n = reads(world)
    real_post = world.post

    def post(url, json=None, timeout=None):
        if json.get("type") == "clearinghouseState" and not json.get("dex"):
            equity_then(None)
        return real_post(url, json=json, timeout=timeout)
    world.post = v._post = post
    v._stale()
    assert hx.confirmed_halt(v, M.NoSpot(M.BOOK), 40.0, st, str(NOW.date()), pause=lambda s: None, max_dd=0.10, max_day=0.03) is None
    assert not st.get("tripped") and len(n) >= 2                     # the bad print was looked at twice, the second time anew
    world.equity = 4000.0
    script = iter([4000.0] * 10)
    v._stale()
    k = len(n)
    why = hx.confirmed_halt(v, M.NoSpot(M.BOOK), 40.0, st, str(NOW.date()), pause=lambda s: None, max_dd=0.10, max_day=0.03)
    assert why and "drawdown" in why and st["tripped"] == why and len(n) >= k + 2


@pytest.mark.parametrize("on", [False, True])
def test_a_flatten_closes_everything_with_the_switch_on_as_with_it_off(world, on):
    switch(on)
    assert run(world, NOW)["status"] == "traded" and world.pos
    M.FLATTEN.write_text("", encoding="utf-8")
    out = run(world, NOW + hx.pd.Timedelta(minutes=5), limits_only=True)
    assert out["status"] == "flattened" and world.pos == {} and all(o["reduce_only"] for o in out["orders"])


@pytest.mark.parametrize("on", [False, True])
def test_under_halt_nothing_opens_and_reductions_still_go(world, on):
    switch(on)
    assert run(world, NOW)["status"] == "traded"
    held = dict(world.pos)
    M.HALT.write_text("", encoding="utf-8")
    v = venue(world)
    v.real_account()
    assert not v.submit(Order("SOL", 1, 0.1, False, 150.0, "0x" + "2" * 32)).ok                    # an opening: refused
    coin, q = next(iter(held.items()))
    f = v.submit(Order(coin, -1 if q > 0 else 1, abs(q) / 2, True, float(world.mids[coin]), "0x" + "3" * 32))
    assert f.ok and abs(world.pos[coin]) < abs(q)                                                   # a reduction: sent

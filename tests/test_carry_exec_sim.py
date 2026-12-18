"""The pair executor end to end against the deterministic two-venue simulator (apex/carry_exec/sim.py): legging, partial fills, resets,
slow requests, crashes between the journal and the venue, kill switches, caps, reconcile, baseline coins, FX, the carry book's
targets, and a seeded property sweep of all of it at once. No network, no keys, no live orders."""
from __future__ import annotations

import json
import random
from decimal import Decimal as Dm
from pathlib import Path

import pytest

from apex.carry_exec import engine as E
from apex.carry_exec import executor as X
from apex.carry_exec import gate
from apex.carry_exec import sim as S
from apex.fund import carry_forward_book as cfb


class Crash(Exception):
    """The process dies here (power cut, kill -9): nothing after this line runs, the files stay as they are."""


def world(seed=0, coins=("ZRO",), bn=None, hl=None, usdt="5000", bases=None, fee_in_base=True, fx="1.0012"):
    clock = S.SimClock()
    m = S.SimMarket({c: S.CoinSim(mid=Dm("4.0") if c == "ZRO" else Dm("1.5")) for c in coins}, fx=Dm(fx), seed=seed)
    bal = {"USDT": Dm(usdt)}
    bal.update({k: Dm(v) for k, v in (bases or {}).items()})
    b = S.SimBinance(m, clock, seed=seed * 7 + 1, faults=bn, balances=bal, fee_in_base=fee_in_base)
    h = S.SimHyperliquid(m, clock, seed=seed * 7 + 2, faults=hl)
    return clock, m, b, h


def make(d, clock, bn, hl, targets, cfg=None, rc=None, hooks=None, stream=None, books=None):
    coins = tuple(sorted(bn.m.coins))
    rc = rc or X.RunConfig(coins=coins, lock_stale_ms=30_000)
    tf = targets if callable(targets) else (lambda wall: None if targets.get("__stale__") else {c: Dm(v) for c, v in targets.items()})
    return X.PairExecutor(Path(d), cfg or E.Config(), rc, bn, hl, tf, clock.wall_ms, clock.mono_ms, clock.sleep, log=lambda s: None,
                          hooks=hooks, stream=stream, books=books)


def passes(ex, clock, m, n, step=20_000, move=True):
    reps = []
    for _ in range(n):
        rep = ex.run_pass()
        assert rep["invariants"] == [], rep["invariants"]
        reps.append(rep)
        if move:
            m.step()
        clock.advance(step)
    return reps


def no_repeats(bn, hl):
    assert bn.duplicates() == {} and hl.duplicates() == {}, (bn.duplicates(), hl.duplicates())
    assert all(n == 1 for n in bn.executions.values()) and all(n == 1 for n in hl.executions.values())
    assert bn.oversell_attempts == 0 and hl.flip_attempts == 0


def value(ex, coin, m):
    p = ex.pairs.get(coin) or E.Pair(coin)
    return p.spot * m.coins[coin].mid / m.fx, -p.perp * m.hl_mid(coin)


def flat(ex, coin, m, dust=Dm("20")):
    sv, pv = value(ex, coin, m)
    return sv <= dust and pv <= dust


def venue_matches_book(ex, bn, hl, base0=Dm(0)):
    for c, p in ex.pairs.items():
        b = base0.get(c, Dm(0)) if isinstance(base0, dict) else base0
        assert abs(bn.free.get(c, Dm(0)) - b - p.spot) < Dm("1e-6"), (c, bn.free.get(c), p.spot)
        assert hl.pos.get(c, Dm(0)) == p.perp, (c, hl.pos.get(c), p.perp)


# ------------------------------------------------------------------------------------------------ the normal path
def test_builds_to_target_hedged_with_no_repeated_id(tmp_path):
    clock, m, bn, hl = world()
    ex = make(tmp_path, clock, bn, hl, {"ZRO": "800"})
    passes(ex, clock, m, 6)
    sv, pv = value(ex, "ZRO", m)
    assert Dm("700") < sv <= Dm("800") and abs(sv - pv) / pv < Dm("0.01")
    assert E.is_hedged(ex.pairs["ZRO"], ex.mk.coins["ZRO"], ex.mk.fx, ex.cfg)
    no_repeats(bn, hl)
    venue_matches_book(ex, bn, hl)
    st = json.loads((tmp_path / X.STATUS).read_text())
    assert st["pairs"]["ZRO"]["status"] == E.HELD and st["live_order_capable"] is False and st["env"] == "testnet"


def test_journal_replay_rebuilds_the_live_state(tmp_path):
    clock, m, bn, hl = world(bn=S.Faults(partial=0.5), hl=S.Faults(partial=0.5))
    ex = make(tmp_path, clock, bn, hl, {"ZRO": "800"})
    passes(ex, clock, m, 8)
    pairs, base, ids = X.replay(X.Journal(tmp_path / X.JOURNAL).read(), ex.cfg)
    for c, p in ex.pairs.items():
        q = pairs[c]
        assert (q.spot, q.perp, q.seq, q.clip, q.pending, q.broken) == (p.spot, p.perp, p.seq, p.clip, p.pending, p.broken)
    assert ids == ex.cloids


def test_torn_journal_tail_is_skipped(tmp_path):
    j = X.Journal(tmp_path / X.JOURNAL)
    j.append({"k": "start", "wall": 1})
    with open(tmp_path / X.JOURNAL, "ab") as f:
        f.write(b'{"k": "intent", "cloid": "0x')                          # a power cut mid-line
    assert [r["k"] for r in j.read()] == ["start"]
    j.append({"k": "event", "event": "X"})                                 # the next line never joins the torn one
    assert [r["k"] for r in j.read()] == ["start", "event"]


# ------------------------------------------------------------------------------------------------ legging
def test_a_refused_hedge_breaks_the_pair_and_the_lead_is_unwound(tmp_path):
    clock, m, bn, hl = world(hl=S.Faults(reject=1.0))
    ex = make(tmp_path, clock, bn, hl, {"ZRO": "400"}, cfg=E.Config(first_leg=E.BN))
    reps = passes(ex, clock, m, 2)
    evs = [e["event"] for r in reps for e in r["events"]]
    assert "BROKEN" in evs
    assert flat(ex, "ZRO", m) and hl.pos.get("ZRO", 0) == 0
    roles = [(o["venue"], o["role"]) for r in reps for o in r["orders"]]
    assert (E.BN, E.LEAD) in roles and (E.BN, E.UNWIND) in roles
    assert sum(1 for v, r in roles if v == E.HL and r == E.HEDGE) == ex.cfg.max_hedge_attempts
    # the coin cools down after a broken episode: no churn into the same failure
    assert passes(ex, clock, m, 3)[-1]["orders"] == []
    no_repeats(bn, hl)


def test_legging_window_unwinds_when_the_hedge_venue_is_slow_to_answer(tmp_path):
    clock, m, bn, hl = world()
    ex = make(tmp_path, clock, bn, hl, {"ZRO": "400"}, cfg=E.Config(first_leg=E.BN, max_legging_ms=3000))
    ex.start()                                                             # the start reads both venues (baseline) and needs them up
    hl.faults.down = True                                                  # the hedge cannot even be sent
    rep = ex.run_pass()
    assert rep["invariants"] == []
    assert [o["role"] for o in rep["orders"]] == []                        # HL down: no clip starts at all (openings need both)
    hl.faults.down = False
    hl.faults.reset_before = 1.0                                           # HL now loses every request: the hedge stays unknown
    rep = ex.run_pass()
    assert any(o["role"] == E.LEAD for o in rep["orders"]) and ex.pairs["ZRO"].pending
    hl.faults.reset_before = 0.0
    clock.advance(90_000)                                                  # past HL's expiry proof: the hedge is UNSENT
    rep = ex.run_pass()
    assert any(e["event"] == "BROKEN" for e in rep["events"])
    assert flat(ex, "ZRO", m) and rep["invariants"] == []
    no_repeats(bn, hl)


def test_partial_fills_on_both_legs_stay_within_one_clip(tmp_path):
    clock, m, bn, hl = world(bn=S.Faults(partial=0.8), hl=S.Faults(partial=0.8))
    ex = make(tmp_path, clock, bn, hl, {"ZRO": "800"})
    passes(ex, clock, m, 12)
    assert E.is_hedged(ex.pairs["ZRO"], ex.mk.coins["ZRO"], ex.mk.fx, ex.cfg)
    sv, _ = value(ex, "ZRO", m)
    assert sv > Dm("600")
    no_repeats(bn, hl)
    venue_matches_book(ex, bn, hl)


# ------------------------------------------------------------------------------------------------ idempotency across crashes and resets
def test_crash_after_send_is_looked_up_not_resent(tmp_path):
    clock, m, bn, hl = world()
    sent = []

    def die(it, out):
        sent.append((it.cloid, out.state))
        raise Crash()

    ex = make(tmp_path, clock, bn, hl, {"ZRO": "400"}, hooks={"after_send": die})
    with pytest.raises(Crash):
        ex.run_pass()
    cloid = sent[0][0]
    venue = hl if cloid.startswith("0x") else bn
    assert venue.executions[cloid] == 1                                    # it executed; its answer never reached the journal
    recs = X.Journal(tmp_path / X.JOURNAL).read()
    assert [r["k"] for r in recs if r.get("cloid") == cloid] == ["intent"]
    clock.advance(31_000)                                                  # the dead process's lock goes stale
    ex2 = make(tmp_path, clock, bn, hl, {"ZRO": "400"})
    rep = ex2.run_pass()
    assert rep["lookups"][0]["cloid"] == cloid and rep["lookups"][0]["state"] == E.DONE
    assert venue.sends[cloid] == 1                                         # looked up, never sent again
    passes(ex2, clock, m, 3)
    assert E.is_hedged(ex2.pairs["ZRO"], ex2.mk.coins["ZRO"], ex2.mk.fx, ex2.cfg)
    no_repeats(bn, hl)
    venue_matches_book(ex2, bn, hl)


def test_crash_after_the_intent_before_the_send_is_proven_unsent_then_retried_under_a_new_id(tmp_path):
    clock, m, bn, hl = world()
    seen = []

    def die(it):
        seen.append(it.cloid)
        raise Crash()

    ex = make(tmp_path, clock, bn, hl, {"ZRO": "400"}, cfg=E.Config(first_leg=E.HL), hooks={"after_intent": die})
    with pytest.raises(Crash):
        ex.run_pass()
    assert hl.sends[seen[0]] == 0
    clock.advance(31_000)
    ex2 = make(tmp_path, clock, bn, hl, {"ZRO": "400"}, cfg=E.Config(first_leg=E.HL))
    rep = ex2.run_pass()
    assert rep["lookups"][0]["state"] == E.UNKNOWN and rep["orders"] == []   # inside HL's expiry: cannot be called unsent yet
    clock.advance(60_000)
    rep = ex2.run_pass()
    assert rep["lookups"][0]["state"] == E.UNSENT
    assert rep["orders"] and all(o["cloid"] != seen[0] for o in rep["orders"])
    no_repeats(bn, hl)


def test_binance_reset_after_execution_is_found_by_lookup(tmp_path):
    clock, m, bn, hl = world(bn=S.Faults(reset_after=1.0))
    ex = make(tmp_path, clock, bn, hl, {"ZRO": "400"}, cfg=E.Config(first_leg=E.BN))
    rep = ex.run_pass()
    lead = rep["orders"][0]
    assert lead["venue"] == E.BN and lead["state"] == E.DONE and Dm(lead["filled"]) > 0    # settled by the inline lookup
    assert bn.sends[lead["cloid"]] == 1
    bn.faults.reset_after = 0.0
    passes(ex, clock, m, 3)
    no_repeats(bn, hl)
    venue_matches_book(ex, bn, hl)


def test_a_slow_binance_request_is_never_called_unsent_inside_recv_window(tmp_path):
    clock, m, bn, hl = world(bn=S.Faults(delay=1.0))
    ex = make(tmp_path, clock, bn, hl, {"ZRO": "400"}, cfg=E.Config(first_leg=E.BN))
    rep = ex.run_pass()
    lead = rep["orders"][0]
    assert lead["state"] == E.DONE and Dm(lead["filled"]) > 0              # it arrived late and was found, not given up on
    assert bn.executions[lead["cloid"]] == 1 and bn.sends[lead["cloid"]] == 1
    bn.faults.delay = 0.0
    passes(ex, clock, m, 3)
    no_repeats(bn, hl)


# ------------------------------------------------------------------------------------------------ kill switches, caps, reconcile
def test_halt_stops_openings_flatten_closes_and_holds_flat(tmp_path):
    clock, m, bn, hl = world()
    ex = make(tmp_path, clock, bn, hl, {"ZRO": "800"})
    (tmp_path / X.HALT).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / X.HALT).write_text("owner")
    assert all(r["orders"] == [] for r in passes(ex, clock, m, 2))
    (tmp_path / X.HALT).unlink()
    passes(ex, clock, m, 4)
    assert not flat(ex, "ZRO", m)
    (tmp_path / X.HALT).write_text("owner")
    (tmp_path / X.FLATTEN).write_text("owner")
    passes(ex, clock, m, 5)
    assert flat(ex, "ZRO", m) and abs(hl.pos.get("ZRO", 0)) * m.hl_mid("ZRO") <= 20
    (tmp_path / X.FLATTEN).unlink()
    assert all(r["orders"] == [] for r in passes(ex, clock, m, 2))         # HALT still on: nothing reopens
    no_repeats(bn, hl)


def test_caps_hold_over_many_passes(tmp_path):
    clock, m, bn, hl = world(coins=("ZRO", "LDO", "ETHFI"), usdt="20000")
    m.coins["ETHFI"].mid = Dm("2.5")
    hl.account_value = Dm("20000")
    cfg = E.Config(pair_cap_usdc=Dm("600"), total_cap_usdc=Dm("1000"), max_pairs=2, clip_usdc=Dm("150"))
    ex = make(tmp_path, clock, bn, hl, {"ZRO": "5000", "LDO": "5000", "ETHFI": "5000"}, cfg=cfg)
    for _ in range(15):
        passes(ex, clock, m, 1, move=False)
        vals = {c: value(ex, c, m)[0] for c in ("ZRO", "LDO", "ETHFI")}
        assert all(v <= Dm("600") for v in vals.values())
        assert sum(vals.values()) <= Dm("1000")
        assert sum(1 for v in vals.values() if v > 20) <= 2
    no_repeats(bn, hl)


def test_reconcile_mismatch_blocks_openings_but_flatten_still_goes(tmp_path):
    clock, m, bn, hl = world()
    ex = make(tmp_path, clock, bn, hl, {"ZRO": "400"})
    passes(ex, clock, m, 3)
    bn.free["ZRO"] += Dm("30")                                            # someone else's coins land on the account
    hl.pos["ZRO"] -= Dm("5")                                              # and a foreign perp fill
    rep = ex.run_pass()
    assert ex.findings and any("reconcile" in b for b in ex.mk.blockers)
    st = json.loads((tmp_path / X.STATUS).read_text())
    assert st["findings"]
    (tmp_path / X.FLATTEN).write_text("owner")
    passes(ex, clock, m, 4, move=False)
    p = ex.pairs["ZRO"]
    assert p.spot * m.coins["ZRO"].mid <= 20                               # the book's own pair is closed
    assert bn.free["ZRO"] >= Dm("29")                                      # the foreign coins were not sold
    assert any(r.get("event") == "RECONCILE_MISMATCH" for r in X.Journal(tmp_path / X.JOURNAL).read())


def test_rebaseline_accepts_a_mismatch_only_when_nothing_is_in_flight(tmp_path):
    clock, m, bn, hl = world()
    ex = make(tmp_path, clock, bn, hl, {"ZRO": "400"})
    passes(ex, clock, m, 3)
    bn.free["ZRO"] += Dm("30")
    ex.run_pass()
    assert ex.findings
    (tmp_path / X.REBASELINE).write_text("owner")
    ex.run_pass()
    assert not ex.findings and not (tmp_path / X.REBASELINE).exists()
    assert ex.baseline["bn"]["ZRO"] == Dm("30")
    pairs, base, _ = X.replay(X.Journal(tmp_path / X.JOURNAL).read(), ex.cfg)
    assert base["bn"]["ZRO"] == Dm("30")                                   # a restart keeps the owner's baseline
    (tmp_path / X.FLATTEN).write_text("owner")
    passes(ex, clock, m, 4)
    assert flat(ex, "ZRO", m) and bn.free["ZRO"] >= Dm("30")             # the accepted coins are never sold


def test_coins_already_on_the_account_are_never_sold(tmp_path):
    clock, m, bn, hl = world(bases={"ZRO": "100"})
    ex = make(tmp_path, clock, bn, hl, {"ZRO": "400"})
    passes(ex, clock, m, 3)
    (tmp_path / X.FLATTEN).write_text("owner")
    passes(ex, clock, m, 5)
    assert bn.free["ZRO"] >= Dm("100") and flat(ex, "ZRO", m)
    venue_matches_book(ex, bn, hl, base0=Dm("100"))
    no_repeats(bn, hl)


def test_an_hl_account_holding_the_universe_refuses_to_start(tmp_path):
    clock, m, bn, hl = world()
    hl.pos["ZRO"] = Dm("-3")
    with pytest.raises(gate.GateRefused, match="already holds"):
        make(tmp_path, clock, bn, hl, {"ZRO": "400"}).run_pass()


def test_one_executor_per_state_folder_and_a_stale_lock_is_taken_over(tmp_path):
    clock, m, bn, hl = world()
    a = make(tmp_path, clock, bn, hl, {"ZRO": "400"})
    a.run_pass()
    with pytest.raises(gate.GateRefused, match="another executor"):
        make(tmp_path, clock, bn, hl, {"ZRO": "400"}).run_pass()
    clock.advance(31_000)                                                  # a's heartbeat stops (it died)
    make(tmp_path, clock, bn, hl, {"ZRO": "400"}).run_pass()


def test_stale_targets_hold_and_reductions_still_go(tmp_path):
    clock, m, bn, hl = world()
    t = {"ZRO": "400"}
    ex = make(tmp_path, clock, bn, hl, t)
    passes(ex, clock, m, 3)
    t["__stale__"] = "1"
    held = ex.pairs["ZRO"].spot
    assert all(r["orders"] == [] for r in passes(ex, clock, m, 2))
    assert ex.pairs["ZRO"].spot == held
    (tmp_path / X.FLATTEN).write_text("owner")
    passes(ex, clock, m, 4)
    assert flat(ex, "ZRO", m)


# ------------------------------------------------------------------------------------------------ FX
def test_fx_out_of_band_or_jumping_blocks_openings(tmp_path):
    clock, m, bn, hl = world(fx="1.08")
    ex = make(tmp_path, clock, bn, hl, {"ZRO": "400"})
    rep = ex.run_pass()
    assert rep["orders"] == [] and "fx" in rep["decisions"][-1]["reason"]
    clock2, m2, bn2, hl2 = world(fx="1.0012")
    ex2 = make(tmp_path / "b", clock2, bn2, hl2, {"ZRO": "400"})
    ex2.run_pass()
    m2.fx = Dm("1.0100")                                                  # +88 bp in one pass
    clock2.advance(20_000)
    rep = ex2.run_pass()
    assert rep["orders"] == [] and any("jumped" in e for e in ex2.mk.fx_errors)


def test_production_never_uses_a_fixed_fx_rate(tmp_path):
    clock, m, bn, hl = world()
    cfg = E.Config(env=gate.PRODUCTION)
    g = gate.Grant(gate.PRODUCTION, "h", Dm("5000"), Dm("1000"), "", False)
    with pytest.raises(gate.GateRefused, match="fixed"):
        X.PairExecutor(tmp_path, cfg, X.RunConfig(coins=("ZRO",), fx_fixed=Dm("1")), bn, hl, lambda w: {}, clock.wall_ms, clock.mono_ms,
                       clock.sleep, grant=g)
    with pytest.raises(gate.GateRefused, match="caps"):
        X.check_caps(E.Config(env=gate.PRODUCTION, total_cap_usdc=Dm("6000")), g)
    with pytest.raises(gate.GateRefused):
        X.check_caps(E.Config(total_cap_usdc=gate.TESTNET_HARD_CAP_USDC + 1), None)


# ------------------------------------------------------------------------------------------------ targets from the carry book
def _carry_state(tmp_path, t_ms, positions):
    st = cfb.new_state(t_ms)
    st["sleeves"]["CC_BX"]["last_tick_ms"] = t_ms
    st["sleeves"]["CC_BX"]["positions"] = positions
    p = tmp_path / "book_state.json"
    p.write_bytes(cfb.dump_state(st))
    return p


def test_targets_follow_the_paper_carry_books_selection(tmp_path):
    t = 1_795_654_800_000
    pos = {"ZRO": {"status": "open", "target_spot_usdc": Dm("20000")}, "LDO": {"status": "exiting", "target_spot_usdc": Dm("20000")},
           "PEPE": {"status": "open", "target_spot_usdc": Dm("20000")}}
    p = _carry_state(tmp_path, t, pos)
    rc = X.RunConfig(coins=("ZRO", "LDO"), carry_scale=Dm("0.02"))
    assert X.carry_targets(p, t + 3_600_000, rc) == {"ZRO": Dm("400"), "LDO": Dm("0")}      # PEPE is outside the universe
    assert X.carry_targets(p, t + 4 * 3_600_000, rc) is None                               # older than 3 h: hold
    assert X.carry_targets(tmp_path / "missing.json", t, rc) is None
    (tmp_path / "bad.json").write_text("{not json")
    assert X.carry_targets(tmp_path / "bad.json", t, rc) is None


# ------------------------------------------------------------------------------------------------ the user-data stream
class FakeStream:
    def __init__(self):
        self.q, self.up, self.reconnects = [], True, 0

    def poll(self):
        out, self.q = self.q, []
        return out

    def stop(self):
        pass


def test_a_foreign_order_in_the_user_stream_blocks_openings(tmp_path):
    clock, m, bn, hl = world()
    s = FakeStream()
    ex = make(tmp_path, clock, bn, hl, {"ZRO": "800"}, stream=s)
    passes(ex, clock, m, 1)
    s.q.append({"cloid": ex.cloids and sorted(ex.cloids)[0], "symbol": "ZROUSDT"})            # one of ours: nothing happens
    s.q.append({"cloid": "web_8d3c", "symbol": "ZROUSDT"})                                   # a hand order on the account
    rep = ex.run_pass()
    assert rep["orders"] == [] and any("foreign" in b for b in ex.mk.blockers)


# ------------------------------------------------------------------------------------------------ the property sweep
def _scenario(seed: int, d: Path, n_passes: int = 40):
    rng = random.Random(seed)
    pick = lambda *xs: rng.choice(xs)
    bn_f = S.Faults(reset_before=pick(0, .05, .2), reset_after=pick(0, .05, .2), delay=pick(0, .1), reject=pick(0, .1, .3),
                    partial=pick(0, .3, .7), empty=pick(0, .1), lookup_fail=pick(0, .1), read_fail=pick(0, .05, .4))
    hl_f = S.Faults(reset_before=pick(0, .05), reset_after=pick(0, .05, .2), delay=pick(0, .1), reject=pick(0, .1, .3),
                    partial=pick(0, .3, .7), empty=pick(0, .1), lookup_fail=pick(0, .1), read_fail=pick(0, .05))
    zro0 = pick("0", "25")
    clock, m, bn, hl = world(seed, ("ZRO", "LDO"), bn=bn_f, hl=hl_f, bases={"ZRO": zro0})
    cfg = E.Config(first_leg=pick("auto", E.BN, E.HL), clip_usdc=Dm(pick("100", "200")), max_legging_ms=pick(5000, 15000))
    targets = {"ZRO": "600", "LDO": "300"}
    crash = {"at": None}

    def h_intent(it):
        if crash["at"] == "after_intent":
            crash["at"] = None
            raise Crash()

    def h_send(it, out):
        if crash["at"] == "after_send":
            crash["at"] = None
            raise Crash()

    hooks = {"after_intent": h_intent, "after_send": h_send}
    ex = make(d, clock, bn, hl, targets, cfg=cfg, hooks=hooks)
    crashes = 0
    for i in range(n_passes):
        r = rng.random()
        if r < 0.06:
            (d / X.HALT).write_text("x")
        elif r < 0.12 and (d / X.HALT).exists():
            (d / X.HALT).unlink()
        elif r < 0.16:
            (d / X.FLATTEN).write_text("x")
        elif r < 0.24 and (d / X.FLATTEN).exists():
            (d / X.FLATTEN).unlink()
        if rng.random() < 0.15:
            targets[pick("ZRO", "LDO")] = pick("0", "200", "600", "900")
        if rng.random() < 0.12:
            crash["at"] = pick("after_intent", "after_send")
        try:
            rep = ex.run_pass()
        except Crash:
            crashes += 1
            clock.advance(31_000)
            ex = make(d, clock, bn, hl, targets, cfg=cfg, hooks=hooks)
            continue
        except S.B.TransportError:
            assert not ex.started                                          # only the start's baseline read may raise; run() retries it
            clock.advance(20_000)
            continue
        assert rep["invariants"] == [], (seed, i, rep["invariants"])
        no_repeats(bn, hl)
        m.step()
        clock.advance(20_000)
    # calm the venues, flatten, and the book and both venues must end flat and in agreement
    bn.faults, hl.faults = S.Faults(), S.Faults()
    crash["at"] = None
    (d / X.FLATTEN).write_text("x")
    for _ in range(30):
        rep = ex.run_pass()
        assert rep["invariants"] == [], (seed, "flatten", rep["invariants"])
        clock.advance(20_000)
    for c in ("ZRO", "LDO"):
        assert flat(ex, c, m), (seed, c, ex.pairs.get(c))
        assert not (ex.pairs.get(c) or E.Pair(c)).pending
    venue_matches_book(ex, bn, hl, base0={"ZRO": Dm(zro0)})
    assert bn.free.get("ZRO", Dm(0)) >= Dm(zro0)                         # the coins that were there before were never sold
    no_repeats(bn, hl)
    return crashes


@pytest.mark.parametrize("seed", range(24))
def test_property_sweep_faults_crashes_and_switches(tmp_path, seed):
    """Every seed draws its own fault rates on both venues, lead policy, clip size and legging window, and toggles HALT, FLATTEN,
    targets and crashes at random. After every pass: I1-I4 hold, no client id was sent twice or executed twice, no spot oversell
    and no perp flip was ever attempted. At the end, with the venues calm and FLATTEN on, everything is flat and matches the venues."""
    _scenario(seed, tmp_path)


@pytest.mark.parametrize("seed", [114, 144, 266, 366])
def test_property_sweep_regressions(tmp_path, seed):
    """Seeds a wider local sweep (300 seeds x 60 passes) once failed on: a clip starting from a dust residual (seed 16, 40 passes: it is
    one of the 24 seeds of test_property_sweep_faults_crashes_and_switches above, run identically there), and FLATTEN leaving a real
    short beside a dust spot (114, 144, 266, 366). Kept at their original length."""
    _scenario(seed, tmp_path, n_passes=60)


# ------------------------------------------------------------------------------------------------ WS book cache (PR #5)
from apex.carry_exec import ws_book_cache as W  # noqa: E402


def _seq():
    n = [0]

    def nxt():
        n[0] += 1
        return n[0]
    return nxt


def warm(cache, bn, hl, coins, seq):
    """Fill the cache the way the feeds would: Binance depth20 per coin and a USDCUSDT bookTicker, HL l2Book per coin."""
    cache.set_up(E.BN, True)
    cache.set_up(E.HL, True)
    for c in coins:
        assert cache.put(E.BN, f"{c}USDT", W.DEPTH, bn.book(c, f"{c}USDT"), seq=seq())
        assert cache.put(E.HL, c, W.DEPTH, hl.book(c), exch_ms=hl.clock.wall)
    assert cache.put(E.BN, "USDCUSDT", W.BBO, bn.book("USDC", "USDCUSDT"), seq=seq())
    bn.book_reads = hl.book_reads = 0


def test_parsers_take_exact_decimals_and_refuse_bad_books():
    depth = {"stream": "zrousdt@depth20@100ms", "data": {"lastUpdateId": 160, "bids": [["4.0010", "12.5"], ["4.0000", "3"]],
                                                         "asks": [["4.0020", "7"]]}}
    sym, kind, book, seq = W.parse_bn_combined(depth, 777)
    assert (sym, kind, seq, book.recv_ms) == ("ZROUSDT", W.DEPTH, 160, 777)
    assert book.bids[0] == (Dm("4.0010"), Dm("12.5")) and isinstance(book.asks[0][0], Dm) and book.exch_ms is None
    bbo = {"stream": "zrousdt@bookTicker", "data": {"u": 400900217, "s": "ZROUSDT", "b": "4.001", "B": "31.21", "a": "4.002", "A": "40.66"}}
    sym, kind, book, seq = W.parse_bn_combined(bbo, 5)
    assert (sym, kind, seq) == ("ZROUSDT", W.BBO, 400900217) and book.mid == Dm("4.0015")
    assert W.parse_bn_combined({"result": None, "id": 1}, 5) is None
    assert W.parse_bn_combined({"stream": "zrousdt@trade", "data": {}}, 5) is None
    for bad in ({**depth, "data": {**depth["data"], "bids": [["NaN", "1"]]}},
                {**depth, "data": {**depth["data"], "bids": [["4.003", "1"]]}},                 # crossed
                {**depth, "data": {**depth["data"], "asks": [["4.002", "0"]]}},                 # an empty level
                {**depth, "data": {**depth["data"], "lastUpdateId": "160"}},
                {**depth, "data": {**depth["data"], "lastUpdateId": True}},
                {**bbo, "data": {**bbo["data"], "s": "LDOUSDT"}},
                {**bbo, "data": {**bbo["data"], "b": None}}):
        with pytest.raises(E.DataError):
            W.parse_bn_combined(bad, 5)
    hl = {"channel": "l2Book", "data": {"coin": "ZRO", "time": 1_795_654_800_123,
                                        "levels": [[{"px": "4.01", "sz": "10", "n": 1}], [{"px": "4.02", "sz": "11", "n": 2}]]}}
    coin, book, t = W.parse_hl_l2(hl, 9)
    assert (coin, t, book.recv_ms, book.exch_ms) == ("ZRO", 1_795_654_800_123, 9, 1_795_654_800_123) and book.bids[0][0] == Dm("4.01")
    assert W.parse_hl_l2({"channel": "pong"}, 9) is None
    with pytest.raises(E.DataError):
        W.parse_hl_l2({"channel": "l2Book", "data": {**hl["data"], "time": 0}}, 9)


def test_cache_serves_only_fresh_in_order_books_from_a_connected_feed():
    clock, m, bn, hl = world()
    c = W.BookCache()
    b0 = bn.book("ZRO", "ZROUSDT")
    assert not c.put(E.BN, "ZROUSDT", W.DEPTH, b0, seq=1)                 # feed not up yet: nothing is stored
    c.set_up(E.BN, True)
    assert c.put(E.BN, "ZROUSDT", W.DEPTH, b0, seq=5)
    assert not c.put(E.BN, "ZROUSDT", W.DEPTH, b0, seq=5)                 # a duplicate update id
    assert not c.put(E.BN, "ZROUSDT", W.DEPTH, b0, seq=4)                 # an older one
    older = E.Book(b0.bids, b0.asks, b0.recv_ms - 1)
    assert not c.put(E.BN, "ZROUSDT", W.DEPTH, older, seq=6)              # receipt clock went backwards
    now = b0.recv_ms
    assert c.lookup(E.BN, "ZROUSDT", now + 3000) == (b0, "hit")           # exactly max age: still fresh
    assert c.lookup(E.BN, "ZROUSDT", now + 3001) == (None, "stale")
    assert c.lookup(E.BN, "ZROUSDT", now - 1) == (None, "stale")          # a book from the future is not trusted
    assert c.lookup(E.BN, "ZROUSDT", now + 1000, max_age_ms=500) == (None, "stale")   # the stricter of the two ages wins
    assert c.lookup(E.BN, "LDOUSDT", now) == (None, "absent")
    bbo = E.make_book([(Dm("4"), Dm("1"))], [(Dm("4.01"), Dm("1"))], now + 10)
    assert c.put(E.BN, "USDCUSDT", W.BBO, bbo, seq=1)
    assert c.get(E.BN, "USDCUSDT", now + 10) is None                       # depth wanted: a bookTicker is not enough
    assert c.get(E.BN, "USDCUSDT", now + 10, need_depth=False) is bbo
    c.set_up(E.HL, True)
    h = hl.book("ZRO")
    assert c.put(E.HL, "ZRO", W.DEPTH, h, exch_ms=100) and c.put(E.HL, "ZRO", W.DEPTH, h, exch_ms=100)
    assert not c.put(E.HL, "ZRO", W.DEPTH, h, exch_ms=99)                  # HL time went backwards
    c.set_up(E.BN, False)                                                  # a disconnect drops every Binance book at once
    assert c.lookup(E.BN, "ZROUSDT", now) == (None, "down") and c.get(E.HL, "ZRO", h.recv_ms) is h
    c.set_up(E.BN, True)
    assert c.lookup(E.BN, "ZROUSDT", now) == (None, "absent")              # nothing from before the disconnect comes back
    st = c.stats()
    assert st["out_of_order"] == 4 and st["down_drop"] == 1 and st["up"] == {E.BN: True, E.HL: True}
    with pytest.raises(ValueError):
        W.BookCache(max_age_ms=5000)


def test_cache_is_safe_across_a_writer_thread_and_a_reader():
    import threading
    c = W.BookCache()
    c.set_up(E.BN, True)
    bids, asks = ((Dm("4"), Dm("1")),), ((Dm("4.01"), Dm("1")),)
    stop, seen, errors = threading.Event(), [], []

    def writer():
        for i in range(1, 3001):
            c.put(E.BN, "ZROUSDT", W.DEPTH, E.Book(bids, asks, i), seq=i)
        stop.set()

    def reader():
        try:
            while not stop.is_set():
                b = c.get(E.BN, "ZROUSDT", 3000)
                if b is not None:
                    seen.append(b.recv_ms)
        except Exception as e:                                             # any exception is the failure this test looks for
            errors.append(e)

    th = [threading.Thread(target=writer), threading.Thread(target=reader)]
    for t in th:
        t.start()
    for t in th:
        t.join(30)
    assert not errors and seen == sorted(seen)                             # a reader never sees an update go backwards
    assert c.get(E.BN, "ZROUSDT", 3000).recv_ms == 3000


class FakeFeedWS:
    def __init__(self, frames):
        self.frames, self.sent, self.closed = list(frames), [], False

    def send(self, m):
        self.sent.append(json.loads(m))

    def recv(self, timeout=None):
        if not self.frames:
            raise ConnectionResetError("simulated reset")
        f = self.frames.pop(0)
        if f == "timeout":
            raise TimeoutError()
        return f

    def close(self):
        self.closed = True


def test_feeds_subscribe_store_and_drop_everything_on_disconnect():
    t = [1000]
    c = W.BookCache()
    depth = json.dumps({"stream": "zrousdt@depth20@100ms", "data": {"lastUpdateId": 2, "bids": [["4.0", "1"]], "asks": [["4.1", "1"]]}})
    stale = json.dumps({"stream": "zrousdt@depth20@100ms", "data": {"lastUpdateId": 1, "bids": [["4.0", "1"]], "asks": [["4.1", "1"]]}})
    other = json.dumps({"stream": "ldousdt@depth20@100ms", "data": {"lastUpdateId": 3, "bids": [["1.0", "1"]], "asks": [["1.1", "1"]]}})
    urls, ws = [], FakeFeedWS([depth, "not json", stale, other])
    f = W.BinanceBookFeed(gate.BN_TESTNET_STREAM, ["ZROUSDT", "USDCUSDT"], c, lambda: t[0], connect=lambda u: urls.append(u) or ws)
    assert f.streams == ("usdcusdt@depth20@100ms", "zrousdt@depth20@100ms", "usdcusdt@bookTicker", "zrousdt@bookTicker")
    seen = []
    orig_put = c.put
    c.put = lambda *a, **k: seen.append(orig_put(*a, **k)) or seen[-1]
    with pytest.raises(ConnectionResetError):
        f.run_once()
    assert urls == [gate.BN_TESTNET_STREAM + "?streams=" + "/".join(f.streams)]
    assert seen == [True, False] and f.rejected == 3 and f.frames == 4       # bad JSON, an old update id, an unsubscribed symbol
    assert ws.closed and not f.up and not c.is_up(E.BN) and c.get(E.BN, "ZROUSDT", 1000) is None
    with pytest.raises(ValueError):
        W.BinanceBookFeed(gate.BN_TESTNET_STREAM, ["zrousdt"], c, lambda: 0)
    with pytest.raises(gate.GateRefused):
        W.BinanceBookFeed(gate.BN_TESTNET_STREAM + "?streams=evil", ["ZROUSDT"], c, lambda: 0)
    l2 = json.dumps({"channel": "l2Book", "data": {"coin": "ZRO", "time": 5, "levels": [[{"px": "4", "sz": "1", "n": 1}],
                                                                                         [{"px": "4.1", "sz": "1", "n": 1}]]}})
    hws = FakeFeedWS([json.dumps({"channel": "subscriptionResponse", "data": {}}), l2, "timeout"])
    h = W.HlBookFeed(gate.HL_TESTNET_WS, ["ZRO", "ETH"], c, lambda: t[0], connect=lambda u: hws, ping_every_s=0)
    got = []
    real_put = c.put

    def spy(*a, **k):
        got.append(real_put(*a, **k))
        if a[0] == E.HL:
            got.append(c.get(E.HL, "ZRO", t[0]) is not None)               # served while the feed is up
        return got[-2]
    c.put = spy
    with pytest.raises(ConnectionResetError):
        h.run_once()
    subs = [s for s in hws.sent if s.get("method") == "subscribe"]
    assert [s["subscription"] for s in subs] == [{"type": "l2Book", "coin": "ETH"}, {"type": "l2Book", "coin": "ZRO"}]
    assert {"method": "ping"} in hws.sent and got == [True, True] and not c.is_up(E.HL)


def test_feeds_refuse_non_gate_urls_and_build_testnet_feeds_by_default():
    c = W.BookCache()
    with pytest.raises(gate.GateRefused):
        W.HlBookFeed("wss://api.hyperliquid-testnet.xyz/info", ["ZRO"], c, lambda: 0)
    feeds = W.build_feeds(gate.TESTNET, ["ZROUSDT"], ["ZRO"], c, lambda: 0)
    assert [type(f).__name__ for f in feeds] == ["BinanceBookFeed", "HlBookFeed"]
    assert feeds[0].url == gate.BN_TESTNET_STREAM and feeds[1].url == gate.HL_TESTNET_WS


# ------------------------------------------------------------------------------------------------ the leg-2 handoff (naked-leg window)
def _ws_post_fill_push(cache, bn, hl, seq):
    """Simulate live connected WS feeds publishing fresh post-fill book frames at current mono_ms without REST reads."""
    def after_send(it, out):
        if it.venue == E.BN and cache.is_up(E.BN):
            c = bn.m.coins[it.coin]
            bids, asks = bn.m.levels(c.mid, c, c.bn_tick)
            cache.put(E.BN, f"{it.coin}USDT", W.DEPTH, E.make_book(bids, asks, bn.clock.mono), seq=seq())
        elif it.venue == E.HL and cache.is_up(E.HL):
            c = hl.m.coins[it.coin]
            bids, asks = hl.m.levels(hl.m.hl_mid(it.coin), c, None)
            cache.put(E.HL, it.coin, W.DEPTH, E.make_book(bids, asks, hl.clock.mono, hl.clock.wall), exch_ms=hl.clock.wall)
    return {"after_send": after_send}


def test_warm_ws_cache_hands_the_hedge_its_book_with_zero_round_trips(tmp_path):
    clock, m, bn, hl = world()
    cache, seq = W.BookCache(), _seq()
    ex = make(tmp_path, clock, bn, hl, {"ZRO": "400"}, books=cache, hooks=_ws_post_fill_push(cache, bn, hl, seq))
    ex.start()
    warm(cache, bn, hl, ["ZRO"], seq)
    rep = ex.run_pass()
    roles = [(o["venue"], o["role"]) for o in rep["orders"]]
    assert (E.HL, E.LEAD) in roles and (E.BN, E.HEDGE) in roles and rep["invariants"] == []
    assert rep["refresh"] and all(r[E.BN] == "ws" and r[E.HL] == "ws" and r["parallel"] is False for r in rep["refresh"])
    assert all(r["hedge_venue"] != o["venue"] for r, o in zip(rep["refresh"], rep["orders"]))
    assert bn.book_reads == 0 and hl.book_reads == 0                       # not one REST book read in the pass, the naked leg included
    assert E.is_hedged(ex.pairs["ZRO"], ex.mk.coins["ZRO"], ex.mk.fx, ex.cfg)
    no_repeats(bn, hl)
    venue_matches_book(ex, bn, hl)
    st = json.loads((tmp_path / X.STATUS).read_text())
    assert st["books"]["ws_cache"]["hit"] > 0 and st["books"]["last_refresh"][-1][E.BN] == "ws"


def test_book_cache_min_ts_ms_rejects_pre_fill_books_and_accepts_post_fill_updates():
    clock, m, bn, hl = world()
    c = W.BookCache()
    c.set_up(E.BN, True)
    pre_depth = E.make_book([(Dm("4.00"), Dm("50"))], [(Dm("4.01"), Dm("50"))], 1000)
    assert c.put(E.BN, "ZROUSDT", W.DEPTH, pre_depth, seq=1)
    assert c.lookup(E.BN, "ZROUSDT", 1200, min_ts_ms=1200) == (None, "stale")
    assert c.get(E.BN, "ZROUSDT", 1200, min_ts_ms=1200) is None
    assert c.stats()["miss_stale"] == 2
    # Post-fill BBO arrives at fill_done_ms=1200: need_depth=False skips stale pre-fill DEPTH and serves fresh BBO
    post_bbo = E.make_book([(Dm("4.02"), Dm("10"))], [(Dm("4.03"), Dm("10"))], 1200)
    assert c.put(E.BN, "ZROUSDT", W.BBO, post_bbo, seq=2)
    assert c.lookup(E.BN, "ZROUSDT", 1250, need_depth=True, min_ts_ms=1200) == (None, "stale")
    assert c.lookup(E.BN, "ZROUSDT", 1250, need_depth=False, min_ts_ms=1200) == (post_bbo, "hit")
    # Post-fill DEPTH arrives at 1250: now depth lookup hits too
    post_depth = E.make_book([(Dm("4.02"), Dm("50"))], [(Dm("4.03"), Dm("50"))], 1250)
    assert c.put(E.BN, "ZROUSDT", W.DEPTH, post_depth, seq=3)
    assert c.lookup(E.BN, "ZROUSDT", 1300, need_depth=True, min_ts_ms=1200) == (post_depth, "hit")


def test_post_fill_refresh_never_serves_pre_fill_lead_ws_book_and_falls_back_to_rest(tmp_path):
    """Opus 5.5 hardening: after Leg 1 fills on the lead venue, min_ts_ms=fill_done_ms rejects any pre-fill cached
    WS book on that filled venue (falling back to fresh REST), while still serving the hedge venue's warm WS book."""
    clock, m, bn, hl = world()
    cache, seq = W.BookCache(), _seq()
    ex = make(tmp_path, clock, bn, hl, {"ZRO": "400"}, books=cache)
    ex.start()
    warm(cache, bn, hl, ["ZRO"], seq)
    pre_fill_ts = clock.mono
    rep = ex.run_pass()
    assert rep["invariants"] == [] and rep["refresh"]
    lead_order = rep["orders"][0]
    first_refresh = rep["refresh"][0]
    lead_venue = lead_order["venue"]
    hedge_venue = E.BN if lead_venue == E.HL else E.HL
    # Hedge venue had no fill yet -> served from WS at 0 RTT; filled lead venue -> pre-fill WS rejected -> fresh REST
    assert first_refresh["hedge_venue"] == hedge_venue
    assert first_refresh[hedge_venue] == "ws"
    assert first_refresh[lead_venue] == "rest"
    assert cache.stats()["miss_stale"] > 0
    assert ex.mk.coins["ZRO"].hl.recv_ms > pre_fill_ts
    assert ex.mk.coins["ZRO"].bn.recv_ms > pre_fill_ts
    assert E.is_hedged(ex.pairs["ZRO"], ex.mk.coins["ZRO"], ex.mk.fx, ex.cfg)
    no_repeats(bn, hl)
    venue_matches_book(ex, bn, hl)


def test_stale_ws_falls_back_to_parallel_rest_and_one_venue_down_to_one_read(tmp_path):
    clock, m, bn, hl = world()
    cache, seq = W.BookCache(), _seq()
    ex = make(tmp_path, clock, bn, hl, {"ZRO": "400"}, books=cache)
    ex.start()
    warm(cache, bn, hl, ["ZRO"], seq)
    clock.advance(3001)                                                    # every cached book is now older than max_book_age_ms
    rep = ex.run_pass()
    assert any(o["role"] == E.HEDGE for o in rep["orders"]) and rep["invariants"] == []
    assert rep["refresh"] and all(r[E.BN] == "rest" and r[E.HL] == "rest" and r["parallel"] is True for r in rep["refresh"])
    assert cache.stats()["miss_stale"] > 0
    # the HL feed drops: its books go at once; Binance stays warm (live WS feed), so only HL is read, and only once per refresh
    passes(ex, clock, m, 1)
    m.step()
    warm(cache, bn, hl, ["ZRO"], seq)
    cache.set_up(E.HL, False)
    ex.hooks = _ws_post_fill_push(cache, bn, hl, seq)
    ex.targets_fn = lambda wall: {"ZRO": Dm("800")}
    rep = ex.run_pass()
    assert rep["refresh"] and rep["invariants"] == []
    assert all(r[E.BN] == "ws" and r[E.HL] == "rest" and r["parallel"] is False for r in rep["refresh"])
    assert bn.book_reads == 0 and hl.book_reads == 1 + len(rep["refresh"])  # the pass's own read plus one per refresh
    no_repeats(bn, hl)


def test_a_failed_refresh_keeps_the_old_book_and_never_prices_off_it_once_stale(tmp_path):
    import threading
    clock, m, bn, hl = world()
    ex = make(tmp_path, clock, bn, hl, {"ZRO": "400"}, cfg=E.Config(first_leg=E.BN))
    ex.start()
    orig_hl, orig_bn = hl.book, bn.book
    hl_timed_out = threading.Event()

    def failing(coin, symbol=""):
        if ex.pairs.get("ZRO") and ex.pairs["ZRO"].pending == {} and ex.pairs["ZRO"].clip is not None:
            clock.advance(3001)                                            # a slow read that fails: the old book is now stale too
            hl_timed_out.set()
            raise S.B.TransportError("refresh lost")
        return orig_hl(coin, symbol)

    def bn_after_hl(coin, symbol=""):
        if ex.pairs.get("ZRO") and ex.pairs["ZRO"].pending == {} and ex.pairs["ZRO"].clip is not None:
            hl_timed_out.wait(timeout=2.0)                                 # deterministic: Binance fresh read finishes at/after the clock advance
        return orig_bn(coin, symbol)

    hl.book = failing
    bn.book = bn_after_hl
    rep = ex.run_pass()
    assert rep["refresh"][0][E.HL] == "error" and rep["refresh"][0][E.BN] == "rest" and rep["refresh"][0]["parallel"] is True
    assert any("hyperliquid refresh: TransportError" in e for e in ex.mk.coins["ZRO"].errors)
    assert [(o["venue"], o["side"]) for o in rep["orders"]] == [(E.BN, E.BUY), (E.BN, E.SELL)]   # no HL order on the stale book:
    assert rep["decisions"][1]["reason"].startswith("reduce imbalance")    # the lead is reduced on the venue it can still price
    assert flat(ex, "ZRO", m) and rep["invariants"] == []
    no_repeats(bn, hl)


def test_parallel_and_sequential_refresh_send_the_same_orders(tmp_path):
    def run(parallel, sub):
        clock, m, bn, hl = world(seed=3, bn=S.Faults(partial=0.4, reset_after=0.1), hl=S.Faults(partial=0.4, reset_before=0.1))
        rc = X.RunConfig(coins=("ZRO",), lock_stale_ms=30_000, parallel_refresh=parallel)
        ex = make(tmp_path / sub, clock, bn, hl, {"ZRO": "800"}, rc=rc)
        passes(ex, clock, m, 8)
        recs = X.Journal(tmp_path / sub / X.JOURNAL).read()
        return [(r["k"], r.get("cloid"), r.get("state"), r.get("filled")) for r in recs if r["k"] in ("intent", "outcome", "clip", "clip_end")]
    a, b = run(True, "par"), run(False, "seq")
    assert a == b and len(a) > 4


# ------------------------------------------------------------------------------------------------ funding stop, margin cap, wiring, status
def test_funding_stop_flattens_the_pair_end_to_end(tmp_path):
    clock, m, bn, hl = world()
    ex = make(tmp_path, clock, bn, hl, {"ZRO": "400"})
    passes(ex, clock, m, 3)
    assert not flat(ex, "ZRO", m)
    hl.funding["ZRO"] = Dm("-0.0045")                                     # the short now pays 0.45 %/h
    reps = passes(ex, clock, m, 4)
    assert flat(ex, "ZRO", m)
    evs = [e for r in reps for e in r["events"] if e["event"] == "FUNDING_STOP"]
    assert evs and evs[0]["coin"] == "ZRO" and evs[0]["rate_h"] == "-0.0045"
    assert any(r.get("event") == "FUNDING_STOP" for r in X.Journal(tmp_path / X.JOURNAL).read() if r["k"] == "event")
    st = json.loads((tmp_path / X.STATUS).read_text())
    assert st["funding"]["pairs"]["ZRO"]["stop"] and st["funding"]["stop_per_h"] == "0.004"
    hl.funding["ZRO"] = Dm("0.0001")
    passes(ex, clock, m, 3)
    assert not flat(ex, "ZRO", m)                                         # the stop lifts with the rate: the pair rebuilds
    no_repeats(bn, hl)
    venue_matches_book(ex, bn, hl)


def test_hl_margin_cap_stops_openings_at_80_percent(tmp_path):
    clock, m, bn, hl = world(usdt="20000")
    hl.account_value, hl.margin_lev = Dm("500"), Dm("1")                 # margin used = notional: the cap binds before leverage does
    ex = make(tmp_path, clock, bn, hl, {"ZRO": "2000"}, cfg=E.Config(lev_max_open=Dm("10"), lev_trim=Dm("12")))
    reps = passes(ex, clock, m, 6, move=False)
    used, av = hl.margin_used(), hl.account_value
    assert used / av <= Dm("0.81")
    reasons = " ".join(d["reason"] for r in reps for d in r["decisions"])
    assert "hyperliquid margin utilization" in reasons or "venue margin caps" in reasons
    st = json.loads((tmp_path / X.STATUS).read_text())
    assert st["venue_margin"]["cap"] == "0.8" and Dm(st["venue_margin"]["utilization"][E.HL]) == used / av
    assert st["production_gate"]["build_promoted"] is False and st["production_gate"]["owner_keys_pinned"] == 0
    no_repeats(bn, hl)


def test_run_config_turns_the_ws_paths_on_and_stop_turns_them_off(tmp_path, monkeypatch):
    assert X.RunConfig.from_json({"ws_books": True, "ws_orders": True}).ws_books is True
    with pytest.raises(ValueError, match="true or false"):
        X.RunConfig.from_json({"ws_books": 1})
    assert X.RunConfig().ws_books is False and X.RunConfig().ws_orders is False   # off by default: REST, as before
    started = []
    monkeypatch.setattr(W._Feed, "start", lambda self: started.append(self))      # build the feeds, open no socket
    clock, m, bn, hl = world()
    enabled = []
    bn.enable_ws_orders = lambda url: enabled.append(url)
    rc = X.RunConfig(coins=("ZRO",), lock_stale_ms=30_000, ws_books=True, ws_orders=True)
    ex = make(tmp_path, clock, bn, hl, {"ZRO": "400"}, rc=rc)
    ex.start()
    assert enabled == [gate.BN_TESTNET_WS_API]
    assert [f.url for f in started] == [gate.BN_TESTNET_STREAM, gate.HL_TESTNET_WS]
    assert started[0].symbols == ("USDCUSDT", "ZROUSDT") and started[1].coins == ("ZRO",)
    assert isinstance(ex.books, W.BookCache) and ex.books.max_age_ms == 3000
    ex.books.set_up(E.BN, True)
    ex.stop()
    assert all(f._stop.is_set() for f in started) and not ex.books.is_up(E.BN)


def _ephemeral_owner_key():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    k = Ed25519PrivateKey.generate()
    pub = k.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
    return k, pub


@pytest.mark.parametrize("sabotage", ["remove", "tamper", "expire"])
def test_production_executor_re_verifies_armed_every_pass_and_demotes_to_reduce_only(tmp_path, monkeypatch, sabotage):
    """Opus 5.5 hardening: production PairExecutor re-verifies ARMED (existence + signature + 7-day expiry) on every
    pass. Removing, tampering with, or expiring ARMED mid-run immediately demotes the running process to reduce-only:
    openings are blocked while reductions/FLATTEN remain allowed."""
    import datetime as dt
    key, pub = _ephemeral_owner_key()
    monkeypatch.setattr(gate, "LIVE_ORDER_CAPABLE", True)
    monkeypatch.setattr(gate, "OWNER_ARMING_KEYS", (pub,))
    monkeypatch.setitem(gate._RUNTIME, "grant", None)

    clock, m, bn, hl = world(usdt="5000")
    hl.funding["ZRO"] = Dm("0.0001")
    hl.margin_lev = Dm("1")
    armed_at = dt.datetime.fromtimestamp(clock.wall / 1000.0, tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")
    rec = {"by": "owner", "at": armed_at, "host": "tokyo-1", "stage": "pilot", "cap_usdc": "5000", "pair_cap_usdc": "1000"}
    signed = gate.sign_armed(rec, key)
    armed_p = tmp_path / X.ARMED
    armed_p.write_text(json.dumps(signed), encoding="utf-8")

    k_env = gate.ENV_KEYS[gate.PRODUCTION]
    prod_env = {k_env["bn_key"]: "k", k_env["bn_ed25519"]: "/x.pem", k_env["hl_address"]: "0xabc", k_env["hl_key"]: "x",
                "APEX_HOST_ID": "tokyo-1", gate.OPT_IN_ENV: gate.OPT_IN_VALUE}
    grant = gate.production_grant(prod_env, tmp_path, clock.wall, True)
    assert grant.reduce_only is False

    cfg = E.Config(env=gate.PRODUCTION, clip_usdc=Dm("200"), pair_cap_usdc=Dm("1000"), total_cap_usdc=Dm("3000"))
    rc = X.RunConfig(coins=("ZRO",), lock_stale_ms=30_000)
    target = {"ZRO": Dm("400")}
    ex = X.PairExecutor(tmp_path, cfg, rc, bn, hl, lambda wall: dict(target), clock.wall_ms, clock.mono_ms, clock.sleep,
                        grant=grant, log=lambda s: None)
    # Pass 1: valid ARMED -> opens position cleanly
    rep1 = ex.run_pass()
    assert rep1["flags"]["reduce_only"] is False and rep1["orders"] and rep1["invariants"] == []
    assert not flat(ex, "ZRO", m)

    # Mid-run ARMED invalidation
    target["ZRO"] = Dm("800")                                              # wants to open more
    if sabotage == "remove":
        armed_p.unlink()
    elif sabotage == "tamper":
        tampered = {**signed, "cap_usdc": "4999"}
        armed_p.write_text(json.dumps(tampered), encoding="utf-8")
    elif sabotage == "expire":
        clock.advance(gate.ARMED_MAX_AGE_D * 86_400_000 + 60_000)

    # Pass 2: immediately demoted to reduce-only; zero openings sent
    rep2 = ex.run_pass()
    assert rep2["flags"]["reduce_only"] is True
    assert ex.grant.reduce_only is True
    assert gate.production_readiness()["grant"]["reduce_only"] is True
    assert rep2["orders"] == []
    assert any(ev.get("event") == "ARMED_DEMOTED" for ev in rep2["events"])
    assert any("reduce-only mode" in d["reason"] for d in rep2["decisions"])

    # Even if ARMED is restored on disk later, the demoted process stays reduce-only until clean restart
    if sabotage in ("remove", "tamper"):
        armed_p.write_text(json.dumps(signed), encoding="utf-8")
        rep_sticky = ex.run_pass()
        assert rep_sticky["flags"]["reduce_only"] is True and rep_sticky["orders"] == []

    # Reductions / FLATTEN are NEVER blocked after demotion
    target["ZRO"] = Dm("0")
    for _ in range(4):
        rep_close = ex.run_pass()
        assert rep_close["invariants"] == []
        clock.advance(20_000)
    assert flat(ex, "ZRO", m)
    no_repeats(bn, hl)
    venue_matches_book(ex, bn, hl)

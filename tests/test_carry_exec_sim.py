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


def make(d, clock, bn, hl, targets, cfg=None, rc=None, hooks=None, stream=None):
    coins = tuple(sorted(bn.m.coins))
    rc = rc or X.RunConfig(coins=coins, lock_stale_ms=30_000)
    tf = targets if callable(targets) else (lambda wall: None if targets.get("__stale__") else {c: Dm(v) for c, v in targets.items()})
    return X.PairExecutor(Path(d), cfg or E.Config(), rc, bn, hl, tf, clock.wall_ms, clock.mono_ms, clock.sleep, log=lambda s: None,
                          hooks=hooks, stream=stream)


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


@pytest.mark.parametrize("seed", [16, 114, 144, 266, 366])
def test_property_sweep_regressions(tmp_path, seed):
    """Seeds a wider local sweep (300 seeds x 60 passes) once failed on: a clip starting from a dust residual (16), and FLATTEN leaving
    a real short beside a dust spot (114, 144, 266, 366). Kept at their original length."""
    _scenario(seed, tmp_path, n_passes=60 if seed != 16 else 40)

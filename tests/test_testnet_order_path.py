"""The testnet order path end to end (ARCHITECTURE_REVIEW section B): a whole testnet cycle with and without the owner's BATCH file,
the exchange object the loop keeps for its process (B4), the pass's timing line, and the fast watch and the kept-alive connection.
Stand-in exchange and info endpoint only: nothing here reaches a network."""
import json
import time

import pytest
import requests

from apex import http_keepalive as ka
from apex.desk import execution as E
from apex.live import fast_watch as fw
from apex.live import stack_testnet as tn
from apex.live import testnet_check as tc
from tests import test_stack_exec as X
from tests.test_batch_orders import as_ccxt, ok_answer
from tests.test_http_keepalive import _Handler, server  # noqa: F401  (the local HTTP server fixture)


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(E, "BATCH_FILE", tmp_path / "BATCH")                 # absent unless a test creates it
    monkeypatch.setattr(tn, "PAPER_ON_TESTNET", frozenset())                 # HYPE's perp leg real too, so a cycle has three real perp orders
    # As test_stack_exec's own fixture, which does not reach this file: without it every cycle here asked the real venue for its margin
    # modes and USDC rates (api.hyperliquid.xyz, found 2026-11-17 while wiring the exchange stops; the failure was swallowed).
    monkeypatch.setattr(X.s, "margin_modes", lambda *a, **k: {})
    monkeypatch.setattr(X.s, "usdc_rates", lambda *a, **k: {"supply": 0.03, "borrow": 0.05})
    tn.drop_exchange()
    yield
    tn.drop_exchange()


class BatchEx(X.FakeEx):
    """test_stack_exec's stand-in exchange, which also takes several orders in one action: each fills as its create_order fills one."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.actions, self.raw, self.single = [], {}, 0
        self.session = type("S", (), {"closed": 0, "close": lambda s: setattr(s, "closed", s.closed + 1)})()

    def create_order(self, sym, kind, side, amount, price, params):
        self.single += 1
        return super().create_order(sym, kind, side, amount, price, params)

    def create_orders_request(self, raw):
        wire = []
        for r in raw:
            sgn = 1 if r["side"] == "buy" else -1
            self.raw[r["params"]["clientOrderId"]] = r
            wire.append({"a": sorted(self.markets).index(r["symbol"]), "b": sgn > 0,
                         "p": self.price_to_precision(r["symbol"], r["price"] * (1 + sgn * float(r["params"]["slippage"]))),
                         "s": self.amount_to_precision(r["symbol"], r["amount"]), "r": bool(r["params"]["reduceOnly"]), "t": {"limit": {"tif": "Ioc"}}, "c": r["params"]["clientOrderId"]})
        return {"action": {"type": "order", "orders": wire, "grouping": "na"}, "nonce": int(time.time() * 1000), "signature": "plain"}

    def sign_l1_action(self, action, nonce, vault=None, expires=None):
        return {"expires": expires}

    def privatePostExchange(self, req):
        self.actions.append(req)
        out = []
        for w in req["action"]["orders"]:
            r = self.raw[w["c"]]
            got = X.FakeEx.create_order(self, r["symbol"], "market", r["side"], r["amount"], r["price"], r["params"])
            self.fills[-1].update(fee=str(got["fee"]["cost"]), px=str(got["average"]))      # where a batch's fees are read from
            out.append({"filled": {"totalSz": str(got["filled"]), "avgPx": str(got["average"]), "oid": int(got["id"])}})
        return ok_answer(out)


def rows(path):
    return [{k: v for k, v in json.loads(x).items() if k != "t"} for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def left_behind(tmp_path, ex, r):
    root = tmp_path / "stack_c"
    owned = json.loads((root / "testnet" / tn.OWNED).read_text(encoding="utf-8"))
    return {"orders": r["orders"], "fills": r["fills"], "failed": r["failed"], "skipped": r["skipped"], "status": r["status"], "equity": r["equity"],
            "fills_journal": rows(root / tn.FILLS), "shadow_fills": rows(root / "testnet" / tn.SHADOW_FILLS), "pos": dict(ex.pos), "spot": dict(ex.spot),
            "owned_perp": owned["perp"], "cloids": sorted(owned["cloids"]), "gate": json.loads((root / "testnet" / "order_gate.json").read_text(encoding="utf-8"))["orders"],
            "tickets": [x.split(" ", 1)[1].replace(str(tmp_path), "") for x in (root / "testnet" / "tickets.log").read_text(encoding="utf-8").splitlines()]}


# ---------------------------------------------------------------- a whole cycle, with and without the flag file

def test_with_no_batch_file_a_cycle_never_touches_the_batch_path(tmp_path, monkeypatch):
    for name in ("submit_many", "_submit_batch", "_prepare", "_send_legs", "own_many"):
        monkeypatch.setattr(tn.StackTestnetVenue, name, lambda *a, **k: pytest.fail("the batch path ran with no BATCH file"))
    monkeypatch.setattr(tn, "send_batch", lambda *a, **k: pytest.fail("a batch was sent with no BATCH file"))
    ex = BatchEx()
    r = X.tn_run(tmp_path, ex)
    assert not E.BATCH_FILE.exists() and r["status"] == "traded" and r["failed"] == 0 and r["testnet"]["status"] == "ok"
    assert not ex.actions and ex.single == 4 and "batch" not in r["testnet"]   # three perp orders and the spot buy, each its own create_order
    assert set(ex.sent) == {"BTC/USDC:USDC", "ETH/USDC:USDC", "HYPE/USDC:USDC", "HYPE/USDC"}


def test_with_the_batch_file_a_cycle_sends_its_perp_orders_in_one_action_and_leaves_the_same_records(tmp_path):
    one_ex, many_ex = BatchEx(), BatchEx()
    one = X.tn_run(tmp_path / "one", one_ex)
    E.BATCH_FILE.write_text("", encoding="utf-8")
    many = X.tn_run(tmp_path / "many", many_ex)
    assert len(many_ex.actions) == 1 and many_ex.single == 1                  # one action for the perps; the spot buy is a single order as before
    wire = many_ex.actions[0]["action"]["orders"]
    assert len(wire) == 3 and all(w["c"].startswith("0x") and w["t"] == {"limit": {"tif": "Ioc"}} for w in wire)
    assert many_ex.actions[0]["expiresAfter"] == many_ex.actions[0]["nonce"] + 15_000
    a, b = left_behind(tmp_path / "one", one_ex, one), left_behind(tmp_path / "many", many_ex, many)
    assert a == b                                                             # orders, fills, journal (price, size, fee, slippage), gate count, tickets, positions
    assert many["testnet"]["batch"] == {"actions": 1, "orders": 3, "s": many["testnet"]["batch"]["s"], "one_by_one": 0, "unconfirmed": 0}
    assert "batch" not in one["testnet"]
    again = X.tn_run(tmp_path / "many", many_ex, now=X.SAT + X.HOUR)          # what the batch left is the runner's own: the next start accepts it
    assert again["testnet"]["status"] == "ok" and again["status"] == "watched"


def test_a_refusal_inside_a_batched_cycle_fails_that_order_only(tmp_path):
    E.BATCH_FILE.write_text("", encoding="utf-8")

    class EthRefused(BatchEx):
        def privatePostExchange(self, req):
            self.actions.append(req)
            out = []
            for w in req["action"]["orders"]:
                r = self.raw[w["c"]]
                if r["symbol"].startswith("ETH"):
                    out.append({"error": "Insufficient margin to place order. asset=4"})
                    continue
                got = X.FakeEx.create_order(self, r["symbol"], "market", r["side"], r["amount"], r["price"], r["params"])
                out.append({"filled": {"totalSz": str(got["filled"]), "avgPx": str(got["average"]), "oid": int(got["id"])}})
            return as_ccxt(ok_answer(out))                    # raises, as ccxt does on the first refused order
    ex = EthRefused()
    r = X.tn_run(tmp_path, ex)
    assert r["failed"] == 1 and len(ex.actions) == 1 and "ETH" not in ex.pos and {"BTC", "HYPE"} <= set(ex.pos)
    bad = next(f for f in r["fills"] if f["coin"] == "ETH")
    assert not bad["ok"] and "Insufficient margin" in bad["error"]
    assert r["testnet"]["status"] == "ok"                                     # the snapshot matches the account: nothing unexplained was left


# ---------------------------------------------------------------- the pass's timing line

def test_the_status_records_when_the_first_order_went_and_the_time_an_order(tmp_path):
    r = X.tn_run(tmp_path, BatchEx())
    t = r["testnet"]["timing"]
    assert set(t) == {"open_s", "run_s", "orders", "first_order_s", "per_order_s"} and t["orders"] == len(r["orders"]) > 0
    assert 0 <= t["first_order_s"] <= t["open_s"] + t["run_s"] + 0.1 and t["per_order_s"] >= 0
    st = json.loads((tmp_path / "stack_c" / "testnet" / tn.STATUS).read_text(encoding="utf-8"))
    assert st["timing"] == t


def test_a_pass_that_sends_nothing_has_no_order_timings(tmp_path):
    ex = BatchEx()
    X.tn_run(tmp_path, ex)
    again = X.tn_run(tmp_path, ex, now=X.SAT + X.HOUR)
    t = again["testnet"]["timing"]
    assert again["status"] == "watched" and t["orders"] == 0 and t["first_order_s"] is None and t["per_order_s"] is None


# ---------------------------------------------------------------- B4: one exchange object for the loop's process

class Kept:
    """An exchange object as shared_exchange keeps it: only what it touches."""

    def __init__(self, cfg=None):
        self.session = type("S", (), {"closed": 0, "close": lambda s: setattr(s, "closed", s.closed + 1)})()


def test_the_exchange_is_built_once_and_kept_for_the_same_account_and_key():
    built = []
    factory = lambda a, k: built.append((a, k)) or Kept()
    ex, how = tn.shared_exchange("0xabc", "key1", factory)
    again, how2 = tn.shared_exchange("0xabc", "key1", factory)
    assert (how, how2) == ("built", "reused") and again is ex and len(built) == 1
    assert ex.session.closed == 1                                             # its pooled connections are closed before each reuse
    assert "key1" not in json.dumps({k: v for k, v in tn._EX.items() if k != "ex"}, default=str)       # only a digest of the key is kept
    other, how3 = tn.shared_exchange("0xabc", "key2", factory)
    assert how3 == "built" and other is not ex and ex.session.closed == 2     # another key: the old object is closed and dropped
    _, how4 = tn.shared_exchange("0xdef", "key2", factory)
    assert how4 == "built" and len(built) == 3


def test_the_kept_exchange_is_built_again_after_six_hours_and_after_a_drop(monkeypatch):
    built = []
    factory = lambda a, k: built.append(1) or Kept()
    clock = [1_000_000.0]
    monkeypatch.setattr(tn.time, "time", lambda: clock[0])
    tn.shared_exchange("0xabc", "k", factory)
    clock[0] += tn.EX_MAX_AGE_H * 3600 - 1
    assert tn.shared_exchange("0xabc", "k", factory)[1] == "reused"
    clock[0] += 2
    assert tn.shared_exchange("0xabc", "k", factory)[1] == "built" and len(built) == 2
    clock[0] -= 10 * 3600                                                     # a clock set back: not trusted as young, built again
    assert tn.shared_exchange("0xabc", "k", factory)[1] == "built"
    tn.drop_exchange()
    assert not tn._EX and tn.shared_exchange("0xabc", "k", factory)[1] == "built" and len(built) == 4


def loop_pass(tmp_path, ex, listed=("BTC", "ETH", "HYPE"), reuse=True, now=X.SAT):
    state = tmp_path / "stack_c"
    targets = tmp_path / "targets.json"
    targets.write_text(json.dumps(X.BASE), encoding="utf-8")
    args = {"state": state, "targets_path": targets, "extras": lambda n: ({"xyz:AAA": 0.1}, [])}
    return tn.run_testnet("stack_c", args, X.s.run, now=now, env=X.KEYS, post=X.fake_info(ex, listed), mids_fn=lambda: X.MIDS,
                          rates_fn=lambda: {c: 0.0 for c in X.MIDS}, reuse_exchange=reuse)


def test_the_loop_builds_its_exchange_once_and_each_pass_reuses_it(tmp_path, monkeypatch):
    ex, made = BatchEx(), []
    monkeypatch.setattr(tc, "make_exchange", lambda a, k: made.append(a) or ex)
    first = loop_pass(tmp_path, ex)
    second = loop_pass(tmp_path, ex, now=X.SAT + X.HOUR)
    assert len(made) == 1 and first["status"] == "traded" and second["testnet"]["status"] == "ok"
    assert first["testnet"]["timing"]["exchange"] == "built" and second["testnet"]["timing"]["exchange"] == "reused"
    assert ex.session.closed == 1


def test_without_the_loops_switch_every_pass_builds_its_own_exchange_as_before(tmp_path, monkeypatch):
    ex, made = BatchEx(), []
    monkeypatch.setattr(tc, "make_exchange", lambda a, k: made.append(a) or ex)
    first = loop_pass(tmp_path, ex, reuse=False)
    loop_pass(tmp_path, ex, reuse=False, now=X.SAT + X.HOUR)
    assert len(made) == 2 and not tn._EX and "exchange" not in first["testnet"]["timing"] and ex.session.closed == 0


def test_a_market_the_testnet_lists_after_the_exchange_was_built_builds_it_again(tmp_path, monkeypatch):
    old, new, made = BatchEx(), BatchEx(coins=("BTC", "ETH", "HYPE", "SOL")), []
    monkeypatch.setattr(tc, "make_exchange", lambda a, k: (made.append(a), old if len(made) == 1 else new)[1])
    loop_pass(tmp_path, old, listed=("BTC", "ETH", "HYPE", "xyz:ZZZ"))        # xyz:ZZZ: listed, and never loaded by this object
    r = loop_pass(tmp_path, old, listed=("BTC", "ETH", "HYPE", "xyz:ZZZ"), now=X.SAT + X.HOUR)
    assert len(made) == 1 and r["testnet"]["timing"]["exchange"] == "reused"   # a market it never had is no reason to build again every hour
    new.pos, new.fills, new.spot = old.pos, old.fills, old.spot               # the same account behind the new object
    r = loop_pass(tmp_path, new, listed=("BTC", "ETH", "HYPE", "xyz:ZZZ", "SOL"), now=X.SAT + 2 * X.HOUR)
    assert len(made) == 2 and r["testnet"]["timing"]["exchange"] == "rebuilt: SOL newly listed" and tn._EX["ex"] is new
    assert r["testnet"]["status"] == "ok" and old.session.closed >= 1


def test_a_change_of_the_accounts_mode_builds_the_exchange_again(tmp_path, monkeypatch):
    ex, made = BatchEx(), []
    monkeypatch.setattr(tc, "make_exchange", lambda a, k: made.append(a) or ex)
    loop_pass(tmp_path, ex)
    assert tn._EX["mode"] is None                                             # the stand-in has no wallet address, so no mode is read
    tn._EX["mode"] = "default"                                                # as if the last pass had seen a plain account
    r = loop_pass(tmp_path, ex, now=X.SAT + X.HOUR)
    assert len(made) == 2 and r["testnet"]["timing"]["exchange"] == "rebuilt: the account's mode is now None" and r["testnet"]["status"] == "ok"


def test_a_pass_that_does_not_start_drops_the_kept_exchange(tmp_path, monkeypatch):
    ex, made = BatchEx(), []
    monkeypatch.setattr(tc, "make_exchange", lambda a, k: made.append(a) or ex)
    loop_pass(tmp_path, ex)
    assert tn._EX.get("ex") is ex
    ex.fetch_open_orders = lambda *a, **k: (_ for _ in ()).throw(requests.ConnectionError("dead connection"))
    r = loop_pass(tmp_path, ex, now=X.SAT + X.HOUR)
    assert r["status"] == "fallback_paper" and not tn._EX                     # the next pass builds a new object on new connections
    del ex.fetch_open_orders
    r = loop_pass(tmp_path, ex, now=X.SAT + 2 * X.HOUR)
    assert len(made) == 2 and r["testnet"]["status"] == "ok" and r["testnet"]["timing"]["exchange"] == "built"


def test_an_order_refused_on_its_tick_or_size_step_drops_the_kept_exchange(tmp_path, monkeypatch):
    class OldTick(BatchEx):
        def create_order(self, sym, kind, side, amount, price, params):
            if sym.startswith("ETH"):
                raise ValueError('hyperliquid {"status":"ok","response":{"type":"order","data":{"statuses":[{"error":"Price must be divisible by tick size. asset=4"}]}}}')
            return super().create_order(sym, kind, side, amount, price, params)
    ex = OldTick()
    monkeypatch.setattr(tc, "make_exchange", lambda a, k: ex)
    r = loop_pass(tmp_path, ex)
    assert r["failed"] == 1 and not tn._EX and r["testnet"]["timing"]["exchange"] == "built, dropped: an order was refused on its tick or size step"


def test_a_refusal_drops_the_kept_exchange_too(tmp_path, monkeypatch):
    ex = BatchEx()
    monkeypatch.setattr(tc, "make_exchange", lambda a, k: ex)
    loop_pass(tmp_path, ex)
    ex.pos["ETH"] = 5.0                                                       # a position this runner did not open
    r = loop_pass(tmp_path, ex, now=X.SAT + X.HOUR)
    assert r["status"] == "refused" and not tn._EX


def test_a_closed_session_opens_a_new_connection_for_its_next_request(server):  # noqa: F811
    s = requests.Session()
    assert s.post(server, json={"i": 0}, timeout=5).json() == {"echo": {"i": 0}}
    assert s.post(server, json={"i": 1}, timeout=5).json() == {"echo": {"i": 1}}
    tn._fresh_connections(type("Ex", (), {"session": s})())                   # what a reused exchange gets before each pass
    assert s.post(server, json={"i": 2}, timeout=5).json() == {"echo": {"i": 2}}
    ports = [x["port"] for x in _Handler.seen]
    assert ports[0] == ports[1] != ports[2]
    tn._fresh_connections(object())                                           # a stand-in with no session: nothing to close


def test_only_the_loop_keeps_its_exchange(tmp_path, monkeypatch):
    from apex import runtime_release, singleton
    seen = []
    monkeypatch.setattr(runtime_release, "record", lambda *a, **k: None)
    monkeypatch.setattr(singleton, "hold_or_exit", lambda name: object())
    monkeypatch.setattr(tn, "one_pass", lambda **kw: seen.append(kw) or {"status": "watched"})
    assert tn.main([]) == 0 and seen[0]["reuse_exchange"] is False and seen[0]["post"] is ka.post

    def once(**kw):
        seen.append(kw)
        raise KeyboardInterrupt
    monkeypatch.setattr(tn, "one_pass", once)
    with pytest.raises(KeyboardInterrupt):
        tn.main(["--loop"])
    assert seen[1]["reuse_exchange"] is True and seen[1]["post"] is ka.post


def test_one_pass_hands_the_switch_to_the_cycle(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    seen = []
    monkeypatch.setattr(tn, "run_testnet", lambda name, kw, run_fn, **k: seen.append(k) or {"status": "watched"})
    env = {"APEX_STACK_TESTNET": "stack_c"}
    tn.one_pass(env)
    tn.one_pass(env, reuse_exchange=True)
    assert [k["reuse_exchange"] for k in seen] == [False, True]


# ---------------------------------------------------------------- the fast watch reads on the kept-alive connection

def test_the_fast_watch_sends_its_reads_and_its_testnet_limit_pass_through_the_kept_alive_post(tmp_path, monkeypatch):
    from apex import runtime_release
    seen = []
    monkeypatch.setattr(runtime_release, "record", lambda *a, **k: None)
    monkeypatch.setattr(fw.os, "chdir", lambda *a: None)
    monkeypatch.setattr(fw, "run_pass", lambda now, **kw: seen.append(kw) or {"status": "ok"})
    assert fw.main([]) == 0 and seen[0]["post"] is ka.post
    calls = []
    monkeypatch.setattr(fw.tn, "run_testnet", lambda name, kw, run_fn, **k: calls.append(k) or {"status": "watched"})
    fw._act("stack_c", True, X.SAT, None, {})
    assert calls[0]["post"] is ka.post and calls[0]["limits_only"] is True


def test_a_connection_idle_past_the_limit_is_not_used_again(server, monkeypatch):  # noqa: F811
    clock = [1_000.0]
    monkeypatch.setattr(ka.time, "time", lambda: clock[0])
    for i in range(3):                                                        # a run of reads keeps its connection
        clock[0] += 5.0
        assert ka.post(server, json={"i": i}, timeout=5).json() == {"echo": {"i": i}}
    assert len({x["port"] for x in _Handler.seen}) == 1
    clock[0] += ka.IDLE_MAX_S + 1                                             # five minutes or an hour later, or after a sleep
    assert ka.post(server, json={"i": 3}, timeout=5).json() == {"echo": {"i": 3}}
    assert _Handler.seen[3]["port"] != _Handler.seen[2]["port"]
    clock[0] -= 3_600                                                         # a clock set back is not taken for a fresh connection
    assert ka.get is not None and ka.post(server, json={"i": 4}, timeout=5).json() == {"echo": {"i": 4}}
    assert _Handler.seen[4]["port"] != _Handler.seen[3]["port"]
    assert all(x["headers"].get("connection") == "keep-alive" for x in _Handler.seen)

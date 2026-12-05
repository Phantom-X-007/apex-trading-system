"""Mainnet latency audit (2026-12-01), S01 renorm and the carry_sameday switch (apex/live/mainnet.py). No network, no key of any account:
ccxt is a real hyperliquid object with stub markets and recorded sends, signed with a throwaway key; every /info answer is a fake.

What each change keeps, and the state it may not lose:
  account_read      five reads at once; every answer and error taken in the old order, so raised / "unread" / returned are the same.
  SENT index        lookup_first answers from a kept parse plus the lines appended since; equal to a whole read after every kind of write.
  shared exchange   one guarded exchange object per loop process; built again for another key, past EX_MAX_AGE_H, after a failed pass.
  batching          OFF by default (submit, order by order). On: every submit check per order, the SENT line on disk before the action,
                    reductions first in actions of their own, HALT and the arm record checked again just before signing, a lost answer
                    never resent blind, an opening never resent at a stale price, a reduction never left behind.
  pilot_renorm      the carry multiplier lowered, never raised; each leg at or under its clipped size; the hard 5 % cap untouched.
  carry_sameday     OFF by default; on, the same-day file only while it reads as fresh finite targets, else the proven day-late file.
"""
from __future__ import annotations

import json
import os
import random
import threading
import time
from decimal import Decimal
from pathlib import Path

import ccxt
import pandas as pd
import pytest
import requests

from apex.desk import execution as E
from apex.desk.execution import MARGIN_SKIP, STALE_SKIP, Order
from apex.fsutil import write_durable
from apex.live import dynamic
from apex.live import exch_stops as xs
from apex.live import hl_core_exec as hx
from apex.live import inflight
from apex.live import mainnet as M
from apex.live import oms_switches as sw
from apex.live import stack_exec as se
from apex.live import testnet_check as tc
from tests.test_batch_orders import as_ccxt, market, ok_answer
from tests.test_mainnet import ADDR, FakeEx, Resp, fake_post

HOST = "latency-host"
NOW = pd.Timestamp("2026-11-18 13:30")
COINS = {"BTC": (3, 1e-5, 76_000.0), "ETH": (4, 1e-4, 3_000.0), "SOL": (5, 1e-2, 150.0), "AVAX": (6, 1e-2, 30.0), "DOGE": (7, 1.0, 0.2)}


@pytest.fixture(autouse=True)
def here(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APEX_HOST_ID", HOST)
    monkeypatch.setattr(M, "_net_down_until", 0.0)
    M.drop_exchange()
    M._SENT_INDEX.clear()
    yield tmp_path
    M.drop_exchange()
    M._SENT_INDEX.clear()


# ================================================================================================ 1. account_read: five reads at once
class LazyFuture:
    def __init__(self, fn, a):
        self.fn, self.a, self.done, self.v, self.e = fn, a, False, None, None

    def result(self):
        if not self.done:
            try:
                self.v = self.fn(*self.a)
            except Exception as e:
                self.e = e
            self.done = True
        if self.e is not None:
            raise self.e
        return self.v


class LazyPool:
    """Each read made only when its answer is asked for: exactly the reads, in the order, of account_read before 2026-12-01."""

    def submit(self, fn, *a):
        return LazyFuture(fn, a)


def failing_post(base, down=(), log=None):
    """base's answers, except the read types in down ("clearinghouseState", "builder", ...), which fail as a dropped connection."""
    def post(url, json=None, timeout=None):
        name = "builder" if json["type"] == "clearinghouseState" and json.get("dex") else json["type"]
        if log is not None:
            log.append(name)
        if name in down:
            raise requests.ConnectionError(f"{name} did not answer")
        return base(url, json=json, timeout=timeout)
    return post


def outcome(fn):
    try:
        return ("ok", fn())
    except Exception as e:
        return ("raised", type(e).__name__, str(e))


SIDE_SETS = [(), ("userAbstraction",), ("spotClearinghouseState",), ("builder",), ("extraAgents",),
             ("spotClearinghouseState", "extraAgents"), ("builder", "extraAgents", "spotClearinghouseState"), ("clearinghouseState",), ("subAccounts",)]


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("mode", ["default", "unifiedAccount"])
@pytest.mark.parametrize("down", SIDE_SETS)
def test_account_read_parallel_equals_the_sequential_read_answer_for_answer_and_error_for_error(monkeypatch, partial, mode, down):
    monkeypatch.setattr(sw, "PARTIAL_ACCOUNT_READ", partial)
    base = fake_post(equity=1000.0, positions={"BTC": 0.01}, mode=mode, spot=5000.0 if mode == "unifiedAccount" else None, builder={"xyz:GOLD": 1.0})
    seq_log, par_log = [], []
    monkeypatch.setattr(M, "_read_pool", lambda: LazyPool())
    seq = outcome(lambda: M.account_read(ADDR, failing_post(base, down, seq_log)))
    monkeypatch.undo()                               # the real pool again (and the switch reset: set it once more)
    monkeypatch.setattr(sw, "PARTIAL_ACCOUNT_READ", partial)
    monkeypatch.setattr(M, "_net_down_until", 0.0)
    par = outcome(lambda: M.account_read(ADDR, failing_post(base, down, par_log)))
    assert par == seq                                # the same dict, or the same error type and text
    assert seq_log[0] == "clearinghouseState" and set(par_log) >= set(seq_log)
    if seq[0] == "ok" and partial:
        assert seq[1]["unread"] == [n for n, k in (("spot", "spotClearinghouseState"), ("builder_dex", "builder"), ("agents", "extraAgents"))
                                     if k in down and not (n == "spot" and mode == "unifiedAccount")]


def test_account_read_order_of_reads_before_the_change_is_what_lazy_scheduling_reproduces():
    log = []
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(M, "_read_pool", lambda: LazyPool())
        M.account_read(ADDR, failing_post(fake_post(), (), log))
    assert log == ["clearinghouseState", "userAbstraction", "spotClearinghouseState", "builder", "extraAgents", "subAccounts"]       # R-047: read last, never raised


def test_account_read_missing_account_value_still_raises_the_same_error():
    def post(url, json=None, timeout=None):
        if json["type"] == "clearinghouseState" and not json.get("dex"):
            return Resp({"marginSummary": {"totalMarginUsed": "0"}, "assetPositions": []})
        return fake_post()(url, json=json, timeout=timeout)
    with pytest.raises(RuntimeError, match="no accountValue"):
        M.account_read(ADDR, post)


def test_account_read_makes_its_five_reads_at_the_same_time():
    """Deterministic proof of concurrency: every read waits at a five-party barrier, which one-after-another reads can never pass."""
    gate, base = threading.Barrier(5, timeout=10), fake_post(equity=1234.0)

    def post(url, json=None, timeout=None):
        gate.wait()
        return base(url, json=json, timeout=timeout)
    assert M.account_read(ADDR, post)["equity"] == 1234.0


def test_account_read_latency_is_about_one_round_trip_not_five():
    rtt, base = 0.12, fake_post()

    def slow(url, json=None, timeout=None):
        time.sleep(rtt)
        return base(url, json=json, timeout=timeout)
    t = time.perf_counter()
    M.account_read(ADDR, slow)
    par = time.perf_counter() - t
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(M, "_read_pool", lambda: LazyPool())
        t = time.perf_counter()
        M.account_read(ADDR, slow)
        seq = time.perf_counter() - t
    assert seq >= 5 * rtt * 0.95 and par < 3 * rtt and par < 0.6 * seq, (par, seq)


# ================================================================================================ 2. SENT: the kept index
def reference(path: Path):
    """lookup_first's parse before 2026-12-01: the whole file, read as text, every call."""
    text = path.read_text(encoding="utf-8", errors="replace")
    ids, recs, corrupt = set(), {}, "�" in text
    for ln in text.splitlines():
        if not ln.strip():
            continue
        try:
            j = json.loads(ln)
        except (ValueError, RecursionError):
            corrupt = True
            continue
        if not isinstance(j, dict):
            corrupt = True
            continue
        c, ev = str(j.get("c") or "").strip().lower(), j.get("ev")
        if ev == inflight.OPEN and (not c or not str(j.get("coin") or "").strip()):
            corrupt = True
            continue
        if c:
            ids.add(c)
        if ev == inflight.OPEN:
            recs[c] = [M._coin_key(j["coin"]), None]
        elif ev == inflight.CLOSE and c in recs:
            recs[c][1] = j.get("outcome")
    return ids, recs, corrupt


def random_bytes(rng: random.Random, ids: list) -> bytes:
    k = rng.random()
    c = rng.choice(ids)
    if k < 0.35:
        return (json.dumps(inflight.open_line(c, rng.choice(["BTC", "eth", "SOL/USDC:USDC", "HYPE/USDC"]), 1, 0.1, "p", 1)) + "\n").encode()
    if k < 0.6:
        return (json.dumps({"c": c, "t": 2, "ev": "close", "outcome": rng.choice(list(inflight.OUTCOMES) + [None, "odd"])}) + "\n").encode()
    if k < 0.7:
        return (json.dumps({"c": c, "t": 3}) + rng.choice(["\n", "\r\n"])).encode()
    if k < 0.75:
        return b"\n"
    return rng.choice([b'{"c": "0xtorn", "ev": "open", "coin": "BT', b"\x00" * 8, b"\xff\xfe not utf-8", b'["c", "0x1"]',
                       b'{"t": 1, "ev": "open", "coin": "ETH"}', b"\xe2\x82"])     # torn, NUL, not text, not a record, no id, half a char


def test_sent_index_equals_a_whole_read_after_every_kind_of_write():
    """Property test (fixed seed): appends of every line kind, torn tails left and completed, compaction (a replace), in-place rewrites
    with a new size, truncation and a restart (the kept index forgotten). After each, the kept answer is the whole-read answer."""
    rng, p = random.Random(20261201), Path("state/mainnet/sent_cloids.jsonl")
    p.parent.mkdir(parents=True, exist_ok=True)
    ids = [f"0x{n:032x}" for n in range(40)]
    p.write_bytes(b'{"since": 1}\n')
    for step in range(700):
        r = rng.random()
        if r < 0.70:
            with open(p, "ab") as f:
                f.write(random_bytes(rng, ids))
        elif r < 0.78:
            inflight.append_lines(p, [inflight.open_line(rng.choice(ids), "BTC", 1, 1.0, "p", 5)])     # completes a torn tail first
        elif r < 0.82:
            lines = p.read_bytes().splitlines(keepends=True)
            write_durable(p, b"".join(lines[len(lines) // 2:]).decode("utf-8", errors="replace"), backup=False)     # compaction: replaced
        elif r < 0.86:
            body = p.read_bytes()
            with open(p, "wb") as f:                                         # rewritten in place, longer or shorter
                f.write(body[: max(0, len(body) - rng.randint(1, 40))] if rng.random() < 0.5 else body + random_bytes(rng, ids))
        elif r < 0.88:
            M._SENT_INDEX.clear()                                            # a restart
        elif r < 0.90:
            with open(p, "r+b") as f:                                        # truncated in place
                f.truncate(rng.randint(0, max(0, p.stat().st_size)))
        got = M._sent_index(p)
        assert got == reference(p), step
        for cid in rng.sample(ids, 3):
            for reduce in (False, True):
                coin = rng.choice(["BTC", "ETH", "SOL"])
                assert M.lookup_first(coin, cid, reduce, sent=p) == ref_lookup(p, coin, cid, reduce), (step, cid, coin, reduce)


def ref_lookup(p: Path, coin: str, cid: str, reduce_only: bool) -> str:
    ids, recs, corrupt = reference(p)
    hold = f"unresolved order on {coin}: reconcile before retry"
    if str(cid).strip().lower() in ids:
        return M.DUPLICATE_SKIP
    if reduce_only:
        return ""
    if corrupt:
        return f"{hold} (SENT corrupt)"
    live = [c for c, (k, out) in recs.items() if k == M._coin_key(coin) and out not in M._TERMINAL_OUTCOMES]
    return f"{hold} (in flight: {live[0]})" if live else ""


def test_sent_index_same_size_rewrite_in_place_is_seen_on_a_small_file():
    p = Path("state/mainnet/sent_cloids.jsonl")
    inflight.append_lines(p, [inflight.open_line("0xaaa1", "BTC", 1, 1.0, "p", 1)], header={"since": 1})
    assert M.lookup_first("BTC", "0xnew", False, sent=p).startswith("unresolved order on BTC")
    body = p.read_bytes()
    p.write_bytes(body.replace(b'"BTC"', b'"ETH"'))                    # same size, same file, maybe the same clock tick
    assert M.lookup_first("BTC", "0xnew", False, sent=p) == ""
    assert M.lookup_first("ETH", "0xnew", False, sent=p).startswith("unresolved order on ETH")


def test_sent_index_a_damaged_line_buried_mid_file_keeps_every_opening_held_until_the_file_is_rewritten():
    """Adversarial review: SENT corrupt must fail closed on the kept index exactly as on a whole read, wherever the damage sits."""
    M.STATE.mkdir(parents=True, exist_ok=True)
    good = [inflight.open_line(f"0x{n:032x}", "BTC", 1, 1.0, "p", n) for n in range(300)]
    closes = [{"c": f"0x{n:032x}", "t": n, "ev": "close", "outcome": "fill"} for n in range(300)]
    inflight.append_lines(M.SENT, good[:150] + closes[:150], header={"since": 0})
    with open(M.SENT, "ab") as f:
        f.write(b"\x00" * 64 + b"\n")                                    # a block the disk left zeroed, now far from both ends
    inflight.append_lines(M.SENT, good[150:] + closes[150:])
    assert M.SENT.stat().st_size > 4 * M._SENT_CHECK
    want = "unresolved order on ETH: reconcile before retry (SENT corrupt)"
    assert M.lookup_first("ETH", "0xe1", False) == want
    for n in range(5):                                                     # orders keep appending: the damage is still there
        M.record_sent(f"0xc{n:031x}", order={"coin": "SOL", "side": -1, "qty": 1.0, "pass": "p"})
        inflight.record_close(M.SENT, f"0xc{n:031x}", inflight.FILL)
        assert M.lookup_first("ETH", f"0xe{n + 2}", False) == want and M.lookup_first("ETH", f"0xe{n + 2}", True) == ""
        assert M._sent_index(M.SENT) == reference(M.SENT)
    M._SENT_INDEX.clear()                                                  # a restart reads it whole: the same answer
    assert M.lookup_first("ETH", "0xe9", False) == want
    lines = [ln for ln in M.SENT.read_bytes().splitlines(keepends=True) if b"\x00" not in ln]
    write_durable(M.SENT, b"".join(lines).decode("utf-8"), backup=False)  # compaction drops the damaged line (a replace)
    assert M.lookup_first("ETH", "0xea", False) == ""


class CountingJson:
    def __init__(self):
        self.loads_calls = 0

    def loads(self, *a, **k):
        self.loads_calls += 1
        return json.loads(*a, **k)

    def __getattr__(self, name):
        return getattr(json, name)


def test_sent_index_parses_only_the_lines_appended_since_its_last_read(monkeypatch):
    """The latency claim: a week of SENT (10,000 lines) is parsed once; each order after costs the lines it appended, not the file."""
    M.STATE.mkdir(parents=True, exist_ok=True)
    lines = []
    for n in range(5000):
        c = f"0x{n:032x}"
        lines += [inflight.open_line(c, "BTC", 1, 1.0, "p", n), {"c": c, "t": n, "ev": "close", "outcome": "fill"}]
    inflight.append_lines(M.SENT, lines, header={"since": 0})
    counter = CountingJson()
    monkeypatch.setattr(M, "json", counter)
    assert M.lookup_first("BTC", "0xnew1", False) == ""
    first = counter.loads_calls
    assert first == 10_001                                                # the header and every line, once
    for n in range(20):                                                   # 20 orders: each records its line, then the next looks first
        cid = f"0xfeed{n:028x}"
        M.record_sent(cid, order={"coin": "ETH", "side": 1, "qty": 1.0, "pass": "p"})
        inflight.record_close(M.SENT, cid, inflight.FILL)
        before = counter.loads_calls
        assert M.lookup_first("ETH", f"0xnext{n:028x}", False) == ""
        assert counter.loads_calls - before == 2                          # its open and close lines, nothing else
    assert M.lookup_first("BTC", "0x" + f"{7:032x}", False) == M.DUPLICATE_SKIP
    t = time.perf_counter()
    M._SENT_INDEX.clear()
    M.lookup_first("BTC", "0xcold", False)
    cold = time.perf_counter() - t
    M.record_sent("0xwarm", order={"coin": "BTC", "side": 1, "qty": 1.0, "pass": "p"})
    t = time.perf_counter()
    M.lookup_first("SOL", "0xwarm2", False)
    warm = time.perf_counter() - t
    assert warm < cold, (warm, cold)


def test_sent_index_keeps_the_fail_closed_answers(monkeypatch):
    M.STATE.mkdir(parents=True, exist_ok=True)
    assert M.lookup_first("BTC", "0x1", False) == ""                      # no file yet: nothing sent from here
    M.record_sent("0xabc", order={"coin": "BTC", "side": 1, "qty": 1.0, "pass": "p"})
    assert M.lookup_first("BTC", "0x2", False).endswith("(in flight: 0xabc)")
    assert M.lookup_first("BTC", "0x2", True) == ""                       # a reduction is never held by another order's record
    with open(M.SENT, "ab") as f:
        f.write(b'{"c": "0xtorn", "ev": "op')                             # a torn last line: read, never kept
    assert M.lookup_first("ETH", "0x3", False).endswith("(SENT corrupt)")
    assert M.lookup_first("ETH", "0xabc", True) == M.DUPLICATE_SKIP
    M.SENT.unlink()
    assert M.lookup_first("BTC", "0xabc", False) == ""                    # gone: as with no file
    M.SENT.mkdir()
    assert "SENT unreadable" in M.lookup_first("BTC", "0x4", False) and M.lookup_first("BTC", "0x4", True) == ""


# ================================================================================================ 3. one exchange object for the loop
class Built:
    def __init__(self):
        self.n, self.closed = 0, 0

    def __call__(self, addr, key):
        self.n += 1
        ex = FakeEx()
        ex.session = type("S", (), {"close": lambda s: setattr(self, "closed", self.closed + 1)})()
        ex.built_for = (addr, self.n)
        return ex


def test_shared_exchange_is_kept_for_the_same_account_and_key_and_rebuilt_otherwise(monkeypatch):
    b, key = Built(), "0x" + "11" * 32
    ex1, how1 = M.shared_exchange(ADDR, key, b)
    ex2, how2 = M.shared_exchange(ADDR.upper().replace("0X", "0x"), key, b)
    assert (how1, how2) == ("built", "reused") and ex1 is ex2 and b.n == 1 and b.closed == 1     # pooled sockets closed before reuse
    assert ex2._apex_close_only is True                                    # an earlier pass's flag never carries over: fail closed
    assert key not in json.dumps({k: str(v) for k, v in M._EX.items()}) and key[2:] not in str(M._EX)     # a salted digest, never the key
    ex3, how3 = M.shared_exchange(ADDR, "0x" + "22" * 32, b)
    assert how3 == "built" and ex3 is not ex1 and b.n == 2                # another key: another object
    monkeypatch.setattr(M, "EX_MAX_AGE_H", 0.0)
    assert M.shared_exchange(ADDR, "0x" + "22" * 32, b)[1] == "built" and b.n == 3     # past its age: the markets are read again
    monkeypatch.setattr(M, "EX_MAX_AGE_H", 1.0)
    M.drop_exchange()
    assert M._EX == {} and M.shared_exchange(ADDR, "0x" + "22" * 32, b)[1] == "built" and b.n == 4


def test_a_reused_signer_refuses_openings_until_the_pass_rebinds_it_and_never_refuses_a_close(monkeypatch):
    """Adversarial review: the kept object must not carry a close-only flag (or its absence) from one pass into the next. Reused, it is
    close-only at once; the signer then refuses an opening action and still signs a reduce-only one, until one_pass binds the pass's flag."""
    sent = []
    inner = FakeEx()
    inner.privatePostExchange = lambda request, *a, **k: sent.append(request) or {"status": "ok"}
    build = lambda addr, key: M.make_exchange(addr, key, factory=lambda cfg: inner)
    M._save(M.ARMED, {"at": "now"})
    ex, _ = M.shared_exchange(ADDR, "0x" + "11" * 32, build)
    ex._apex_close_only = False                                            # the first pass bound "not close-only"
    ex2, how = M.shared_exchange(ADDR, "0x" + "11" * 32, build)
    assert how == "reused" and ex2 is ex

    def action(reduce):
        return {"action": {"type": "order", "grouping": "na", "orders": [
            {"a": 0, "b": True, "p": "1", "s": "1", "r": reduce, "t": {"limit": {"tif": "Ioc"}}, "c": M.order_cloid(f"0x{int(reduce)}")}]}}
    with pytest.raises(RuntimeError, match="close-only"):
        ex2.privatePostExchange(action(False))
    ex2.privatePostExchange(action(True))                                  # a reduction is never blocked by it
    assert [r["action"]["orders"][0]["r"] for r in sent] == [True]
    ex2._apex_close_only = False                                           # what one_pass binds for a pass with no cap mismatch
    ex2.privatePostExchange(action(False))
    assert [r["action"]["orders"][0]["r"] for r in sent] == [True, False]


class CcxtLike:
    """What a reused ccxt object does with load_markets(): the markets are fetched once, then served from memory (ccxt 4.5.45)."""

    def __init__(self, world):
        self.world, self.fetches = world, 0
        self._loaded = False

    def __getattr__(self, name):
        return getattr(self.world, name)

    def load_markets(self, reload=False):
        if reload or not self._loaded:
            self.fetches += 1
            self._loaded = True
        return self.world.markets


def test_the_loop_builds_one_guarded_exchange_and_binds_each_pass_to_its_own_arm_record(monkeypatch, tmp_path):
    from tests import test_mainnet_e2e as e2e
    w = e2e.World()
    Path("state/fund/hl_shadow").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("APEX_HOST_ID", e2e.HOST)
    for name, val in (("mainnet_shares", lambda *a, **k: {"sleeves": {}, "carry": 1.0, "proposals": []}), ("throttle", lambda *a, **k: 1.0)):
        monkeypatch.setattr(dynamic, name, val)
    monkeypatch.setattr(M, "mainnet_extras", lambda now: ({}, []))
    for name, val in (("margin_modes", lambda *a, **k: {}), ("usdc_rates", lambda *a, **k: {}), ("weekend_of", lambda now: (now.floor("D"), False, False))):
        monkeypatch.setattr(se, name, val)
    monkeypatch.setattr(hx, "CONFIRM_S", 0)
    w.said = []
    monkeypatch.setattr(M, "_alert", w.said.append)
    M._save(M.ARMED, {"at": "now", "host": e2e.HOST})
    M.BOOK.mkdir(parents=True, exist_ok=True)
    e2e.ready(w, monkeypatch)
    objs, real = [], M.make_exchange

    def build(a, k):
        ex = real(a, k, factory=lambda cfg: CcxtLike(w))
        objs.append(ex)
        return ex
    monkeypatch.setattr(M, "make_exchange", build)
    env = {"HL_MAINNET_ADDRESS": e2e.ADDR, "HL_MAINNET_AGENT_KEY": e2e.AGENT_KEY, "APEX_HOST_ID": e2e.HOST}
    out = M.one_pass(env=env, post=w.post, reuse_exchange=True)
    assert out["status"] == "traded" and len(w.sent) == 3
    first_arm = M.armed()
    M._save(M.ARMED, {**first_arm, "at": "re-armed"})                     # the owner armed again between passes
    for k in range(3):
        assert M.one_pass(env=env, post=w.post, reuse_exchange=True, limits_only=bool(k % 2))["status"] == "watched"
    assert len(objs) == 1 and objs[0].fetches == 1                        # one object, its markets read once, four passes
    ex = M._EX["ex"]
    assert ex is objs[0] and ex._apex_expected_arm["at"] == "re-armed" and ex._apex_close_only is False
    assert len(w.sent) == 3 and w.said == []
    M.drop_exchange()                                                     # a failed pass: the next one builds anew
    M.one_pass(env=env, post=w.post, reuse_exchange=True)
    assert len(objs) == 2
    assert M.one_pass(env=env, post=w.post)["status"] == "watched" and len(objs) == 3     # without reuse: one object a pass, as before


def test_main_loop_asks_for_reuse_and_drops_the_object_after_a_failed_pass(monkeypatch):
    from apex import singleton
    from apex.live import restart_on_boot
    calls, dropped = [], []
    monkeypatch.setattr(singleton, "hold_or_exit", lambda name: None)
    monkeypatch.setattr(restart_on_boot, "on_restart", lambda: None)
    monkeypatch.setattr(M, "_release_on_signal", lambda: None)
    monkeypatch.setattr(M, "full_due", lambda now: False)
    monkeypatch.setattr(M, "flush_outbox", lambda *a, **k: {})
    monkeypatch.setattr(M, "_tell_once", lambda *a, **k: None)
    monkeypatch.setattr(M.time, "sleep", lambda s: None)
    monkeypatch.setattr(M, "drop_exchange", lambda: dropped.append(len(calls)))

    def one_pass(**k):
        calls.append(k)
        if len(calls) == 1:
            raise RuntimeError("a pass failed")
        return {"status": "off"}
    monkeypatch.setattr(M, "one_pass", one_pass)
    assert M.main(["--loop"]) == 1
    assert [c.get("reuse_exchange") for c in calls] == [True, True] and dropped == [1]


# ================================================================================================ 4. opt-in batching
@pytest.fixture
def offline(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("a test tried to use the network")
    monkeypatch.setattr(ccxt.hyperliquid, "fetch", boom)
    monkeypatch.setattr(requests.Session, "request", boom)
    monkeypatch.setattr(se, "margin_modes", lambda *a, **k: {})


def fill_all(req, refuse=(), rest=()):
    statuses = []
    for i, o in enumerate(req["action"]["orders"]):
        if o["c"] in refuse:
            statuses.append({"error": "Order could not immediately match against any resting orders."})
        elif o["c"] in rest:
            statuses.append({"resting": {"oid": 900 + i}})
        else:
            statuses.append({"filled": {"totalSz": o["s"], "avgPx": o["p"], "oid": 100 + i}})
    return ok_answer(statuses)


def mainnet_exchange(answers=None, coins=COINS):
    """A guarded mainnet exchange as one_pass builds it (make_exchange), real ccxt underneath. Each signed action is recorded with the SENT
    file as it was on disk at that moment. answers: a list of callables (req -> answer) or exceptions, one per action; default fill all."""
    actions, queue = [], list(answers or [])

    def factory(cfg):
        ex = ccxt.hyperliquid(cfg)
        ex.fetch_markets = lambda params={}: [market(c, bid, step) for c, (bid, step, _) in coins.items()]
        ex.fetch_currencies = lambda params={}: {}

        def post(request, *a, **k):
            req = json.loads(json.dumps(request))
            actions.append((req, M.SENT.read_text(encoding="utf-8") if M.SENT.exists() else ""))
            how = queue.pop(0) if queue else fill_all
            if isinstance(how, BaseException):
                raise how
            return as_ccxt(how(req))
        ex.privatePostExchange = post
        return ex
    addr, key = tc.throwaway_key()
    ex = M.make_exchange(addr, key, factory)
    return ex, actions


def batch_venue(monkeypatch, ex, use=0.1, batch=True, post=None):
    M._save(M.ARMED, {"at": "now"})
    if batch:
        M._save(M.CONFIG, {**M.config(), "mainnet_batch_orders": True})
    mids = {c: str(px) for c, (_, _, px) in COINS.items()}
    v = M.MainnetVenue(ex, ADDR, 5000.0, post or fake_post(mids=mids))
    monkeypatch.setattr(v, "real_account", lambda: (1000.0, {}, use))
    return v


def o(coin, cid, side=1, reduce=False, qty=None):
    step, px = COINS[coin][1], COINS[coin][2]
    return Order(coin, side, qty if qty is not None else max(step, round(40.0 / px / step) * step), reduce, px, cid)


def orders_of(req):
    return [(w["c"], w["r"]) for w in req["action"]["orders"]]


def test_batching_is_off_by_default_and_every_order_goes_through_submit_as_before(monkeypatch, offline):
    assert M.DEFAULTS["mainnet_batch_orders"] is False and "mainnet_batch_orders" in M.SWITCHES
    ex, actions = mainnet_exchange()
    v = batch_venue(monkeypatch, ex, batch=False)
    assert v.batches() is False
    fills = v.submit_many([o("BTC", "0x01"), o("ETH", "0x02", -1, True), o("SOL", "0x03")])
    assert all(f.ok for f in fills) and [len(r["action"]["orders"]) for r, _ in actions] == [1, 1, 1]
    assert [c for r, _ in actions for c, _ in orders_of(r)] == [M.order_cloid(c) for c in ("0x01", "0x02", "0x03")]   # plan order kept


def test_batching_sends_reductions_first_in_their_own_action_with_every_line_on_disk_before_it(monkeypatch, offline):
    ex, actions = mainnet_exchange()
    v = batch_venue(monkeypatch, ex)
    assert v.batches() is True
    batch = [o("BTC", "0x11"), o("ETH", "0x12", -1, True), o("SOL", "0x13"), o("AVAX", "0x14", 1, True), o("DOGE", "0x15")]
    fills = v.submit_many(batch)
    assert all(f.ok for f in fills) and [f.coin for f in fills] == ["BTC", "ETH", "SOL", "AVAX", "DOGE"]    # one fill per order, in order
    assert len(actions) == 2                                               # five orders, two signed actions (was five)
    red, opn = actions[0][0], actions[1][0]
    assert orders_of(red) == [(M.order_cloid("0x12"), True), (M.order_cloid("0x14"), True)]
    assert orders_of(opn) == [(M.order_cloid(c), False) for c in ("0x11", "0x13", "0x15")]
    pre = (M.ORDER_PREFIX + xs.host_tag(HOST)).lower()
    for req, on_disk in actions:                                           # SENT held every order's open line before its action went
        assert req["action"]["type"] == "order" and "builder" not in req["action"] and req.get("expiresAfter")
        for c, _ in orders_of(req):
            assert c.lower().startswith(pre) and f'"c": "{c.lower()}"' in on_disk and '"ev": "open"' in on_disk
    assert inflight.pending(M.SENT) == []                                  # every record closed on its fill
    closes = [json.loads(ln) for ln in M.SENT.read_text().splitlines() if '"close"' in ln]
    assert sorted(x["outcome"] for x in closes) == ["fill"] * 5


def test_batching_keeps_at_most_batch_max_orders_and_one_order_a_market_an_action(monkeypatch, offline):
    monkeypatch.setattr(M, "BATCH_MAX", 2)
    ex, actions = mainnet_exchange()
    v = batch_venue(monkeypatch, ex)
    fills = v.submit_many([o("BTC", "0x21"), o("ETH", "0x22"), o("SOL", "0x23"), o("AVAX", "0x24"), o("DOGE", "0x25")])
    assert all(f.ok for f in fills) and [len(r["action"]["orders"]) for r, _ in actions] == [2, 2, 1]
    actions.clear()
    monkeypatch.setattr(M, "BATCH_MAX", 40)
    fills = v.submit_many([o("BTC", "0x26"), o("ETH", "0x27"), o("BTC", "0x28")])        # BTC twice: its second order after the first
    assert all(f.ok for f in fills) and [orders_of(r) for r, _ in actions] == [
        [(M.order_cloid("0x26"), False), (M.order_cloid("0x27"), False)], [(M.order_cloid("0x28"), False)]]


def test_batching_an_unanswered_opening_holds_the_next_opening_in_its_market(monkeypatch, offline):
    ex, actions = mainnet_exchange([lambda req: fill_all(req, rest={M.order_cloid("0x31")})])
    v = batch_venue(monkeypatch, ex)
    fills = v.submit_many([o("BTC", "0x31"), o("ETH", "0x32"), o("BTC", "0x33")])
    assert not fills[0].ok and "unconfirmed" in fills[0].error and fills[1].ok
    assert fills[2].error == f"unresolved order on BTC: reconcile before retry (in flight: {M.order_cloid('0x31').lower()})"
    assert len(actions) == 1 and [r["c"] for r in inflight.pending(M.SENT)] == [M.order_cloid("0x31").lower()]


def test_batching_every_per_order_check_still_applies(monkeypatch, offline):
    ex, actions = mainnet_exchange()
    v = batch_venue(monkeypatch, ex)
    M.record_sent(M.order_cloid("0x41"))                                   # already sent: never again, opening or close
    M.record_sent(M.order_cloid("0x42"))
    real = M.sent_price
    monkeypatch.setattr(M, "sent_price", lambda ex_, sym, mid, side, slippage=None: mid * 1.5 if sym.startswith("SOL") else real(ex_, sym, mid, side))
    fills = v.submit_many([o("BTC", "0x41"), o("ETH", "0x42", -1, True), o("SOL", "0x43"), o("AVAX", "0x44"), o("DOGE", "0x45", -1, True)])
    assert fills[0].error == M.DUPLICATE_SKIP and fills[1].error == M.DUPLICATE_SKIP
    assert not fills[2].ok and "band" in fills[2].error.lower()            # price band, measured from the decision's mid
    assert fills[3].ok and fills[4].ok
    assert [orders_of(r) for r, _ in actions] == [[(M.order_cloid("0x45"), True)], [(M.order_cloid("0x44"), False)]]
    actions.clear()
    v._use = None
    monkeypatch.setattr(v, "real_account", lambda: (1000.0, {}, 0.95))    # MARGIN_MAX: openings held back, reductions go
    fills = v.submit_many([o("BTC", "0x46"), o("ETH", "0x47"), o("SOL", "0x48", -1, True), o("AVAX", "0x49", -1, True)])
    assert [f.error.startswith(MARGIN_SKIP) for f in fills[:2]] == [True, True] and fills[2].ok and fills[3].ok
    assert [orders_of(r) for r, _ in actions] == [[(M.order_cloid("0x48"), True), (M.order_cloid("0x49"), True)]]


def test_batching_under_halt_close_only_or_a_partial_read_only_reductions_go(monkeypatch, offline):
    ex, actions = mainnet_exchange()
    v = batch_venue(monkeypatch, ex)
    for setup, why in ((lambda: M.HALT.write_text("x"), "halted"), (lambda: setattr(v, "close_only", True), "close_only"),
                       (lambda: setattr(v, "unread", ["builder_dex"]), "partial account read")):
        M.HALT.unlink(missing_ok=True)
        v.close_only, v.unread, n = False, [], len(actions)
        setup()
        tag = f"{len(actions):02x}"
        fills = v.submit_many([o("BTC", f"0x5{tag}1"), o("ETH", f"0x5{tag}2", -1, True), o("SOL", f"0x5{tag}3", 1, True)])
        assert fills[0].error.startswith(why) and fills[1].ok and fills[2].ok, (why, fills)
        assert [[r for _, r in orders_of(q)] for q, _ in actions[n:]] == [[True, True]]
    M.HALT.unlink(missing_ok=True)
    assert M.armed() is not None
    M.ARMED.unlink()
    assert all(f.error == "not armed" for f in v.submit_many([o("BTC", "0x5a"), o("ETH", "0x5b", -1, True)]))


def test_batching_halt_or_a_new_arm_record_between_the_checks_and_the_signature_sends_nothing(monkeypatch, offline):
    ex, actions = mainnet_exchange()
    v = batch_venue(monkeypatch, ex)
    real = M.send_batch

    def halt_then_send(*a, **k):
        M.HALT.write_text("x")                                             # the owner's HALT lands mid-pass
        return real(*a, **k)
    monkeypatch.setattr(M, "send_batch", halt_then_send)
    fills = v.submit_many([o("BTC", "0x61"), o("ETH", "0x62")])
    assert [f.error for f in fills] == ["halted: HALT refuses opening orders, reductions only"] * 2 and actions == []
    closes = {json.loads(ln)["c"]: json.loads(ln)["outcome"] for ln in M.SENT.read_text().splitlines() if '"close"' in ln}
    assert closes == {M.order_cloid("0x61").lower(): "unsent", M.order_cloid("0x62").lower(): "unsent"}     # provably never sent
    fills = v.submit_many([o("SOL", "0x63", -1, True), o("AVAX", "0x64", -1, True)])
    assert all(f.ok for f in fills) and len(actions) == 1                  # reductions are never blocked by HALT
    M.HALT.unlink()
    arm = M.armed()
    setattr(ex, "_apex_expected_arm", arm)

    def rearm_then_send(*a, **k):
        M._save(M.ARMED, {**arm, "at": "someone else"})
        return real(*a, **k)
    monkeypatch.setattr(M, "send_batch", rearm_then_send)
    fills = v.submit_many([o("BTC", "0x65", -1, True), o("ETH", "0x66", -1, True)])
    assert all("arm record changed" in f.error for f in fills) and len(actions) == 1


def test_batching_a_refused_leg_is_closed_as_refused_and_the_others_fill(monkeypatch, offline):
    ex, actions = mainnet_exchange([lambda req: fill_all(req, refuse={M.order_cloid("0x72")})])
    v = batch_venue(monkeypatch, ex)
    fills = v.submit_many([o("BTC", "0x71"), o("ETH", "0x72"), o("SOL", "0x73")])
    assert fills[0].ok and fills[2].ok and not fills[1].ok and fills[1].error.startswith("venue refused: Order could not immediately match")
    outcomes = {json.loads(ln)["c"]: json.loads(ln)["outcome"] for ln in M.SENT.read_text().splitlines() if '"close"' in ln}
    assert outcomes[M.order_cloid("0x72").lower()] == "reject" and inflight.pending(M.SENT) == []


def test_batching_an_action_that_could_not_be_built_goes_order_by_order_under_reopened_records(monkeypatch, offline):
    ex, actions = mainnet_exchange()
    v = batch_venue(monkeypatch, ex)
    monkeypatch.setattr(E, "batch_request", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("the action built is not one plain order per leg")))
    fills = v.submit_many([o("BTC", "0x81"), o("ETH", "0x82")])
    assert all(f.ok for f in fills) and [len(r["action"]["orders"]) for r, _ in actions] == [1, 1]
    evs = [(json.loads(ln)["ev"], json.loads(ln).get("outcome")) for ln in M.SENT.read_text().splitlines() if M.order_cloid("0x81").lower() in ln]
    assert evs == [("open", None), ("close", "unsent"), ("open", None), ("close", "fill")]


def test_batching_a_lost_answer_is_looked_up_never_resent_blind_and_only_reductions_go_again(monkeypatch, offline):
    """The action's answer never came. Once the exchange's own clock is past its expiry and it knows none of the ids, the batch provably
    never reached the book: the reductions go again on their own (a close is never left behind), the openings wait for the next pass."""
    monkeypatch.setattr(E.time, "sleep", lambda s: None)
    lookups = []

    def info_post(url, json=None, timeout=None):
        lookups.append(json["type"])
        if json["type"] == "orderStatus":
            return Resp({"status": "unknownOid"})
        if json["type"] == "userFillsByTime":
            return Resp([])
        if json["type"] == "clearinghouseState" and not json.get("dex"):
            return Resp({"time": 10 ** 15})
        return fake_post()(url, json=json, timeout=timeout)
    lost = requests.ConnectionError("reply lost")
    ex, actions = mainnet_exchange([lost, fill_all, fill_all, lost])      # the reductions' action, their two resends, the openings' action
    v = batch_venue(monkeypatch, ex, post=info_post)
    fills = v.submit_many([o("BTC", "0x91", -1, True), o("ETH", "0x92", -1, True), o("SOL", "0x93"), o("AVAX", "0x94")])
    assert fills[0].ok and fills[1].ok                                     # sent again, one by one, under reopened records
    assert fills[2].error.startswith(STALE_SKIP) and fills[3].error.startswith(STALE_SKIP) and E.is_venue_skip(fills[2])
    assert [len(r["action"]["orders"]) for r, _ in actions] == [2, 1, 1, 2]
    assert "orderStatus" in lookups and inflight.pending(M.SENT) == []


def test_batching_an_unprovable_answer_leaves_every_record_open_for_reconcile(monkeypatch, offline):
    ex, actions = mainnet_exchange([requests.ConnectionError("reply lost")])
    v = batch_venue(monkeypatch, ex)                                       # fake_post cannot answer orderStatus: nothing is established
    fills = v.submit_many([o("BTC", "0xa1"), o("ETH", "0xa2")])
    assert all(not f.ok and "unconfirmed fill: reconcile before retry" in f.error for f in fills) and len(actions) == 1
    assert sorted(r["c"] for r in inflight.pending(M.SENT)) == sorted(M.order_cloid(c).lower() for c in ("0xa1", "0xa2"))
    assert M.lookup_first("BTC", M.order_cloid("0xa3"), False).startswith("unresolved order on BTC")     # and the coin holds


def test_the_signer_still_refuses_a_batch_under_another_machines_name(monkeypatch, offline):
    ex, actions = mainnet_exchange()
    v = batch_venue(monkeypatch, ex)
    real = M.send_batch

    def rename_then_send(*a, **k):
        monkeypatch.setenv("APEX_HOST_ID", "another-host")                 # the ids were made under this machine's tag
        return real(*a, **k)
    monkeypatch.setattr(M, "send_batch", rename_then_send)
    fills = v.submit_many([o("BTC", "0xb1"), o("ETH", "0xb2")])
    assert actions == [] and not any(f.ok for f in fills)                  # own_order_refusal: nothing left this process


def test_the_dry_run_venue_never_batches(monkeypatch, offline):
    ex, actions = mainnet_exchange()
    v = batch_venue(monkeypatch, ex)
    v.dry = True
    assert v.batches() is False


# ================================================================================================ 5. carry_sameday
def write_targets(path: Path, legs, as_of: str = "2026-11-17", hype=True):
    path.parent.mkdir(parents=True, exist_ok=True)
    d = {"as_of": as_of, "binance_sleeve_perps": legs}
    if hype:
        d["hype_sleeve"] = {"spot_HYPE": 0.0, "perp_HYPE": 0.0}
    path.write_text(json.dumps(d), encoding="utf-8")


def test_carry_sameday_is_off_by_default_and_changes_nothing_while_off():
    cfg = M.config()
    assert cfg["carry_sameday"] is False and "carry_sameday" in M.SWITCHES
    write_targets(M.CARRY_SAMEDAY_TARGETS, {"BTC": 0.01})
    for runner, late in (("stack_core", hx.TARGETS), ("stack", hx.TARGETS), ("stack_combo", se.TARGETS_N)):
        c = {**cfg, "runner": runner}
        assert M.carry_targets(c, NOW)[0] == late and M.run_kwargs(c)["targets_path"] == late
    with pytest.raises(ValueError):
        M.set_config({"carry_sameday": "true"})
    M._save(M.CONFIG, {**M.config(), "carry_sameday": "true"})              # typed by hand as a string: off
    assert M.carry_targets({**M.config(), "runner": "stack_core"}, NOW)[0] == hx.TARGETS


@pytest.mark.parametrize("legs,as_of,hype,why", [
    (None, None, True, "FileNotFoundError"),
    ({"BTC": 0.01}, "2026-11-10", True, "h old"),                          # stale: older than the runners' data-age limit
    ({"BTC": 0.01}, "2026-11-19", True, "h old"),                          # from the future: a wrong clock, not fresh
    ({"BTC": "NaN"}, "2026-11-17", True, "non-finite"),
    ({}, "2026-11-17", True, "no carry legs"),
    ({"BTC": 0.01}, "2026-11-17", False, "no carry legs"),
])
def test_carry_sameday_on_falls_back_to_the_day_late_file_whenever_its_own_is_not_usable(legs, as_of, hype, why):
    M.set_config({"carry_sameday": True})
    if legs is not None:
        write_targets(M.CARRY_SAMEDAY_TARGETS, legs, as_of, hype)
    path, detail = M.carry_targets({**M.config(), "runner": "stack_core"}, NOW)
    assert path == hx.TARGETS and why in detail and "day-late carry in use" in detail


def test_carry_sameday_on_switches_the_stack_runners_to_the_same_day_file_without_a_code_change():
    M.set_config({"carry_sameday": True})
    write_targets(M.CARRY_SAMEDAY_TARGETS, {"BTC": 0.01, "ETH": -0.01}, "2026-11-17")
    for runner in ("stack_core", "stack"):
        assert M.carry_targets({**M.config(), "runner": runner}, NOW) == (M.CARRY_SAMEDAY_TARGETS, "same-day carry signal (hl_core_sameday_targets.json, as of 2026-11-17)")
    combo = M.carry_targets({**M.config(), "runner": "stack_combo"}, NOW)
    assert combo[0] == se.TARGETS_N and "no same-day targets file" in combo[1]
    r = M.readiness(NOW, fake_post(), cfg={**M.config(), "runner": "stack_core"}, save=False)
    assert r["carry_signal"] == {"sameday": True, "targets": M.CARRY_SAMEDAY_TARGETS.as_posix(),
                                 "detail": "same-day carry signal (hl_core_sameday_targets.json, as of 2026-11-17)"}
    assert "carry_signal" not in {i["key"] for i in r["items"]}            # information only: never an item, never blocks arming


def test_carry_sameday_on_names_the_same_day_file_to_the_runner(monkeypatch):
    """stack_exec.run reads the file run_kwargs names (targets_path): on, the same-day weights are what the pass trades."""
    M.set_config({"carry_sameday": True})
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    write_targets(M.CARRY_SAMEDAY_TARGETS, {"BTC": 0.004}, str((now - pd.Timedelta(days=1)).date()))
    write_targets(hx.TARGETS, {"ETH": 0.004}, str((now - pd.Timedelta(days=1)).date()))
    kw = M.run_kwargs({**M.config(), "runner": "stack"})
    assert hx.read_targets(kw["targets_path"])["binance_sleeve_perps"] == {"BTC": 0.004}


# ================================================================================================ 6. S01: pilot_renorm
S01 = {**{f"C{i:02d}": (0.0156 if i % 2 == 0 else -0.0150) for i in range(27)}, **{f"S{i:02d}": 0.008 for i in range(5)}}


def test_s01_shape_clips_27_of_32_legs_at_3x_carry_and_renorm_clips_none(monkeypatch, tmp_path):
    """Why 27/32 clip: stack_targets doubles the file and stack_core carries 3x, so a 1.56 % file weight is 9.4 % of equity against the 5 %
    cap. The clip flattens those 27 legs to one size (equal weight); pilot_renorm instead lowers the multiplier until the largest leg is at
    the cap, so every leg keeps its share of the signal and none is larger than the clip would have left it."""
    write_targets(hx.TARGETS, S01)
    cfg = {**M.config(), "runner": "stack_core"}
    off = M.readiness(NOW, fake_post(), cfg=cfg, save=False)["pilot_clipping_audit"]
    assert (off["status"], off["clipped_count"], off["total_count"], off["clip_mode"]) == ("WARN", 27, 32, "clip")
    M.set_config({"pilot_renorm": True})
    on = M.readiness(NOW, fake_post(), cfg={**M.config(), "runner": "stack_core"}, save=False)["pilot_clipping_audit"]
    assert (on["status"], on["clipped_count"], on["total_count"], on["clip_mode"]) == ("OK", 0, 32, "renorm")
    assert on["scale"] < Decimal(6) and on["scale"] * Decimal("0.0156") <= Decimal("0.05")
    k, note = M.renorm_carry((3.0, "carry at 3.0x"), hx.TARGETS)
    assert k == pytest.approx(0.05 / (2 * 0.0156)) and k < 3.0 and "S01 renorm" in note
    for w in S01.values():
        assert 2 * k * abs(w) <= 0.05 + 1e-12 and 2 * k * abs(w) <= min(2 * 3.0 * abs(w), 0.05) + 1e-12
    assert M.MAX_COIN == 0.05 and M.MAX_GROSS == 2.0                      # the hard limits are not touched


def test_renorm_lands_the_largest_leg_exactly_at_the_cap_in_the_runners_arithmetic_and_the_risk_officer_clips_nothing():
    """Adversarial review: exact 5 %. The runner computes 2 x (w x k) in floats; the renormed k puts the largest leg at or under 0.05 in
    that arithmetic (never 0.05000000000000001), and desk.risk.review on the book then clips no leg."""
    from apex.desk.risk import RiskLimits, review
    rng = random.Random(11)
    for case in range(200):
        legs = S01 if case == 0 else {f"C{i}": rng.uniform(-0.03, 0.03) for i in range(rng.randint(2, 50))}
        write_targets(hx.TARGETS, legs)
        k, _ = M.renorm_carry((3.0, "n"), hx.TARGETS)
        book = {c: 2.0 * (float(w) * k) for c, w in legs.items()}
        top = max(abs(v) for v in book.values())
        assert top <= M.MAX_COIN and (k == 3.0 or top > M.MAX_COIN * (1 - 1e-12)), (case, top)
        d = review(book, {}, 10_000.0, 1.0, cycle_id="s01", limits=RiskLimits(max_gross=1e9, max_coin=M.MAX_COIN, max_turnover=1e9, max_data_age_h=48))
        assert not [n for n in d.notes if "clipped" in n], (case, d.notes)


def test_renorm_never_raises_the_multiplier_and_never_lets_a_leg_past_its_clipped_size():
    rng = random.Random(7)
    for _ in range(300):
        legs = {f"C{i}": rng.uniform(-0.05, 0.05) for i in range(rng.randint(1, 60))}
        write_targets(hx.TARGETS, legs)
        k = rng.uniform(0.0, 6.0)
        k2, _ = M.renorm_carry((k, "n"), hx.TARGETS)
        assert k2 <= k
        for w in legs.values():
            assert 2 * k2 * abs(w) <= min(2 * k * abs(w), M.MAX_COIN) + 1e-12


@pytest.mark.parametrize("body", [None, "not json", json.dumps({"as_of": "x", "binance_sleeve_perps": {"BTC": "NaN"}})])
def test_renorm_on_unreadable_targets_leaves_the_multiplier_and_the_hard_clip(body):
    if body is not None:
        hx.TARGETS.parent.mkdir(parents=True, exist_ok=True)
        hx.TARGETS.write_text(body, encoding="utf-8")
    assert M.renorm_carry((3.0, "carry at 3.0x"), hx.TARGETS) == (3.0, "carry at 3.0x")


def test_renorm_is_off_by_default_and_the_hook_keeps_its_signature_for_the_runner(monkeypatch):
    cfg = M.config()
    assert cfg["pilot_renorm"] is False and "pilot_renorm" in M.SWITCHES
    for runner in ("stack", "stack_combo"):
        assert M.run_kwargs({**cfg, "runner": runner})["carry_scale"] is M.mainnet_carry      # off: the very same hook as before
    write_targets(hx.TARGETS, S01)
    monkeypatch.setattr(dynamic, "mainnet_shares", lambda *a, **k: {"sleeves": {}, "carry": 3.0, "proposals": []})
    seen = []
    monkeypatch.setattr(dynamic, "throttle", lambda state, equity=None: seen.append(equity) or 1.0)
    M.set_config({"pilot_renorm": True})
    for runner in ("stack_core", "stack"):
        hook = M.run_kwargs({**M.config(), "runner": runner})["carry_scale"]
        kw = se._carry_kw(hook, lambda: 4321.0, M.BOOK)
        assert kw == {"equity": 4321.0, "book": M.BOOK}                    # the throttle still gets the pass's equity
        k, note = hook(NOW, **kw)
        assert k == pytest.approx(0.05 / (2 * 0.0156)) and "S01 renorm" in note
    assert 4321.0 in seen


def test_batching_flushes_pending_openings_before_margin_ttl_refresh_preventing_ceiling_breach(monkeypatch, offline):
    """Audit P1-1 regression: if MARGIN_TTL_S expires mid-batch, pending openings MUST flush to the exchange
    before margin_use() re-reads real_account(), so prepared-but-unsent orders are never forgotten."""
    from apex.live import oms_switches as sw
    monkeypatch.setattr(sw, "MARGIN_INCLUDE_ORDER", True)
    clock = [100.0]
    monkeypatch.setattr(M.time, "monotonic", lambda: clock[0])
    state = {"used": 700.0}                                                # $1,000 equity, 70% margin used

    def settle_with_margin(req):
        for leg in req["action"]["orders"]:
            state["used"] += float(leg["s"]) * float(leg["p"])
        return fill_all(req)

    ex, actions = mainnet_exchange([settle_with_margin, settle_with_margin, settle_with_margin])
    v = batch_venue(monkeypatch, ex, use=0.70, batch=True)
    monkeypatch.setattr(v, "real_account", lambda: (1000.0, {}, state["used"] / 1000.0))
    monkeypatch.setattr(v, "leverage", lambda coin: 1.0)                   # 1x conservative: each $40 order = +4% margin
    orig_prepare = v._prepare
    prep_calls = [0]

    def slow_prepare(order):
        prep_calls[0] += 1
        res = orig_prepare(order)
        if prep_calls[0] == 2:
            clock[0] += M.MARGIN_TTL_S + 1.0                               # TTL expires right after 2nd opening is prepared
        return res

    monkeypatch.setattr(v, "_prepare", slow_prepare)
    batch = [o("BTC", "0xe1"), o("ETH", "0xe2"), o("SOL", "0xe3"), o("AVAX", "0xe4"), o("DOGE", "0xe5")]
    fills = v.submit_many(batch)
    assert [f.ok for f in fills] == [True, True, False, False, False]
    assert all(f.error.startswith(MARGIN_SKIP) for f in fills[2:])
    assert state["used"] / 1000.0 <= M.MARGIN_MAX + 1e-9
    assert len(actions) == 1 and len(actions[0][0]["action"]["orders"]) == 2


def test_prepare_isolates_ccxt_decimal_context_mutation(monkeypatch, offline):
    """Audit cross-cutting regression: ccxt decimal_to_precision mutates thread-global rounding & Underflow trap;
    MainnetVenue._prepare must keep the caller's Decimal context intact."""
    import decimal
    ex, _ = mainnet_exchange()
    orig_amt = ex.amount_to_precision
    orig_px = ex.price_to_precision

    def mutating_amt(sym, qty):
        ctx = decimal.getcontext()
        ctx.rounding = decimal.ROUND_HALF_UP
        ctx.traps[decimal.Underflow] = True
        return orig_amt(sym, qty)

    def mutating_px(sym, px):
        ctx = decimal.getcontext()
        ctx.rounding = decimal.ROUND_HALF_UP
        ctx.traps[decimal.Underflow] = True
        return orig_px(sym, px)

    monkeypatch.setattr(ex, "amount_to_precision", mutating_amt)
    monkeypatch.setattr(ex, "price_to_precision", mutating_px)
    v = batch_venue(monkeypatch, ex, batch=False)
    with decimal.localcontext() as ctx:
        ctx.rounding = decimal.ROUND_HALF_EVEN
        ctx.traps[decimal.Underflow] = False
        f = v.submit(o("BTC", "0xf1"))
        assert f.ok
        assert decimal.getcontext().rounding == decimal.ROUND_HALF_EVEN
        assert decimal.getcontext().traps[decimal.Underflow] is False


def test_unbuilt_batch_fallback_refuses_opening_when_halted_but_allows_close(monkeypatch, offline):
    """Audit minor fix: _settle unbuilt-batch fallback must re-check HALT/close_only for openings, never blocking closes."""
    from types import SimpleNamespace
    from apex.desk.execution import LEG_UNSENT
    ex, actions = mainnet_exchange()
    v = batch_venue(monkeypatch, ex, batch=True)
    p_open = v._prepare(o("BTC", "0xf2", side=1, reduce=False))
    p_close = v._prepare(o("ETH", "0xf3", side=-1, reduce=True))
    assert not isinstance(p_open, M.Fill) and not isinstance(p_close, M.Fill)
    M.HALT.write_text("operator halt", encoding="utf-8")
    try:
        r_unbuilt = SimpleNamespace(state=LEG_UNSENT, via="unbuilt", error="unbuilt", filled=0.0, avg=None)
        f_open = v._settle(p_open, r_unbuilt)
        assert not f_open.ok and "halted" in f_open.error
        assert len(actions) == 0
        f_close = v._settle(p_close, r_unbuilt)
        assert f_close.ok and len(actions) == 1
    finally:
        M.HALT.unlink(missing_ok=True)


def test_batching_keeps_margin_ceiling_even_when_ttl_expires_inside_prepare(monkeypatch, offline):
    """Audit P1-1 intra-prepare race: even if MARGIN_TTL_S expires AFTER submit_many enters _prepare
    (before margin_use() runs), _group_margin_usd preserves all prepared-but-unsent openings."""
    from apex.live import oms_switches as sw
    monkeypatch.setattr(M, "MARGIN_TTL_S", 5.0)
    monkeypatch.setattr(sw, "MARGIN_INCLUDE_ORDER", True)
    ex, actions = mainnet_exchange()
    v = batch_venue(monkeypatch, ex, use=0.70, batch=True)

    def filled_notional():
        return sum(float(w["s"]) * float(w["p"]) for req, _ in actions for w in req["action"]["orders"])

    monkeypatch.setattr(v, "real_account", lambda: (1000.0, {}, 0.70 + filled_notional() / 1000.0))
    orig_prepare = v._prepare

    def slow_inside_prepare(order):
        if getattr(v, "_use_at", None) is not None:
            v._use_at -= 6.0                                               # expires INSIDE _prepare before margin_use()
        return orig_prepare(order)

    monkeypatch.setattr(v, "_prepare", slow_inside_prepare)
    fills = v.submit_many([o(c, f"0xd{i}") for i, c in enumerate(["BTC", "ETH", "SOL", "AVAX", "DOGE"])])
    after = 0.70 + filled_notional() / 1000.0
    assert [f.ok for f in fills] == [True, True, False, False, False]
    assert all(f.error.startswith(MARGIN_SKIP) for f in fills[2:])
    assert after <= M.MARGIN_MAX + 1e-9 and v._group_margin_usd == 0


# ================================================================================================ 7. Wave 48-A Opus 5.5 hardening
def test_shared_exchange_dropped_on_market_metadata_refusals_but_kept_on_normal_refusals(monkeypatch, offline):
    """Opus 5.5 hardening: any size/price/tick/precision/unknown-asset refusal in submit() or submit_many() drops the
    cached shared_exchange so the next pass reloads fresh market tables; non-metadata refusals keep it cached."""
    assert M._is_market_metadata_refusal(ccxt.BadSymbol("does not have market symbol XYZ/USDC:USDC")) is True
    assert M._is_market_metadata_refusal(ccxt.InvalidOrder("Order has invalid size")) is True
    assert M._is_market_metadata_refusal(ccxt.InvalidOrder("Price must be divisible by tick size")) is True
    assert M._is_market_metadata_refusal(ccxt.ExchangeError("Unknown asset")) is True
    assert M._is_market_metadata_refusal(KeyError("BTC/USDC:USDC")) is True
    assert M._is_market_metadata_refusal("Order has invalid price") is True
    assert M._is_market_metadata_refusal("Order could not immediately match against any resting orders.") is False
    assert M._is_market_metadata_refusal("Insufficient margin") is False
    assert M._is_market_metadata_refusal(ccxt.NetworkError("429 too many requests invalid price")) is False

    # 1. Single-order submit(): non-metadata refusal keeps shared_exchange; metadata refusal drops it
    ex, _ = mainnet_exchange()
    M._EX.update(ex=ex, address=ADDR.lower(), key="k", built=time.time())
    v = batch_venue(monkeypatch, ex, batch=False)
    orig_create = ex.create_order
    ex.create_order = lambda *a, **k: (_ for _ in ()).throw(ccxt.InvalidOrder("Order could not immediately match against any resting orders."))
    f_nometa = v.submit(o("BTC", "0xaa01"))
    assert not f_nometa.ok and M._EX.get("ex") is ex

    ex.create_order = lambda *a, **k: (_ for _ in ()).throw(ccxt.InvalidOrder("Order has invalid size"))
    f_size = v.submit(o("BTC", "0xaa02", -1, True))
    assert not f_size.ok and M._EX == {}

    # Dry-run never disturbs live shared_exchange cache
    M._EX.update(ex=ex, address=ADDR.lower(), key="k", built=time.time())
    v.dry = True
    v.submit(o("BTC", "0xaa03", -1, True))
    assert M._EX.get("ex") is ex
    v.dry = False
    ex.create_order = orig_create

    # 2. Batch submit_many() LEG_REFUSED: non-metadata refusal keeps cache; size/asset refusal drops cache
    def refuse_msg(msg):
        return lambda req: ok_answer([{"error": msg} for _ in req["action"]["orders"]])

    ex_b, _ = mainnet_exchange([refuse_msg("Order could not immediately match against any resting orders."),
                                refuse_msg("Price must be divisible by tick size")])
    M._EX.update(ex=ex_b, address=ADDR.lower(), key="k", built=time.time())
    vb = batch_venue(monkeypatch, ex_b, batch=True)
    fills1 = vb.submit_many([o("BTC", "0xaa11", -1, True), o("ETH", "0xaa12", -1, True)])
    assert all(not f.ok for f in fills1) and M._EX.get("ex") is ex_b

    fills2 = vb.submit_many([o("BTC", "0xaa13", -1, True), o("ETH", "0xaa14", -1, True)])
    assert all(not f.ok for f in fills2) and M._EX == {}


def test_one_pass_reloads_fresh_markets_immediately_after_flatten_metadata_refusal(monkeypatch, tmp_path):
    """Opus 5.5 hardening: if a FLATTEN close hits a stale-metadata refusal on a cached shared_exchange, drop_exchange()
    forces the very next pass (well inside EX_MAX_AGE_H) to build a fresh exchange and reload markets so FLATTEN completes."""
    from tests import test_mainnet_e2e as e2e
    w = e2e.World()
    Path("state/fund/hl_shadow").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("APEX_HOST_ID", e2e.HOST)
    for name, val in (("mainnet_shares", lambda *a, **k: {"sleeves": {}, "carry": 1.0, "proposals": []}), ("throttle", lambda *a, **k: 1.0)):
        monkeypatch.setattr(dynamic, name, val)
    monkeypatch.setattr(M, "mainnet_extras", lambda now: ({}, []))
    for name, val in (("margin_modes", lambda *a, **k: {}), ("usdc_rates", lambda *a, **k: {}), ("weekend_of", lambda now: (now.floor("D"), False, False))):
        monkeypatch.setattr(se, name, val)
    monkeypatch.setattr(hx, "CONFIRM_S", 0)
    monkeypatch.setattr(M, "_alert", lambda *a, **k: None)
    M._save(M.ARMED, {"at": "now", "host": e2e.HOST})
    M.BOOK.mkdir(parents=True, exist_ok=True)
    e2e.ready(w, monkeypatch)

    objs, real = [], M.make_exchange

    def build(a, k):
        idx = len(objs)
        inner = CcxtLike(w)
        if idx == 0:
            orig_create = w.create_order

            def stale_on_close(sym, typ, side, amt, px, params=None):
                if (params or {}).get("reduceOnly"):
                    raise ccxt.InvalidOrder("Order has invalid size")
                return orig_create(sym, typ, side, amt, px, params)
            inner.create_order = stale_on_close
        ex = real(a, k, factory=lambda cfg: inner)
        objs.append(ex)
        return ex

    monkeypatch.setattr(M, "make_exchange", build)
    env = {"HL_MAINNET_ADDRESS": e2e.ADDR, "HL_MAINNET_AGENT_KEY": e2e.AGENT_KEY, "APEX_HOST_ID": e2e.HOST}
    # Pass 1: build exchange #1, open positions normally
    out1 = M.one_pass(env=env, post=w.post, reuse_exchange=True)
    assert out1["status"] == "traded" and len(objs) == 1 and M._EX.get("ex") is objs[0]
    # Trigger FLATTEN: Pass 2 reuses exchange #1, hits stale "Order has invalid size" on reduceOnly close -> drops cache!
    M.FLATTEN.write_text("operator flatten\n", encoding="utf-8")
    out2 = M.one_pass(env=env, post=w.post, reuse_exchange=True)
    assert out2["status"] == "flatten_incomplete" and len(objs) == 1 and M._EX == {}
    # Pass 3 (immediately after, well inside EX_MAX_AGE_H=1h): builds fresh exchange #2 with reloaded markets -> FLATTEN succeeds!
    out3 = M.one_pass(env=env, post=w.post, reuse_exchange=True)
    assert out3["status"] == "flattened" and len(objs) == 2 and objs[1].fetches == 1


@pytest.mark.parametrize("hype_payload,why", [
    ({}, "missing perp_HYPE"),
    ({"spot_HYPE": 0.0}, "missing perp_HYPE"),
    ({"spot_HYPE": 0.0, "perp_HYPE": "NaN"}, "non-finite"),
    ({"spot_HYPE": 0.0, "perp_HYPE": "inf"}, "non-finite"),
    ({"spot_HYPE": 0.0, "perp_HYPE": None}, "missing hype_sleeve.perp_HYPE"),
    ({"spot_HYPE": 0.0, "perp_HYPE": True}, "boolean"),
    ({"spot_HYPE": "NaN", "perp_HYPE": 0.0}, "non-finite"),
])
def test_carry_sameday_validates_hype_sleeve_perp_hype_is_finite(hype_payload, why):
    M.set_config({"carry_sameday": True})
    M.CARRY_SAMEDAY_TARGETS.parent.mkdir(parents=True, exist_ok=True)
    doc = {"as_of": "2026-11-18", "binance_sleeve_perps": {"BTC": 0.01}, "hype_sleeve": hype_payload}
    M.CARRY_SAMEDAY_TARGETS.write_text(json.dumps(doc), encoding="utf-8")
    path, detail = M.carry_targets({**M.config(), "runner": "stack_core"}, NOW)
    assert path == hx.TARGETS and why in detail and "day-late carry in use" in detail


def test_carry_sameday_accepts_iso_utc_timestamps_and_today_intraday_without_accepting_72h_stale():
    """Opus 5.5 hardening: explicit ISO-8601 UTC timestamps (`as_of_utc` or ISO in `as_of`) enforce exact
    0h <= age <= 48h, while daily YYYY-MM-DD labels accept today's intraday targets (no false negative age)
    and reject >=48h-stale targets (never accepting 72h-stale files)."""
    M.set_config({"carry_sameday": True})
    cfg = {**M.config(), "runner": "stack_core"}

    def write_doc(doc):
        M.CARRY_SAMEDAY_TARGETS.parent.mkdir(parents=True, exist_ok=True)
        M.CARRY_SAMEDAY_TARGETS.write_text(json.dumps(doc), encoding="utf-8")

    base = {"binance_sleeve_perps": {"BTC": 0.01}, "hype_sleeve": {"spot_HYPE": 0.0, "perp_HYPE": -0.05}}

    # Today's intraday YYYY-MM-DD bar label (NOW = 2026-11-18 13:30 UTC -> 13.5h old): accepted!
    write_doc({**base, "as_of": "2026-11-18"})
    assert M.carry_targets(cfg, NOW)[0] == M.CARRY_SAMEDAY_TARGETS

    # 2-days-old YYYY-MM-DD (61.5h at 13:30, 71.5h at 23:30): rejected (never accepts ~72h-stale targets!)
    write_doc({**base, "as_of": "2026-11-16"})
    assert M.carry_targets(cfg, NOW)[0] == hx.TARGETS
    assert M.carry_targets(cfg, pd.Timestamp("2026-11-18 23:30"))[0] == hx.TARGETS

    # Explicit as_of_utc ISO-8601 UTC timestamp: exact 0h <= age <= 48h
    for ts_ok in ("2026-11-18T13:30:00Z", "2026-11-18T12:00:00+00:00", "2026-11-16T13:30:00Z"):
        write_doc({**base, "as_of": "2026-11-18", "as_of_utc": ts_ok})
        assert M.carry_targets(cfg, NOW)[0] == M.CARRY_SAMEDAY_TARGETS, ts_ok
    for ts_bad in ("2026-11-18T13:31:00Z", "2026-11-16T13:29:00Z", "2026-11-18", "not-a-timestamp", ""):
        write_doc({**base, "as_of": "2026-11-18", "as_of_utc": ts_bad})
        assert M.carry_targets(cfg, NOW)[0] == hx.TARGETS, ts_bad

    # Explicit ISO-8601 UTC timestamp directly inside `as_of`: exact 0h <= age <= 48h
    for ts_ok in ("2026-11-18T12:00:00Z", "2026-11-16T13:30:00+00:00"):
        write_doc({**base, "as_of": ts_ok})
        p, detail = M.carry_targets(cfg, NOW)
        assert p == M.CARRY_SAMEDAY_TARGETS and ts_ok in detail
    for ts_bad in ("2026-11-18T14:00:00Z", "2026-11-16T13:29:00Z"):
        write_doc({**base, "as_of": ts_bad})
        assert M.carry_targets(cfg, NOW)[0] == hx.TARGETS, ts_bad

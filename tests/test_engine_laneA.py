"""Lane A (review of 2026-11-18): the engine's faults an auditor's probes reproduced, each asserted here the way it must now behave.
Paper venues and the stand-in testnet exchange only: nothing here reaches a network or the live state."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pandas as pd
import pytest

from apex import fsutil
from apex.desk.execution import Order, PaperVenue
from apex.live import dynamic as dy
from apex.live import exch_stops as xs
from apex.live import fast_watch as fw
from apex.live import hl_core_exec as hx
from apex.live import order_gate as og
from apex.live import stack_exec as s
from apex.live import stack_testnet as tn
from tests.test_stack_exec import BASE, SAT, TN_MIDS, FakeEx, Setup, tn_open, tn_run

T0 = pd.Timestamp("2026-11-08 09:00")


@pytest.fixture(autouse=True)
def _offline(monkeypatch, tmp_path):
    for k in ("APEX_STACK_TESTNET", "HL_TESTNET_ADDRESS", "HL_TESTNET_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(s, "margin_modes", lambda *a, **k: {})
    monkeypatch.setattr(s, "usdc_rates", lambda *a, **k: {"supply": 0.03, "borrow": 0.05})
    monkeypatch.setattr(s, "LOCK", tmp_path / ".lock")
    monkeypatch.setattr(hx, "CONFIRM_S", 0)
    monkeypatch.setattr(tn, "FORCE_FILE", tmp_path / "FORCE")


def _crash(now, **k):
    raise IndexError("a sleeve's record could not be read")


def journal(path: Path) -> list:
    return [json.loads(x) for x in (path / "journal.jsonl").read_text(encoding="utf-8").splitlines()]


# ------------------------------------------------------------------------------------------------ 1: a tripped limit flattens first
@pytest.mark.parametrize("limits_only", [True, False])
def test_a_tripped_drawdown_flattens_even_when_the_extras_hook_raises(tmp_path, limits_only):
    u = Setup(tmp_path)
    assert u.go(T0, extras=lambda now: ({"BTC": 0.1}, []))[0]["status"] == "traded"
    u.mids["BTC"] *= 0.3
    u.mids["ETH"] *= 3.0
    r, _ = u.go(T0 + pd.Timedelta(hours=1), limits_only=limits_only, extras=_crash)
    assert r["status"] == "flattened" and r["trigger"].startswith("drawdown")
    assert not {c: q for c, q in u.qty().items() if q}
    last = json.loads((tmp_path / "last_run.json").read_text())
    assert last["status"] == "flattened" and last["last_traded"] == T0.isoformat()      # a flatten is not the day's trade


def test_an_operator_flatten_needs_no_targets_built(tmp_path):
    u = Setup(tmp_path)
    u.go(T0)
    (tmp_path / "FLATTEN").write_text("x")
    r, _ = u.go(T0 + pd.Timedelta(hours=1), extras=_crash, loader=lambda n: 1 / 0)
    assert r["status"] == "flattened" and r["trigger"] == "operator flatten" and not u.qty()


def test_an_extras_fault_holds_journals_and_alerts_but_cuts_a_funding_stopped_leg(tmp_path):
    u = Setup(tmp_path)
    assert u.go(T0, extras=lambda now: ({"BTC": 0.1}, []))[0]["status"] == "traded"
    before = dict(u.qty())
    u.rate = 0.002                                                   # the BTC long pays 0.2 %/h; the ETH short receives it
    u.go(T0 + pd.Timedelta(hours=1), extras=lambda now: ({"BTC": 0.1}, []))
    r, _ = u.go(T0 + pd.Timedelta(hours=2), extras=_crash)          # the second print stops BTC, and the sleeves cannot be read
    assert r["status"] == "error" and "IndexError" in r["fault"]
    assert [o["coin"] for o in r["orders"]] == ["BTC"] and all(o["reduce_only"] for o in r["orders"])     # the cut, and nothing new
    q = u.qty()
    assert "BTC" not in q and q["ETH"] == before["ETH"] and q["HYPE"] == before["HYPE"]
    line = journal(tmp_path)[-1]
    assert line["status"] == "error" and line["notes"][0].startswith("TARGETS NOT BUILT") and "BTC" in line["notes"][0]
    last = json.loads((tmp_path / "last_run.json").read_text())
    assert last["status"] == "error" and last["last_traded"] == T0.isoformat()          # hl_status alerts on "error"; nothing counted


def test_an_extras_fault_with_nothing_due_opens_nothing_and_is_journalled_every_hour(tmp_path):
    u = Setup(tmp_path)
    u.go(T0, extras=lambda now: ({"BTC": 0.1}, []))
    held = dict(u.qty())
    for h in (1, 2):
        r, _ = u.go(T0 + pd.Timedelta(hours=h), extras=_crash)
        assert r["status"] == "error" and not r.get("orders") and u.qty() == held
    assert [x["status"] for x in journal(tmp_path)][-2:] == ["error", "error"]
    r, _ = u.go(T0 + pd.Timedelta(hours=3), extras=lambda now: ({"BTC": 0.1}, []))
    assert r["status"] == "watched"                                  # mended: nothing was owed


def test_a_fade_fault_keeps_the_weekend_legs_and_does_not_rewrite_their_size(tmp_path, monkeypatch):
    u = Setup(tmp_path)
    sun = pd.Timestamp("2026-11-08")
    u.go(sun + pd.Timedelta(hours=1))
    u.go(sun + pd.Timedelta(hours=20, minutes=6))
    legs = json.loads((tmp_path / "fade_legs.json").read_text())
    q = dict(u.qty())
    assert any(c.startswith("xyz:") for c in q)

    def broken(*a, **k):
        raise OSError("the bar store is locked")
    monkeypatch.setattr(s, "fade_targets", broken)                   # the fade cannot be read at its exit hour
    r, _ = u.go(pd.Timestamp("2026-11-09 04:06"))
    assert r["status"] == "error" and "weekend fade" in r["fault"]
    assert {c: v for c, v in u.qty().items() if c.startswith("xyz:")} == {c: v for c, v in q.items() if c.startswith("xyz:")}
    assert json.loads((tmp_path / "fade_legs.json").read_text()) == legs      # never rewritten with a held book's zeros
    (tmp_path / "fade_legs.json").write_text("{not json")             # and an unreadable record of its size is a fault, not a crash
    r, _ = u.go(pd.Timestamp("2026-11-09 05:06"))
    assert r["status"] == "error" and "weekend fade" in r["fault"]


# ------------------------------------------------------------------------------------------------ 2: the state lock
def _dead_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def test_a_live_holder_keeps_the_lock_past_30_minutes_while_its_heartbeat_moves(tmp_path):
    p = tmp_path / ".lock"
    with s.state_lock(wait_s=0, path=p):
        token = p.read_text(encoding="utf-8")
        assert token.split()[0] == str(os.getpid())
        old = time.time() - s.LOCK_STALE_S - 60
        os.utime(p, (old, old))
        s.refresh_lock()                                             # the heartbeat a long pass gives at each phase and order
        assert time.time() - p.stat().st_mtime < 5
        with pytest.raises(s.Locked):
            with s.state_lock(wait_s=0, path=p):
                pass
        assert p.read_text(encoding="utf-8") == token
    assert not p.exists()


def test_a_lock_whose_holder_died_is_taken_over_at_once_and_a_hung_one_after_its_heartbeat_stops(tmp_path):
    p = tmp_path / ".lock"
    p.write_text(f"{_dead_pid()} {time.time():.6f} {s.host_id()}", encoding="utf-8")     # fresh, but its process is gone
    with s.state_lock(wait_s=0, path=p):
        assert p.read_text(encoding="utf-8").startswith(str(os.getpid())) and p.read_text(encoding="utf-8").endswith(s.host_id())
    p.write_text(f"{os.getpid()} {time.time():.6f} {s.host_id()}", encoding="utf-8")     # alive, but no heartbeat for 31 minutes
    old = time.time() - s.LOCK_STALE_S - 60
    os.utime(p, (old, old))
    with s.state_lock(wait_s=0, path=p):
        pass
    p.write_text(f"{os.getpid()} 1000.0 {s.host_id()}", encoding="utf-8")           # a PID reused by a process started after the lock
    with s.state_lock(wait_s=0, path=p):
        pass


def test_the_os_lock_keeps_out_a_holder_in_another_container_and_frees_at_once_when_it_dies(tmp_path):
    """Review of lane A, 1, then its second review, 5: deploy/compose.yml's containers share state/ but not PIDs. The OS lock on LOCK.os
    answers for any of them; a token file left by a holder that is gone (a container restarted) is replaced at once, not after 30 minutes."""
    import subprocess
    p = tmp_path / ".lock"
    root = str(Path(s.__file__).resolve().parents[2])                                  # the real state_lock in the other process: POSIX and Windows
    script = ("import sys; sys.path.insert(0, sys.argv[3]); from pathlib import Path; from apex.live import stack_exec as s\n"
              "with s.state_lock(wait_s=0, path=Path(sys.argv[2])):\n"
              "    open(sys.argv[2], 'w').write('4242 1.0 tick-container:4026532001'); print('held', flush=True); sys.stdin.readline()\n")
    holder = subprocess.Popen([sys.executable, "-c", script, "", str(p), root], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        with pytest.raises(s.Locked, match="tick-container"):
            with s.state_lock(wait_s=0, path=p):
                pass
    finally:
        holder.stdin.write("\n")
        holder.stdin.flush()
        holder.wait()
    assert p.read_text(encoding="utf-8").endswith("tick-container:4026532001")      # its token is left behind, its OS lock is not
    with s.state_lock(wait_s=0, path=p):
        assert p.read_text(encoding="utf-8").startswith(str(os.getpid()))
    for tok in (f"{_dead_pid()} {time.time() - 5:.6f} {s.host_id().split(':')[0]}:4026531999", f"{_dead_pid()} {time.time() - 5:.6f}"):
        p.write_text(tok, encoding="utf-8")                          # a restarted container's token, and one from the code before (dead PID)
        with s.state_lock(wait_s=0, path=p):
            pass


def test_a_token_from_before_the_os_lock_keeps_its_old_rule(tmp_path):
    """Second review, 5: a token without a host was written by a holder that took the file alone; its PID and heartbeat still decide."""
    p = tmp_path / ".lock"
    p.write_text(f"{os.getpid()} {time.time():.6f}", encoding="utf-8")             # alive, heartbeat fresh: wait
    waits = []
    with pytest.raises(s.Locked):
        with s.state_lock(wait_s=0, path=p, pause=waits.append):
            pass
    assert p.read_text(encoding="utf-8").split()[0] == str(os.getpid()) and len(p.read_text().split()) == 2
    old = time.time() - s.LOCK_STALE_S - 60
    os.utime(p, (old, old))                                          # its heartbeat stopped
    with s.state_lock(wait_s=0, path=p):
        pass


def test_every_retry_pauses_and_meets_the_deadline(tmp_path, monkeypatch):
    """Second review, 5: no busy spin (the old Windows branch went round without pausing while the token file could not be read)."""
    p = tmp_path / ".lock"
    p.write_text(f"{os.getpid()} {time.time():.6f}", encoding="utf-8")
    clock, waits = [1000.0], []
    monkeypatch.setattr(s.time, "time", lambda: clock[0])

    def pause(sec):
        waits.append(sec)
        clock[0] += sec
    with pytest.raises(s.Locked):
        with s.state_lock(wait_s=5, path=p, pause=pause):
            pass
    assert waits == [1.0] * 5


def test_the_windows_process_check_declares_its_handle_types():
    import inspect
    src = inspect.getsource(s.pid_alive)
    assert "OpenProcess.argtypes, k32.OpenProcess.restype" in src and "wintypes.HANDLE" in src


def test_pid_alive_with_and_without_psutil(monkeypatch):
    dead = _dead_pid()
    assert s.pid_alive(os.getpid()) and not s.pid_alive(dead) and not s.pid_alive(0)
    assert not s.pid_alive(os.getpid(), since=1000.0)                # started long after the time the lock names
    monkeypatch.setitem(sys.modules, "psutil", None)                 # not installed: signal 0 on POSIX
    assert s.pid_alive(os.getpid()) and not s.pid_alive(dead)


def test_keepalive_looks_at_the_lock_again_just_before_each_stop():
    ps = (Path(__file__).resolve().parents[1] / "scripts" / "keepalive.ps1").read_text(encoding="utf-8")
    block = ps[ps.index("$restartFlag = "):ps.index("# Paper limits work without keys")]
    assert block.index("if (Test-Path $stateLock)", block.index("foreach")) < block.index("Stop-Process")
    assert "if (-not $deferred)" in block and block.index("if (-not $deferred)") < block.index("Remove-Item -LiteralPath $restartFlag")


# ------------------------------------------------------------------------------------------------ 3: atomic writes, and a gate fault is not a trade
def test_a_gate_whose_record_cannot_be_written_does_not_count_as_the_days_trade(tmp_path, monkeypatch):
    u = Setup(tmp_path)
    assert u.go(T0)[0]["status"] == "traded"
    real = og._save

    def flaky(path, d):
        if path.name == og.GATE_FILE:
            raise PermissionError(13, "The process cannot access the file because it is being used by another process")
        return real(path, d)
    monkeypatch.setattr(og, "_save", flaky)
    u.targets.write_text(json.dumps({**BASE, "as_of": "2026-11-08", "binance_sleeve_perps": {"BTC": 0.2, "ETH": -0.1}}), encoding="utf-8")
    t1 = T0 + pd.Timedelta(hours=21)
    r, _ = u.go(t1)
    assert r["gate"].get("error") and not hx.did_its_job(r)
    assert json.loads((tmp_path / "last_run.json").read_text())["last_traded"] == T0.isoformat()
    monkeypatch.setattr(og, "_save", real)
    r, _ = u.go(t1 + pd.Timedelta(hours=1))                          # the next hour trades the add the gate held back
    assert r["status"] == "traded" and [o for o in r["orders"] if o["coin"] == "BTC" and not o["reduce_only"]]
    assert json.loads((tmp_path / "last_run.json").read_text())["last_traded"] == (t1 + pd.Timedelta(hours=1)).isoformat()


@pytest.mark.parametrize("write", [lambda d: og._save(d / og.GATE_FILE, {"n": 1}), lambda d: dy._save(d / "allocation.json", {"n": 1}),
                                   lambda d: xs._write(d, {"n": 1})], ids=["order_gate", "dynamic", "exch_stops"])
def test_the_state_writers_retry_a_refused_replace_through_their_own_temporary_file(tmp_path, monkeypatch, write):
    tried, real = [], os.replace

    def refused_twice(src, dst):
        tried.append(Path(src).name)
        if len(tried) <= 2:
            raise PermissionError(5, "Access is denied")              # the Control Center reading the file, on Windows
        return real(src, dst)
    monkeypatch.setattr(fsutil.os, "replace", refused_twice)
    write(tmp_path)
    write(tmp_path)
    assert any(tried.count(n) >= 3 for n in tried) and len(set(tried)) >= 2       # retried on its own file; the next write has another
                                                                                   # (write_durable also writes <name>.bak first: lane E1)
    assert all(n.endswith(".tmp") and str(os.getpid()) in n for n in tried)
    assert not list(tmp_path.glob("*.tmp")) and [p.name for p in tmp_path.iterdir()]


def test_did_its_job_is_false_when_the_gate_failed():
    ok = {"status": "traded", "failed": 0, "hedge_gap": 0.0}
    assert hx.did_its_job(ok) and hx.did_its_job({**ok, "gate": {"passed": 3}})
    assert not hx.did_its_job({**ok, "gate": {"error": "PermissionError: 13"}})


# ------------------------------------------------------------------------------------------------ 4: an opening with no book lands on the shadow
def test_an_opening_that_finds_no_testnet_book_is_opened_on_the_shadow_the_next_hour(tmp_path):
    ex = FakeEx()
    ex.books = {"ETH": [[], []]}
    r = tn_run(tmp_path, ex)
    assert r["status"] == "traded" and "ETH" not in ex.pos
    t = tmp_path / "stack_c" / "testnet"
    assert json.loads((t / tn.HANDOFF).read_text())["coins"] == ["ETH"]
    r2 = tn_run(tmp_path, ex, now=SAT + pd.Timedelta(hours=1))
    shadow = lambda: json.loads((t / "shadow" / "paper_venue.json").read_text())["qty"]
    assert r2["status"] == "traded" and r2["testnet"]["handed_to_shadow"] == ["ETH"]
    assert shadow()["ETH"] < 0 and "ETH" not in ex.pos
    r3 = tn_run(tmp_path, ex, now=SAT + pd.Timedelta(hours=2))
    assert r3["status"] == "watched" and shadow()["ETH"] < 0 and not json.loads((t / tn.HANDOFF).read_text())["coins"]


# ------------------------------------------------------------------------------------------------ 5: readmit lets go of the paper leg only after the account took it
def test_a_readmitted_leg_the_account_refuses_stays_on_the_shadow(tmp_path, monkeypatch):
    monkeypatch.setitem(TN_MIDS, "ETH", 10.0)

    class Tiered(FakeEx):
        tier = False

        def create_order(self, sym, kind, side, amount, price, params):
            if self.tier and sym.startswith("ETH/"):
                raise ValueError('hyperliquid {"status":"err","response":"Order would exceed maximum position size for current leverage"}')
            return super().create_order(sym, kind, side, amount, price, params)
    monkeypatch.setattr(s, "margin_modes", lambda *a, **k: {"BTC": {"mode": "cross", "lev": 40, "delisted": False},
                                                             "ETH": {"mode": "cross", "lev": 25, "delisted": False}})
    ex = Tiered()
    ex.books = {"ETH": [[], []]}
    tn_run(tmp_path, ex)
    tn_run(tmp_path, ex, now=SAT + pd.Timedelta(hours=1))           # the handoff: ETH opened on the shadow
    t = tmp_path / "stack_c" / "testnet"
    sh = lambda: json.loads((t / "shadow" / "paper_venue.json").read_text())["qty"]
    leg = sh()["ETH"]
    assert leg < 0 and "ETH" not in ex.pos
    ex.books = {"ETH": [[{"px": "9.999", "sz": "1000000", "n": 1}], [{"px": "10.001", "sz": "1000000", "n": 1}]]}
    ex.tier = True
    (t / tn.NO_BOOK).write_text(json.dumps({"ETH": SAT.isoformat()}))
    r = tn_run(tmp_path, ex, now=SAT + pd.Timedelta(hours=23))
    assert "returned" not in r["testnet"] and r["testnet"]["readmit_kept"] == ["ETH"]
    assert sh()["ETH"] == pytest.approx(leg) and "ETH" not in ex.pos                     # held on the shadow throughout
    assert "split" not in json.loads((t / tn.HANDOFF).read_text()) and "ETH" in json.loads((t / tn.NO_BOOK).read_text())
    b = json.loads((t / tn.READMIT_BACKOFF).read_text())["ETH"]
    assert b["n"] == 1 and pd.Timestamp(b["until"]) == SAT + pd.Timedelta(hours=23 + 24) and not (t / tn.RETURNING).exists()
    r = tn_run(tmp_path, ex, now=SAT + pd.Timedelta(hours=24))      # settling changed nothing held: no forced pass (review of lane A, 5)
    assert r["status"] == "watched" and sh()["ETH"] == pytest.approx(leg) and "ETH" not in ex.pos
    (t / tn.NO_BOOK).write_text(json.dumps({"ETH": SAT.isoformat()}))
    r = tn_run(tmp_path, ex, now=SAT + pd.Timedelta(hours=40))      # inside its 24 hours: not tried, nothing forced
    assert r["status"] == "watched" and "readmit_kept" not in r["testnet"]
    r = tn_run(tmp_path, ex, now=SAT + pd.Timedelta(hours=48))      # tried again, refused again: 48 hours now
    b = json.loads((t / tn.READMIT_BACKOFF).read_text())["ETH"]
    assert r["testnet"]["readmit_kept"] == ["ETH"] and b["n"] == 2 and pd.Timestamp(b["until"]) == SAT + pd.Timedelta(hours=48 + 48)
    assert tn.READMIT_BACKOFF_H * 2 ** 9 > tn.READMIT_BACKOFF_MAX_H == 168.0


def test_a_leg_split_between_the_books_asks_for_one_pass_and_a_whole_move_clears_the_backoff(tmp_path, monkeypatch):
    monkeypatch.setattr(s, "margin_modes", lambda *a, **k: {"ETH": {"mode": "cross", "lev": 20}})
    ex = FakeEx()
    v, _ = tn_open(tmp_path, ex)
    v.listed.discard("ETH")
    v._m = None
    assert v.submit(Order("ETH", -1, 5.0, False, 10.0, "0x1")).ok
    later = pd.Timestamp.now(tz="UTC").tz_localize(None) + pd.Timedelta(hours=tn.READMIT_WAIT_H + 1)
    near = 10.2
    ex.books = {"ETH": [[{"px": str(near * 0.9999), "sz": "1000000", "n": 1}], [{"px": str(near * 1.0001), "sz": "1000000", "n": 1}]]}
    assert v.readmit(later) == ["ETH"] and json.loads((v.state / tn.RETURNING).read_text())["ETH"]["qty"] == -5.0
    ex.pos["ETH"] = -2.0                                             # the account took two of the five
    assert v.settle_returns() == ([], ["ETH"], ["ETH"]) and v.shadow.s["qty"]["ETH"] == pytest.approx(-3.0)
    hx._save(v.state / tn.READMIT_BACKOFF, {"ETH": {"n": 1, "until": "2000-01-01T00:00:00"}})
    v.shadow.s["qty"]["ETH"] = -3.0
    v.listed.add("ETH")
    v.__dict__["returning"] = {"ETH": {"qty": -3.0, "at": later.isoformat()}}
    ex.pos["ETH"] = -5.0                                             # the rest taken: whole on the account, its count cleared
    assert v.settle_returns() == (["ETH"], [], [])
    rec = json.loads((v.state / tn.READMIT_BACKOFF).read_text())["ETH"]
    assert "until" not in rec and rec["back_at"]                    # free to return; a new no-book within a week counts (lane H)


def test_legs_a_dead_pass_was_bringing_back_are_settled_by_the_next_pass(tmp_path, monkeypatch):
    """Review of lane A, 7b: RETURNING is kept from readmit() to settle_returns(); a pass that died between them leaves it."""
    monkeypatch.setattr(s, "margin_modes", lambda *a, **k: {"ETH": {"mode": "cross", "lev": 20}})
    ex = FakeEx()
    v, _ = tn_open(tmp_path, ex)
    v.listed.discard("ETH")
    v._m = None
    assert v.submit(Order("ETH", -1, 5.0, False, 10.0, "0x1")).ok
    later = pd.Timestamp.now(tz="UTC").tz_localize(None) + pd.Timedelta(hours=tn.READMIT_WAIT_H + 1)
    ex.books = {"ETH": [[{"px": "10.199", "sz": "1000000", "n": 1}], [{"px": "10.201", "sz": "1000000", "n": 1}]]}
    assert v.readmit(later) == ["ETH"]
    ex.books = {}
    assert v.submit(Order("ETH", -1, 5.0, False, TN_MIDS["ETH"], "0x" + "3" * 32)).ok and ex.pos["ETH"] == -5.0    # opened, then the process died
    r = tn_run(tmp_path, ex, now=SAT + pd.Timedelta(hours=1))
    assert r["testnet"]["resettled"] == {"returned": ["ETH"], "kept": []} and not (v.state / tn.RETURNING).exists()
    assert not json.loads((v.state / "shadow" / "paper_venue.json").read_text())["qty"].get("ETH")       # not held twice


def test_a_limits_pass_adds_to_the_handoff_list_instead_of_replacing_it(tmp_path):
    """Review of lane A, 7e."""
    from tests.test_stack_exec import KEYS, MIDS, fake_info
    ex = FakeEx()
    state = tmp_path / "stack_c"
    (state / "testnet").mkdir(parents=True)
    hx._save(state / "testnet" / tn.HANDOFF, {"coins": ["ETH"], "split": ["SOL"]})

    def run_fn(**k):
        k["built"][0].__dict__["no_book_open"] = {"XRP"}
        return {"status": "watched"}
    tn.run_testnet("stack_c", {"state": state}, run_fn, limits_only=True, now=SAT, env=KEYS, post=fake_info(ex), exchange=ex,
                   mids_fn=lambda: MIDS, rates_fn=lambda: {})
    ho = json.loads((state / "testnet" / tn.HANDOFF).read_text())
    assert ho["coins"] == ["ETH", "XRP"] and ho["split"] == ["SOL"]


def test_a_readmitted_leg_the_account_opens_is_closed_on_paper_after_the_cycle(tmp_path, monkeypatch):
    monkeypatch.setitem(TN_MIDS, "ETH", 10.0)
    monkeypatch.setattr(s, "margin_modes", lambda *a, **k: {"BTC": {"mode": "cross", "lev": 40, "delisted": False},
                                                             "ETH": {"mode": "cross", "lev": 25, "delisted": False}})
    ex = FakeEx()
    ex.books = {"ETH": [[], []]}
    tn_run(tmp_path, ex)
    tn_run(tmp_path, ex, now=SAT + pd.Timedelta(hours=1))
    t = tmp_path / "stack_c" / "testnet"
    ex.books = {"ETH": [[{"px": "9.999", "sz": "1000000", "n": 1}], [{"px": "10.001", "sz": "1000000", "n": 1}]]}
    (t / tn.NO_BOOK).write_text(json.dumps({"ETH": SAT.isoformat()}))
    r = tn_run(tmp_path, ex, now=SAT + pd.Timedelta(hours=23))
    assert r["testnet"]["returned"] == ["ETH"] and ex.pos["ETH"] < 0
    assert not json.loads((t / "shadow" / "paper_venue.json").read_text())["qty"].get("ETH")


# ------------------------------------------------------------------------------------------------ 6, 7: the allocation and the carry throttle
def _rec(path: Path, days: pd.DatetimeIndex, net) -> None:
    pd.DataFrame({"net": net}, index=days).to_parquet(path)


def test_the_days_allocation_is_decided_again_from_yesterdays_when_a_record_scores_a_new_day(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)                                      # verdicts, overrides and the carry records: none, in this folder
    state = tmp_path / "dyn"
    state.mkdir()
    p = tmp_path / "bayes.parquet"
    days = pd.date_range("2026-11-01", "2026-11-16", freq="D")
    _rec(p, days, [0.001] * len(days))
    recs = {"bayes_band": p}
    a1 = dy.allocate(pd.Timestamp("2026-11-17 01:00"), state=state, records=recs)
    assert a1["sleeves"]["bayes_band"]["share"] == pytest.approx(0.12) and a1["inputs"]["bayes_band"] == "2026-11-16"
    assert dy.allocate(pd.Timestamp("2026-11-17 02:00"), state=state, records=recs)["ran"] == a1["ran"]     # nothing new: the same decision
    _rec(p, days.append(pd.DatetimeIndex(["2026-11-17"])), [0.001] * len(days) + [-0.15])     # the scorer adds a 15 % loss later that day
    a2 = dy.allocate(pd.Timestamp("2026-11-17 05:00"), state=state, records=recs)
    assert a2["day"] == "2026-11-17" and a2["inputs"]["bayes_band"] == "2026-11-17" and a2["prev"] == a1["prev"]
    assert a2["sleeves"]["bayes_band"]["share"] == 0.0 and a2["sleeves"]["bayes_band"]["why"].startswith("cut")
    for k, v in a2["sleeves"].items():                               # from yesterday's: one step at most, or the cut
        if k != "bayes_band":
            assert abs(v["share"] - a1["sleeves"][k]["share"]) <= dy.DAY_STEP * (v["start"] or dy.ADMIT_SHARE) + 1e-9
    a3 = dy.allocate(pd.Timestamp("2026-11-17 06:00"), state=state, records=recs)
    assert a3["ran"] == a2["ran"]


def test_the_throttle_reads_the_equity_now_against_the_peak(tmp_path):
    (tmp_path / "risk.json").write_text(json.dumps({"peak": 10_500.0, "day_start": 10_500.0}))
    (tmp_path / "journal.jsonl").write_text(json.dumps({"equity": 10_000.0}) + "\n")      # the last cycle, 20 hours ago
    assert dy.throttle(tmp_path, equity=10_500.0) == 1.0
    assert dy.throttle(tmp_path, equity=9_450.0) == pytest.approx(1 - 0.10 / 0.25)
    assert dy.throttle(tmp_path) == pytest.approx(1 - (1 - 10_000 / 10_500) / 0.25)        # without one, as before


def test_run_gives_the_carry_hook_this_passes_equity_and_book(tmp_path, monkeypatch):
    monkeypatch.setattr(dy, "allocate", lambda now=None, **k: {"carry": {"mult": 2.0}, "sleeves": {}})
    (tmp_path / "risk.json").write_text(json.dumps({"peak": 1e9, "day_start": 1e9}))
    seen = []

    def hook(now, state=tmp_path, equity=None, book=None):
        seen.append((equity, book))
        return dy.carry_scale(now, state=state, equity=equity, book=book)
    u = Setup(tmp_path)
    r, v = u.go(T0, carry_scale=hook)
    assert seen and seen[0][0] == pytest.approx(s.PAPER_EQUITY, rel=1e-6) and Path(seen[0][1]) == tmp_path
    assert s._carry_kw(lambda now: (1.0, ""), 1.0, tmp_path) == {}                       # the mainnet pilot's hook: called as before
    book = tmp_path / "book"
    book.mkdir()
    (book / "risk.json").write_text(json.dumps({"peak": 1e9, "day_start": 1e9}))
    assert dy.carry_scale(T0, state=book, equity=5e8, book=book)[0] == 0.0               # 50 % down against this book's own peak
    assert dy.carry_scale(T0, state=book, equity=5e8, book=book / "testnet")[0] == 2.0   # another book's equity is not used


# ------------------------------------------------------------------------------------------------ 8: FORCE and the glide wait for a pass that traded
def test_force_stays_when_the_pass_raises_before_any_order(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    force = tmp_path / "FORCE"
    force.write_text("x")

    class V:
        _held, shadow = {}, type("Sh", (), {"s": {"qty": {}}})()

        def readmit(self, now):
            return []
    monkeypatch.setattr(tn, "open_venue", lambda *a, **k: (V(), object()))

    def run_fn(**kw):
        raise ConnectionError("no mainnet mids")
    monkeypatch.setattr(s, "run", run_fn)
    with pytest.raises(ConnectionError):
        tn.one_pass({"APEX_STACK_TESTNET": "stack_combo", "HL_TESTNET_ADDRESS": "0xabc", "HL_TESTNET_KEY": "k"})
    assert force.exists()

    def reaches_orders(**kw):
        kw["built"][0].__class__.on_execute = tn.StackTestnetVenue.on_execute
        kw["built"][0].on_execute()
        raise RuntimeError("after the orders")
    monkeypatch.setattr(s, "run", reaches_orders)
    for n in range(1, tn.FORCE_TRIES + 1):                           # reached its orders, then raised: kept, a bounded number of times (lane G)
        with pytest.raises(RuntimeError):
            tn.one_pass({"APEX_STACK_TESTNET": "stack_combo", "HL_TESTNET_ADDRESS": "0xabc", "HL_TESTNET_KEY": "k"})
        assert force.exists() == (n < tn.FORCE_TRIES)


def test_the_cycle_tells_the_venue_only_when_a_full_cycle_reaches_its_orders(tmp_path):
    calls = []

    class Told(PaperVenue):
        def on_execute(self):
            calls.append(1)
    v = Told(tmp_path, lambda: {"HYPE": 50.0, "BTC": 100.0}, equity=10_000.0)
    t = {"as_of": "2026-11-07", "binance_sleeve_perps": {"BTC": 0.1}, "hype_sleeve": {"spot_HYPE": 0.0, "perp_HYPE": 0.0}}
    hx.cycle(v, hx.PaperSpot(tmp_path), t, tmp_path, T0, only_reduce=["BTC"])
    assert calls == []
    hx.cycle(v, hx.PaperSpot(tmp_path), t, tmp_path, T0 + pd.Timedelta(hours=1))
    assert calls == [1]


# ------------------------------------------------------------------------------------------------ 9, 11: the fast watch
def _tripped(tmp_path, pos, px):
    d = tmp_path / "stack_combo" / "testnet"
    d.mkdir(parents=True, exist_ok=True)
    (d / "last_run.json").write_text("{}")
    (d / "risk.json").write_text(json.dumps({"tripped": "drawdown 25.1%", "peak": 200_000, "day": "2026-11-18", "day_start": 200_000}))
    return lambda *a, **k: (150_000.0, dict(pos), dict(px), {}, fw._Spot(0.0, 0.0))


def test_a_tripped_book_holding_only_dust_does_not_refire_the_limit_pass(tmp_path, monkeypatch):
    fired = []
    kw = dict(testnet=True, env={}, act=lambda *a: fired.append(a) or {"status": "flattened"}, state=tmp_path / "stack_combo",
              rates_fn=lambda: {}, modes={})
    monkeypatch.setattr(fw, "mark_testnet", _tripped(tmp_path, {"SPX": 0.37}, {"SPX": 1.0}))
    for minute in (10, 15, 20):
        r = fw.check("stack_combo", pd.Timestamp(f"2026-11-18 12:{minute}"), {"HYPE": 30.0, "SPX": 1.0}, **kw)
        assert r["status"] == "flat" and not r.get("fired")
    assert fired == []
    monkeypatch.setattr(fw, "mark_testnet", _tripped(tmp_path, {"SPX": 0.37, "BTC": 0.5}, {"SPX": 1.0, "BTC": 100.0}))
    assert fw.check("stack_combo", pd.Timestamp("2026-11-18 12:25"), {"HYPE": 30.0, "SPX": 1.0, "BTC": 100.0}, **kw)["fired"]
    assert len(fired) == 1                                           # a real position left after the trip still fires it


def test_an_unreadable_unified_account_is_an_error_line_and_the_heartbeat_is_written(tmp_path, monkeypatch):
    monkeypatch.setattr(fw, "mark_testnet", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("unified account: spot dollars below the perp value")))
    d = tmp_path / "stack_combo" / "testnet"
    d.mkdir(parents=True)
    (d / "last_run.json").write_text("{}")
    r = fw.check("stack_combo", pd.Timestamp("2026-11-18 12:10"), {"HYPE": 30.0}, testnet=True, env={}, state=tmp_path / "stack_combo")
    assert r["status"] == "error" and "unified account" in r["reason"] and json.loads((d / fw.LAST).read_text())["status"] == "error"
    hb = tmp_path / "fast_watch.json"

    def no_mids():
        raise RuntimeError("unified account")
    (tmp_path / "stack").mkdir()
    monkeypatch.setattr(s, "STATE", tmp_path / "stack")
    (tmp_path / "stack" / "last_run.json").write_text("{}")
    beat = fw.run_pass(pd.Timestamp("2026-11-18 12:10"), env={}, runners=("stack",), mids_fn=no_mids, heartbeat=hb)
    assert beat["status"] == "error" and json.loads(hb.read_text())["status"] == "error"


def test_under_the_unified_account_the_builder_dex_value_is_not_added_to_the_spot_dollars():
    def post(url, json, timeout):
        t = json["type"]
        if t == "clearinghouseState":
            v = "300" if json.get("dex") == "xyz" else "800"         # margin posted from the one USDC balance
            return type("R", (), {"raise_for_status": lambda self: None, "json": lambda self: {"marginSummary": {"accountValue": v, "totalMarginUsed": "50"}}})()
        if t == "spotClearinghouseState":
            return type("R", (), {"raise_for_status": lambda self: None, "json": lambda self: {"balances": [{"coin": "USDC", "total": "1063"}]}})()
        raise AssertionError(t)
    main, _, _ = tn.account_value(post, "0xabc", "", tn.UNIFIED)
    xyz, used, _ = tn.account_value(post, "0xabc", "xyz", tn.UNIFIED)
    assert main == 1063.0 and xyz == 0.0 and used == 50.0
    assert tn.account_value(post, "0xabc", "xyz", "default")[0] == 300.0          # a standard account's own builder-dex balance


# ------------------------------------------------------------------------------------------------ 10: a reduction measured against what was sent
def test_a_reduce_only_order_with_nothing_left_or_rounded_down_is_not_a_part_fill():
    rec = {"orders": [{"coin": "SPX", "qty": 0.37, "reduce_only": True, "cloid": "0x1"},
                      {"coin": "BTC", "qty": 1.00049, "reduce_only": True, "cloid": "0x2"},
                      {"coin": "ETH", "qty": 2.0, "reduce_only": True, "cloid": "0x3"}],
           "fills": [{"ok": True, "filled_qty": 0.0}, {"ok": True, "filled_qty": 0.5}, {"ok": True, "filled_qty": 1.0}]}
    sent = {"0x1": 0.0, "0x2": 0.5, "0x3": 2.0}                      # nothing left on paper; rounded and capped at the 0.5 held; sent whole
    assert s.reduce_skips(rec, sent) == {"ETH"}                      # only the true part fill
    assert s.reduce_skips(rec) == {"SPX", "BTC", "ETH"}              # without the venue's sizes, as before


def test_the_testnet_venue_records_what_each_reduction_really_asked_of_its_book(tmp_path):
    ex = FakeEx()
    v, _ = tn_open(tmp_path, ex)
    v.listed.discard("ETH")
    v._m = None
    assert v.submit(Order("ETH", 1, 0.37, True, 10.0, "0x" + "1" * 32)).ok    # the shadow holds no ETH: nothing to take off
    assert v.sent_qty["0x" + "1" * 32] == 0.0
    ex.pos["BTC"] = 0.5
    v.real_account()
    assert v.submit(Order("BTC", -1, 0.6, True, TN_MIDS["BTC"], "0x" + "2" * 32)).ok
    assert v.sent_qty["0x" + "2" * 32] == pytest.approx(0.5)          # capped at the position the account held


# ------------------------------------------------------------------------------------------------ the review of lane A
@pytest.mark.parametrize("limits_only", [True, False])
def test_a_held_pass_still_makes_the_margin_cut(tmp_path, monkeypatch, limits_only):
    """Review of lane A, 2: a fault in the sleeves must not block the cut back under the margin cap (nor a HYPE resize)."""
    u = Setup(tmp_path)
    assert u.go(T0, extras=lambda now: ({"BTC": 0.1}, []))[0]["status"] == "traded"
    before = dict(u.qty())
    monkeypatch.setattr(s, "held_margin_use", lambda *a, **k: 0.99)
    monkeypatch.setattr(s, "margin_use", lambda t, m, **k: 0.99)
    r, _ = u.go(T0 + pd.Timedelta(hours=1), limits_only=limits_only, extras=_crash)
    after = u.qty()
    assert r["status"] == "error" and r["trigger"].startswith(s.MARGIN_PREFIX) and r["orders"]
    assert all(o["reduce_only"] for o in r["orders"])
    assert all(abs(after.get(c, 0.0)) <= abs(q) + 1e-9 for c, q in before.items()) and after != before


def test_a_resize_on_a_held_pass_may_bring_the_hedge_short_down():
    """Review of lane A, 2: the hedge coin moves in a reductions-only cycle only when it is listed."""
    import tempfile
    d = Path(tempfile.mkdtemp())
    v = PaperVenue(d, lambda: {"HYPE": 50.0}, equity=10_000.0)
    v.s["qty"]["HYPE"] = -60.0                                       # a $3,000 short against no spot
    t = {"as_of": "2026-11-07", "binance_sleeve_perps": {}, "hype_sleeve": {"spot_HYPE": 0.0, "perp_HYPE": 0.0}}
    hx.cycle(v, hx.PaperSpot(d), t, d, T0, only_reduce=[])
    assert v.s["qty"]["HYPE"] == -60.0
    hx.cycle(v, hx.PaperSpot(d), t, d, T0 + pd.Timedelta(hours=1), only_reduce=[hx.HEDGE_COIN])
    assert not v.s["qty"].get("HYPE")


def test_a_cut_made_earlier_today_stands_and_an_unreadable_record_is_not_a_new_day(tmp_path, monkeypatch):
    """Review of lane A, 3."""
    monkeypatch.chdir(tmp_path)
    state = tmp_path / "dyn"
    state.mkdir()
    p, q = tmp_path / "bayes.parquet", tmp_path / "trend.parquet"
    days = pd.date_range("2026-11-01", "2026-11-17", freq="D")
    _rec(p, days, [0.001] * (len(days) - 1) + [-0.15])                # cut this morning: 15 % down
    _rec(q, days[:-1], [0.001] * (len(days) - 1))
    recs = {"bayes_band": p, "trend": q}
    a1 = dy.allocate(pd.Timestamp("2026-11-17 01:00"), state=state, records=recs)
    assert a1["sleeves"]["bayes_band"]["share"] == 0.0 and a1["sleeves"]["bayes_band"]["cut_until"]
    _rec(p, days[:-1], [0.001] * (len(days) - 1))                     # the scorer rewrote the record without today's day
    p.write_bytes(b"")                                               # and the file reads empty this hour: no new day
    assert dy.allocate(pd.Timestamp("2026-11-17 02:00"), state=state, records=recs)["ran"] == a1["ran"]
    _rec(p, days[:-1], [0.001] * (len(days) - 1))
    _rec(q, days, [0.001] * len(days))                               # trend scores today: decided again from yesterday's
    a2 = dy.allocate(pd.Timestamp("2026-11-17 05:00"), state=state, records=recs)
    assert a2["ran"] != a1["ran"] and a2["inputs"]["trend"] == "2026-11-17" and a2["inputs"]["bayes_band"] == "2026-11-17"
    assert a2["sleeves"]["bayes_band"]["share"] == 0.0 and a2["sleeves"]["bayes_band"]["cut_until"] == a1["sleeves"]["bayes_band"]["cut_until"]


def test_the_glide_stamp_is_written_when_a_full_cycle_reaches_its_orders(tmp_path):
    """Review of lane A, 6: glide_wait reads GEAR_TRADED, written at on_execute even if an order then fails."""
    ex = FakeEx()
    v, _ = tn_open(tmp_path, ex)
    assert not (v.state / tn.GEAR_TRADED).exists()
    v.on_execute()
    g = json.loads((v.state / tn.GEAR_TRADED).read_text())
    assert g["gear"] == v.gear and pd.Timestamp(g["at"]) == SAT and tn.CYCLE["entered"]


def test_the_carry_hook_equity_is_read_only_for_its_own_book_and_a_failed_read_keeps_the_multiplier(tmp_path, monkeypatch):
    """Review of lane A, 7c."""
    calls = []

    def boom():
        calls.append(1)
        raise ConnectionError("account unreadable")
    own = lambda now, state=tmp_path, equity=None, book=None: (2.0, "")
    other = lambda now, state=tmp_path / "paper", equity=None, book=None: (2.0, "")
    assert s._carry_kw(own, boom, tmp_path) == {"equity": None, "book": tmp_path} and calls == [1]
    assert s._carry_kw(other, boom, tmp_path / "testnet") == {"equity": None, "book": tmp_path / "testnet"} and calls == [1]
    monkeypatch.setattr(dy, "allocate", lambda now=None, **k: {"carry": {"mult": 2.0}, "sleeves": {}})
    (tmp_path / "risk.json").write_text(json.dumps({"peak": 1e4, "day_start": 1e4}))
    assert dy.carry_scale(T0, state=tmp_path, **s._carry_kw(dy.carry_scale, boom, tmp_path))[0] == 2.0


def test_a_flatten_clears_the_exits_due_counts(tmp_path):
    """Review of lane A, 7d."""
    u = Setup(tmp_path)
    u.go(T0)
    last = json.loads((tmp_path / "last_run.json").read_text())
    hx._save(tmp_path / "last_run.json", {**last, "exits_due": {"BTC": 3}})
    (tmp_path / "FLATTEN").write_text("x")
    r, _ = u.go(T0 + pd.Timedelta(hours=1))
    assert r["status"] == "flattened" and json.loads((tmp_path / "last_run.json").read_text())["exits_due"] == {}

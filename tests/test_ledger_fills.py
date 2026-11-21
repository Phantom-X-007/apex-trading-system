"""Audit Y11 and Y10: the books that trade land in the forward ledger's own chain, and a head kept elsewhere exposes a ledger cut back or forked.

Y11: the ledger held two paper books only; the carry book's paper runner, the testnet account and the mainnet pilot had no tamper-evident record.
With <ledger>/fills.json (the switch), each hour's run appends, after its hour line and under the same lock, one "fills" line: each runner file's
new whole lines byte for byte, and each account's fills, funding and transfers as the venue lists them. Without the file nothing changes.
Y10: nothing outside the owner's control held the chain's head; ledger_verify --held checks any head someone kept against the chain.
"""
import json
import threading

import pandas as pd
import pytest

from apex.fund import ledger as L
from apex.fund import ledger_verify as lv
from tests.test_ledger import T0, world  # noqa: F401  (the fixture: a ledger folder, targets, the venue and the stamp services)

H = 3600_000
TESTNET, MAINNET = "0x" + "a" * 40, "0x" + "b" * 40


class Accounts:
    """Hyperliquid's account history reads, for a testnet and a mainnet account, oldest first from startTime, a page at a time as the venue does."""

    PAGE = {"userFillsByTime": 2000, "userFunding": 500, "userNonFundingLedgerUpdates": 500}

    def __init__(self):
        self.rows = {(v, k): [] for v in ("testnet", "mainnet") for k in self.PAGE}
        self.asked = []
        self.down = set()
        self.n = 0

    def fill(self, venue, t_ms, coin="BTC", px="100.0", sz="0.1"):
        self.n += 1
        self.rows[(venue, "userFillsByTime")].append({"time": t_ms, "coin": coin, "px": px, "sz": sz, "side": "B", "dir": "Open Long", "oid": self.n,
                                                       "tid": 10_000 + self.n, "fee": "0.0045", "closedPnl": "0.0", "hash": f"0x{self.n:064x}", "crossed": True})

    def funding(self, venue, t_ms, usdc="-0.01"):
        self.rows[(venue, "userFunding")].append({"time": t_ms, "hash": "0x" + "0" * 64, "delta": {"type": "funding", "coin": "BTC", "usdc": usdc, "szi": "0.1", "fundingRate": "0.0000125"}})

    def __call__(self, venue, body):
        self.asked.append((venue, body["type"]))
        if venue in self.down:
            raise OSError("the testnet does not answer")
        if body["user"] != {"testnet": TESTNET, "mainnet": MAINNET}[venue]:
            return {} if "Clearinghouse" in body["type"] or body["type"] == "clearinghouseState" else []     # an address with no history here
        if body["type"] == "clearinghouseState":
            return {"marginSummary": {"accountValue": "1000.0"}, "assetPositions": [{"position": {"coin": "BTC", "szi": "0.1"}}]}
        if body["type"] == "spotClearinghouseState":
            return {"balances": [{"coin": "USDC", "total": "1000.0"}]}
        rows = [r for r in self.rows[(venue, body["type"])] if body["startTime"] <= r["time"] <= body["endTime"]]
        return sorted(rows, key=lambda r: r["time"])[:self.PAGE[body["type"]]]


def journal_line(path, n, extra=""):
    with open(path, "ab") as f:
        f.write((json.dumps({"ran": f"2026-11-08T1{n % 10}:06:00", "fills": [{"coin": "BTC", "qty": 0.1 * n, "px": 100 + n}], "x": extra}) + "\n").encode())


@pytest.fixture
def desk(world, tmp_path, monkeypatch):  # noqa: F811
    """The ledger with fills switched on: the carry book's paper journal, the testnet journal and fills file, and both accounts."""
    folder = world[0]
    folder.mkdir(parents=True, exist_ok=True)
    files = {n: tmp_path / f"{n}.jsonl" for n in ("carry_paper", "testnet_journal", "testnet_fills", "mainnet_journal")}
    for n, p in files.items():
        journal_line(p, 1, n)
    cfg = {"sources": {**{n: {"file": str(p)} for n, p in files.items()},
                       "testnet_account": {"venue": "testnet", "address": TESTNET, "since_ms": int(T0.timestamp() * 1000)},
                       "mainnet_account": {"venue": "mainnet", "address": MAINNET, "since_ms": int(T0.timestamp() * 1000)}}}
    (folder / "fills.json").write_text(json.dumps(cfg), encoding="utf-8")
    acc = Accounts()
    monkeypatch.setattr(L, "account_post", acc, raising=False)     # the hourly tick's own call, L.run(), reads the accounts through here
    return world, files, acc


def tick(world, acc, at, lag_s=5.0):  # noqa: F811
    """One hourly run, called as the tick calls it (no account argument: desk puts the fake accounts behind L.account_post)."""
    folder, _, venue, outside = world
    outside.clock = at + pd.Timedelta(seconds=lag_s)
    return L.run(folder, now=at, fetch=venue, send=outside)


def ms(at):
    return int(at.timestamp() * 1000)


def trade_three_hours(desk):
    """Genesis, then three hours in which every book trades: new journal lines, testnet and mainnet fills and a funding payment."""
    world, files, acc = desk
    assert tick(world, acc, T0)["status"] == "registered"
    for h in (1, 2, 3):
        at = T0 + pd.Timedelta(hours=h)
        for p in files.values():
            journal_line(p, h + 1)
        acc.fill("testnet", ms(at) - 20 * 60_000)
        acc.fill("mainnet", ms(at) - 10 * 60_000, coin="ETH", px="50.0")
        acc.funding("testnet", ms(at) - 6 * 60_000)
        out = tick(world, acc, at)
        assert out["status"] == "written" and out.get("fills", {}).get("status") == "written", out
    return world[0]


def holds_all_but_newest(src, path):
    """The ledger holds the file: its first bytes by their pin, then every byte up to the newest line, which waits for the one after it."""
    raw = path.read_bytes()
    final = raw[:raw.rfind(b"\n", 0, len(raw) - 1) + 1]
    return lv.file_matches(src, raw) and src["to"] == len(final) and bytes(src["text"]) == final[src["pin_to"]:]


def fills_lines(folder):
    return [json.loads(x) for x in (folder / "ledger.jsonl").read_bytes().split(b"\n") if x and b'"kind":"fills"' in x]


def rechain(folder, edit):
    """Rewrites lines with edit(entries) and redoes every hash after it, so the chain itself is consistent again: only outside evidence can tell."""
    entries = [json.loads(x) for x in (folder / "ledger.jsonl").read_bytes().split(b"\n") if x]
    entries = edit(entries)
    prev, out = lv.FIRST_PREV, []
    for i, e in enumerate(entries):
        e["seq"], e["prev"] = i, prev
        line = lv.dumps(e)
        prev = lv.line_hash(line)
        out.append(line)
    (folder / "ledger.jsonl").write_bytes(b"\n".join(out) + b"\n")


# ------------------------------------------------------------------------------------------------ the replay: every book's fills in the chain
def test_every_book_that_trades_is_in_the_chain_and_verifies(desk):
    folder = trade_three_hours(desk)
    _, files, acc = desk
    r = lv.replay(folder)
    assert r["problems"] == []
    for name, p in files.items():                                  # each runner file: pinned at the switch, then byte for byte up to its newest line
        src = r["sources"][name]
        assert holds_all_but_newest(src, p) and src["pin_to"] == len(p.read_bytes().split(b"\n")[0]) + 1
        assert src["text"].count(b"\n") == 2                       # the lines of hours 1 and 2; hour 3's waits for hour 4
    for venue in ("testnet", "mainnet"):                           # each account: every fill the venue lists, once
        src = r["sources"][f"{venue}_account"]
        assert sorted(x["tid"] for x in src["rows"]["fills"].values()) == sorted(x["tid"] for x in acc.rows[(venue, "userFillsByTime")])
    assert len(r["sources"]["testnet_account"]["rows"]["funding"]) == 3
    assert [e["kind"] for e in r["entries"]] == ["genesis", "hour", "fills", "hour", "fills", "hour", "fills"]
    assert lv.check_accounts(r["sources"], acc) == [] and lv.check_files(r["sources"], folder.anchor) == []
    a = lv.anchors(folder, r["hashes"])
    assert a["problems"] == [] and all(c is not None for c in a["covered"])     # each fills line is stamped like any line
    assert lv.main([str(folder)]) == 0


def test_the_books_numbers_are_unchanged_by_the_fills_lines(desk, world):  # noqa: F811
    folder = trade_three_hours(desk)
    paths = lv.replay(folder)["paths"]
    assert [len(p) for p in paths.values()] == [4, 4]              # genesis and three hours: fills lines are no points of any book
    assert L.last_hour_t(folder) == (T0 + pd.Timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")     # and do not push the next hour back
    assert L.due(folder, T0 + pd.Timedelta(hours=3, minutes=31))


def test_switch_off_writes_todays_ledger_and_reads_no_account(world, monkeypatch):  # noqa: F811
    folder = world[0]
    acc = Accounts()
    monkeypatch.setattr(L, "account_post", acc, raising=False)
    for h in range(4):
        out = tick(world, acc, T0 + pd.Timedelta(hours=h))
        assert "fills" not in out
    r = lv.replay(folder)
    assert [e["kind"] for e in r["entries"]] == ["genesis", "hour", "hour", "hour"] and not r.get("sources")
    assert acc.asked == [] and lv.main([str(folder)]) == 0
    assert sorted({p.name.split(".")[0] for p in (folder / "anchors").iterdir()}) == [f"{i:06d}" for i in range(4)]


# ------------------------------------------------------------------------------------------------ tampering
def test_an_edited_fill_breaks_the_chain(desk):
    folder = trade_three_hours(desk)
    lines = (folder / "ledger.jsonl").read_bytes().split(b"\n")
    i = next(i for i, x in enumerate(lines) if b'"kind":"fills"' in x)
    e = json.loads(lines[i])
    e["sources"]["mainnet_account"]["fills"][0]["px"] = "49.0"    # a better price for the real account's fill
    lines[i] = lv.dumps(e)
    (folder / "ledger.jsonl").write_bytes(b"\n".join(lines))
    assert any(f"line {i + 1}: does not follow" in p for p in lv.replay(folder)["problems"])
    assert lv.main([str(folder)]) == 1


def test_an_edited_fill_fails_even_rechained(desk):
    folder = trade_three_hours(desk)

    def edit(entries):
        f = next(e for e in entries if e["kind"] == "fills")
        f["sources"]["mainnet_account"]["fills"][0]["px"] = "49.0"
        return entries
    rechain(folder, edit)
    r = lv.replay(folder)
    assert r["problems"] == []                                     # the chain is consistent again
    assert any("not a valid time-stamp" in p for p in lv.anchors(folder, r["hashes"])["problems"])     # but the stamps were of the old lines
    assert lv.main([str(folder)]) == 1


def test_a_dropped_fills_line_is_a_gap_even_rechained(desk):
    folder = trade_three_hours(desk)

    def edit(entries):
        drop = [e for e in entries if e["kind"] == "fills"][1]
        return [e for e in entries if e is not drop]
    rechain(folder, edit)
    probs = lv.replay(folder)["problems"]
    assert any("testnet_account: does not follow on" in p for p in probs) and any("carry_paper: does not follow on from byte" in p for p in probs)


def test_a_fill_left_out_of_the_record_is_found_online(desk):
    folder = trade_three_hours(desk)
    _, _, acc = desk

    def edit(entries):
        f = [e for e in entries if e["kind"] == "fills"][1]
        f["sources"]["testnet_account"]["fills"] = []             # a losing fill quietly left out, everything else consistent
        return entries
    rechain(folder, edit)
    r = lv.replay(folder)
    assert r["problems"] == []
    assert any("the venue lists a fills row" in p for p in lv.check_accounts(r["sources"], acc))


def test_a_fill_the_venue_never_had_is_found_online(desk):
    folder = trade_three_hours(desk)
    _, _, acc = desk
    acc.rows[("mainnet", "userFillsByTime")].pop()
    r = lv.replay(folder)
    assert any("in the ledger but not in the venue's history" in p for p in lv.check_accounts(r["sources"], acc))


def test_a_runner_file_edited_afterwards_is_found_and_recorded_again(desk):
    folder = trade_three_hours(desk)
    world, files, acc = desk
    p = files["mainnet_journal"]
    p.write_bytes(p.read_bytes().replace(b'"px": 102', b'"px": 101'))          # the runner's own record changed after it was recorded
    r = lv.replay(folder)
    assert any("mainnet_journal" in x for x in lv.check_files(r["sources"], folder.anchor))
    out = tick(world, acc, T0 + pd.Timedelta(hours=4))
    assert out["fills"]["status"] == "written"
    r = lv.replay(folder)
    src = r["sources"]["mainnet_journal"]
    assert r["problems"] == [] and src["changed"] and holds_all_but_newest(src, p)
    before = "".join(e["sources"].get("mainnet_journal", {}).get("text", "") for e in r["entries"] if e["kind"] == "fills")
    assert '"px": 102' in before                                   # what it said before is still in the chain
    assert lv.main([str(folder)]) == 0


# ------------------------------------------------------------------------------------------------ crashes and two writers
def test_a_fills_line_torn_by_a_crash_is_set_aside_and_its_window_taken_again(desk):
    folder = trade_three_hours(desk)
    world, files, acc = desk
    lines = (folder / "ledger.jsonl").read_bytes().split(b"\n")[:-1]
    last = lines[-1]
    assert b'"kind":"fills"' in last
    (folder / "ledger.jsonl").write_bytes(b"\n".join(lines[:-1]) + b"\n" + last[:len(last) // 2])     # power cut half way through the write
    for f in (folder / "anchors").glob(f"{len(lines) - 1:06d}.*"):
        f.unlink()                                                 # it never got its stamps
    out = tick(world, acc, T0 + pd.Timedelta(hours=4))
    assert out["status"] == "written" and out["fills"]["status"] == "written"
    r = lv.replay(folder)
    assert r["problems"] == [] and r["entries"][-2]["torn"] and list((folder / "torn").glob("*.bin"))
    for name, p in files.items():
        assert holds_all_but_newest(r["sources"][name], p)
    assert lv.check_accounts(r["sources"], acc) == [] and lv.main([str(folder)]) == 0


def test_an_account_that_does_not_answer_is_taken_next_hour_and_never_costs_the_hour_line(desk):
    world, files, acc = desk
    tick(world, acc, T0)
    acc.down.add("testnet")
    acc.fill("testnet", ms(T0) + 30 * 60_000)
    out = tick(world, acc, T0 + pd.Timedelta(hours=1))
    assert out["status"] == "written" and out["fills"]["sources"]["testnet_account"].startswith("failed")
    acc.down.clear()
    acc.fill("testnet", ms(T0) + 90 * 60_000)
    tick(world, acc, T0 + pd.Timedelta(hours=2))
    r = lv.replay(world[0])
    assert r["problems"] == [] and len(r["sources"]["testnet_account"]["rows"]["fills"]) == 2      # both hours, in one window, nothing lost
    assert lv.check_accounts(r["sources"], acc) == []


def test_a_fills_step_that_raises_leaves_the_hour_line_written(desk, monkeypatch):
    world, _, acc = desk
    tick(world, acc, T0)
    monkeypatch.setattr(L, "fills_line", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk full")))
    out = tick(world, acc, T0 + pd.Timedelta(hours=1))
    assert out["status"] == "written" and out["fills"]["status"].startswith("failed") and lv.replay(world[0])["problems"] == []


def test_two_writers_on_one_machine_write_one_hour_and_one_fills_line(desk):
    world, files, acc = desk
    tick(world, acc, T0)
    acc.fill("testnet", ms(T0) + 30 * 60_000)
    at = T0 + pd.Timedelta(hours=1)
    outs = []
    threads = [threading.Thread(target=lambda: outs.append(tick(world, acc, at))) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(o["status"] for o in outs) == ["not_due", "written"]
    r = lv.replay(world[0])
    assert r["problems"] == [] and [e["kind"] for e in r["entries"]] == ["genesis", "hour", "fills"]


def test_two_machines_fork_and_a_held_head_shows_it(desk, tmp_path):
    import shutil
    folder = trade_three_hours(desk)
    world, files, acc = desk
    held = tmp_path / "held.txt"
    other = tmp_path / "server_ledger"
    shutil.copytree(folder, other)
    at = T0 + pd.Timedelta(hours=4)
    acc.fill("mainnet", ms(at) - 5 * 60_000)
    tick(world, acc, at)                                           # the PC writes its next hour
    venue, outside = world[2], world[3]
    outside.clock = at + pd.Timedelta(seconds=40)
    L.run(other, now=at + pd.Timedelta(seconds=30), fetch=venue, send=outside)   # the server, on its own copy (what Y03 prevents)
    assert lv.main([str(folder)]) == 0 and lv.main([str(other)]) == 0             # each fork verifies on its own: the gap Y10 names
    r = lv.replay(folder)
    held.write_text(f"Newest line: {len(r['hashes']) - 1}, hash {r['hashes'][-1]}. Whoever judges the record keeps this\n", encoding="utf-8")
    assert lv.main([str(other), "--held", str(held)]) == 1                         # against the head someone kept, the other fork fails
    assert lv.main([str(folder), "--held", str(held)]) == 0


def test_a_ledger_cut_back_fails_against_a_held_copy(desk, tmp_path):
    folder = trade_three_hours(desk)
    old = tmp_path / "evidence_copy.jsonl"
    old.write_bytes((folder / "ledger.jsonl").read_bytes())       # e.g. yesterday's state/ledger/ledger.jsonl from the evidence branch
    lines = (folder / "ledger.jsonl").read_bytes().split(b"\n")
    (folder / "ledger.jsonl").write_bytes(b"\n".join(lines[:-3]) + b"\n")
    for f in (folder / "anchors").iterdir():
        if int(f.name.split(".")[0]) >= len(lines) - 3:
            f.unlink()                                             # the tail and its stamps removed together: the prefix verifies
    assert lv.main([str(folder)]) == 0
    assert lv.main([str(folder), "--held", str(old)]) == 1
    assert any("cut back" in p for p in lv.held_problems(lv.replay(folder)["hashes"], lv.held_heads(old)))


def test_fills_on_names_every_book_that_trades_and_no_address(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = L.fills_on(tmp_path / "ledger")["sources"]
    assert set(cfg) == {"carry_paper", "testnet_journal", "testnet_fills", "testnet_account", "mainnet_journal", "mainnet_account"}
    assert cfg["carry_paper"]["file"] == "state/hl_core_exec/stack_core/journal.jsonl"
    assert "address" not in json.dumps(cfg) and L.fills_config(tmp_path / "ledger") == cfg
    assert all(cfg[a]["since_ms"] > 0 for a in ("testnet_account", "mainnet_account"))     # an address set later still starts at the switch
    assert "{testnet_runner}" in cfg["testnet_journal"]["file"]
    cfg = L.fills_on(tmp_path / "ledger", testnet_address=TESTNET)["sources"]
    assert cfg["testnet_account"]["address"] == TESTNET              # the tick has no HL_TESTNET_ADDRESS: the public address is written in
    monkeypatch.setenv("HL_TESTNET_ADDRESS", TESTNET)
    assert L.address_of(cfg["testnet_account"]) == TESTNET and L.address_of(cfg["mainnet_account"]) == ""


def test_an_hour_line_is_never_written_at_or_before_the_newest_line(desk):
    world, _, acc = desk
    tick(world, acc, T0)
    out = tick(world, acc, T0 + pd.Timedelta(hours=1))
    t = pd.Timestamp(lv.replay(world[0])["entries"][-1]["t"])
    assert out["fills"]["status"] == "written"
    lines = (world[0] / "ledger.jsonl").read_bytes()
    with pytest.MonkeyPatch.context() as m:
        m.setattr(L, "due", lambda *a, **k: True)                  # even when the spacing check would let it through
        assert tick(world, acc, t)["status"] == "not_due"
    assert (world[0] / "ledger.jsonl").read_bytes() == lines


# ------------------------------------------------------------------------------------------------ review round 1
def test_a_line_the_runner_amends_in_place_is_not_a_change(desk):
    """stack_testnet.amend_journal adds "marks" to the line it just wrote, in place, while the ledger may be reading: the newest line waits."""
    from apex.live.stack_testnet import amend_journal
    world, files, acc = desk
    p = files["testnet_journal"]
    tick(world, acc, T0)
    journal_line(p, 2)
    tick(world, acc, T0 + pd.Timedelta(hours=1))                   # read between the runner's write and its amendment
    last = json.loads(p.read_bytes().splitlines()[-1])
    assert amend_journal(p, {"cycle": None, "ran": last["ran"]}, "marks", {}) is False     # (amend needs its own cycle id: give the line one)
    lines = p.read_bytes().splitlines(keepends=True)
    rec = {**json.loads(lines[-1]), "cycle": "c2"}
    p.write_bytes(b"".join(lines[:-1]) + (json.dumps(rec) + "\n").encode())
    tick(world, acc, T0 + pd.Timedelta(hours=1, minutes=40))       # another read, still before the amendment
    assert amend_journal(p, rec, "marks", {"BTC": 1.0}) is True
    journal_line(p, 3)
    tick(world, acc, T0 + pd.Timedelta(hours=3))
    r = lv.replay(world[0])
    src = r["sources"]["testnet_journal"]
    assert r["problems"] == [] and not src["changed"] and holds_all_but_newest(src, p) and b'"marks"' in bytes(src["text"])
    assert lv.check_files(r["sources"], world[0].anchor) == []


def test_a_source_switched_to_another_kind_is_refused_not_written(desk):
    """Pointing an account's name at a file (or the testnet's name at mainnet) must not append a line replay rejects: the ledger would stop."""
    folder = trade_three_hours(desk)
    world, files, acc = desk
    cfg = json.loads((folder / "fills.json").read_text())
    cfg["sources"]["testnet_account"] = {"file": str(files["carry_paper"])}
    cfg["sources"]["mainnet_account"] = {"venue": "testnet", "address": MAINNET}
    (folder / "fills.json").write_text(json.dumps(cfg))
    acc.rows[("testnet", "userFillsByTime")].clear()
    out = tick(world, acc, T0 + pd.Timedelta(hours=4))
    assert out["fills"]["sources"]["testnet_account"].startswith("refused") and out["fills"]["sources"]["mainnet_account"].startswith("refused")
    assert lv.replay(folder)["problems"] == []
    assert tick(world, acc, T0 + pd.Timedelta(hours=5))["status"] == "written"          # the hour lines go on


def test_the_testnet_runner_is_read_each_hour(desk, tmp_path, monkeypatch):
    world, files, acc = desk
    monkeypatch.setattr(L, "TESTNET_RUNNER", tmp_path / "state" / "testnet" / "runner.txt")
    for runner in ("stack_core", "stack_max"):
        d = tmp_path / "state" / "hl_core_exec" / runner / "testnet"
        d.mkdir(parents=True)
        journal_line(d / "journal.jsonl", 1, runner)
        journal_line(d / "journal.jsonl", 2, runner)
    (tmp_path / "state" / "testnet").mkdir(parents=True)
    (tmp_path / "state" / "testnet" / "runner.txt").write_text("stack_core")
    cfg = {"sources": {"testnet_journal": {"file": str(tmp_path / "state/hl_core_exec/{testnet_runner}/testnet/journal.jsonl")}}}
    (world[0] / "fills.json").write_text(json.dumps(cfg))
    tick(world, acc, T0)
    tick(world, acc, T0 + pd.Timedelta(hours=1))
    (tmp_path / "state" / "testnet" / "runner.txt").write_text("stack_max")
    tick(world, acc, T0 + pd.Timedelta(hours=2))
    r = lv.replay(world[0])
    assert r["problems"] == [] and r["sources"]["testnet_journal@stack_max"]["file"] == str(tmp_path / "state/hl_core_exec/stack_max/testnet/journal.jsonl")
    assert "testnet_journal@stack_core" in r["sources"] and not r["sources"]["testnet_journal@stack_max"]["changed"]   # each runner its own source
    (tmp_path / "state" / "testnet" / "runner.txt").write_text("../../etc")
    assert "failed" in tick(world, acc, T0 + pd.Timedelta(hours=3))["fills"]["sources"]["testnet_journal"]


def test_two_transfers_in_one_millisecond_with_different_deltas_are_both_kept(desk):
    world, files, acc = desk
    tick(world, acc, T0)
    t = ms(T0) + 20 * 60_000
    for kind in ("send", "spotTransfer"):
        acc.rows[("testnet", "userNonFundingLedgerUpdates")].append({"time": t, "hash": "0x" + "0" * 64, "delta": {"type": kind, "amount": "5", "token": "USDC"}})
    tick(world, acc, T0 + pd.Timedelta(hours=1))
    r = lv.replay(world[0])
    assert len(r["sources"]["testnet_account"]["rows"]["transfers"]) == 2 and lv.check_accounts(r["sources"], acc) == []


def test_a_held_copy_taken_mid_write_is_not_a_false_rewrite(desk, tmp_path):
    folder = trade_three_hours(desk)
    raw = (folder / "ledger.jsonl").read_bytes()
    held = tmp_path / "held.jsonl"
    held.write_bytes(raw + b'{"seq":7,"half')                        # copied while the next line was being written
    assert lv.held_problems(lv.replay(folder)["hashes"], lv.held_heads(held)) == []


def test_the_status_view_reports_an_account_the_ledger_stopped_recording(desk):
    world, files, acc = desk
    tick(world, acc, T0)
    tick(world, acc, T0 + pd.Timedelta(hours=1))
    assert not [x for x in L.health(world[0], T0 + pd.Timedelta(hours=1, minutes=5)) if "account" in x]
    acc.down.update({"testnet", "mainnet"})
    for h in (2, 3, 4, 5):
        tick(world, acc, T0 + pd.Timedelta(hours=h))
    assert any("testnet_account account" in x for x in L.health(world[0], T0 + pd.Timedelta(hours=5, minutes=5)))


def test_a_line_replay_would_refuse_is_never_written(desk, monkeypatch):
    """Whatever goes wrong in building it (here: no code hashes, as from a wrong working folder), the writer checks the whole line first."""
    world, _, acc = desk
    tick(world, acc, T0)
    monkeypatch.setattr(L, "code_hash", lambda root=None: {})
    out = tick(world, acc, T0 + pd.Timedelta(hours=1))
    assert out["status"] == "written" and out["fills"]["status"].startswith("refused") and lv.replay(world[0])["problems"] == []


# ------------------------------------------------------------------------------------------------ review round 2
def test_a_venue_that_does_not_answer_online_is_unchecked_not_a_failure(desk):
    folder = trade_three_hours(desk)
    _, _, acc = desk
    acc.down.add("testnet")
    unchecked = []
    assert lv.check_accounts(lv.replay(folder)["sources"], acc, unchecked) == [] and len(unchecked) == 3


def test_the_status_view_survives_a_name_moved_from_a_file_to_an_account(desk):
    folder = trade_three_hours(desk)
    world, files, acc = desk
    cfg = json.loads((folder / "fills.json").read_text())
    cfg["sources"]["carry_paper"] = {"venue": "testnet", "address": TESTNET}
    (folder / "fills.json").write_text(json.dumps(cfg))
    tick(world, acc, T0 + pd.Timedelta(hours=4))
    assert isinstance(L.health(folder, T0 + pd.Timedelta(hours=9)), list)


def test_no_alarm_for_an_account_with_no_address_yet(desk):
    world, _, acc = desk
    cfg = json.loads((world[0] / "fills.json").read_text())
    cfg["sources"]["mainnet_account"].pop("address")              # mainnet not set up: state/mainnet/config.json has no address
    (world[0] / "fills.json").write_text(json.dumps(cfg))
    for h in range(4):
        tick(world, acc, T0 + pd.Timedelta(hours=h))
    assert not [x for x in L.health(world[0], T0 + pd.Timedelta(hours=3, minutes=5)) if "mainnet_account" in x]


def test_a_slow_venue_costs_only_the_sources_left_when_the_budget_runs_out(desk, monkeypatch):
    world, _, acc = desk
    tick(world, acc, T0)
    monkeypatch.setattr(L, "FILLS_BUDGET_S", -1)
    out = tick(world, acc, T0 + pd.Timedelta(hours=1))
    assert out["status"] == "written" and all(v.startswith("not read") for v in out["fills"]["sources"].values())


def test_an_empty_ledger_prints_fail_instead_of_raising(tmp_path):
    (tmp_path / "ledger.jsonl").write_bytes(b"")
    assert lv.main([str(tmp_path)]) == 1


def test_a_forged_text_the_writer_could_not_have_read_is_a_problem_not_a_crash():
    e = {"seq": 3, "t": "2026-11-08T12:00:00Z", "code": {"x": "y"}, "sources": {"j": {"file": "f", "from": 0, "to": 0, "text": "\ud800", "pin": "0" * 64}}}
    assert any("not bytes" in x for x in lv.fills_problems(e, {}))


# ------------------------------------------------------------------------------------------------ review round 3
def test_an_account_the_venue_cannot_know_is_refused_and_a_4xx_is_a_problem(desk):
    import urllib.error
    folder = trade_three_hours(desk)
    _, _, acc = desk
    e = {"seq": 9, "t": "2026-11-08T20:00:00Z", "code": {"x": "y"},
         "sources": {"a": {"venue": "testnet", "address": "not-an-address", "from_ms": 1, "to_ms": 2, "fills": [], "funding": [], "transfers": []}}}
    assert any("an account record needs" in x for x in lv.fills_problems(e, {}))

    def refuses(venue, body):
        raise urllib.error.HTTPError("u", 422, "bad user", None, None)
    unchecked = []
    assert lv.check_accounts(lv.replay(folder)["sources"], refuses, unchecked) and unchecked == []


def test_a_configured_name_with_the_runner_suffix_is_ignored(desk):
    world, _, _ = desk
    cfg = json.loads((world[0] / "fills.json").read_text())
    cfg["sources"]["testnet_journal@stack_core"] = {"file": "x"}
    (world[0] / "fills.json").write_text(json.dumps(cfg))
    assert "testnet_journal@stack_core" not in L.fills_config(world[0])

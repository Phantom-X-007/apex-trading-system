"""In-flight order records (apex/live/inflight.py): written before the send, closed on an established outcome, left open on anything
else, never a reason to send again; and the mainnet record that is the same line as the fsync'd id it always wrote."""
import json
import os
import types

import pytest

from apex.live import inflight as I

T = 1_800_000_000_000


def test_an_open_record_is_on_disk_before_the_send_and_closed_after_it(tmp_path, monkeypatch):
    p = tmp_path / I.INFLIGHT
    synced = []
    real = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: synced.append(fd) or real(fd))
    I.record_open(p, [{"cloid": "0xAA", "coin": "BTC", "side": 1, "qty": 0.5}], pass_id="2026-11-20T10:20:00", now_ms=T)
    assert len(synced) == 1                                            # the open record is fsync'd
    assert I.pending(p) == [{"c": "0xaa", "t": T, "coin": "BTC", "side": 1, "qty": 0.5, "pass": "2026-11-20T10:20:00"}]
    assert I.record_close(p, "0xaa", I.FILL, now_ms=T + 50) is True
    assert len(synced) == 1                                            # a close is flushed, not fsync'd: lost, the next start asks the venue
    assert I.pending(p) == [] and I.read(p)["0xaa"]["outcome"] == "fill" and I.read(p)["0xaa"]["closed_t"] == T + 50


def test_a_batch_is_one_write_and_each_leg_closes_on_its_own(tmp_path):
    p = tmp_path / I.INFLIGHT
    I.record_open(p, [{"cloid": f"0x{i}", "coin": c, "side": -1, "qty": 1} for i, c in enumerate(("BTC", "ETH", "SOL"))], "p", T)
    I.record_close(p, "0x0", I.FILL)
    I.record_close(p, "0x1", I.REJECT, detail="Insufficient margin")
    I.record_close(p, "0x2", None)                                     # unconfirmed: nothing written
    assert [r["c"] for r in I.pending(p)] == ["0x2"]
    assert I.read(p)["0x1"] == {**I.read(p)["0x1"], "outcome": "reject"}


def test_an_unsent_leg_sent_again_alone_is_open_again_under_the_same_id(tmp_path):
    p = tmp_path / I.INFLIGHT
    I.record_open(p, [{"cloid": "0xab", "coin": "BTC", "side": 1, "qty": 1}], "p", T)
    I.record_close(p, "0xab", I.UNSENT)
    assert I.pending(p) == []
    I.record_open(p, [{"cloid": "0xab", "coin": "BTC", "side": 1, "qty": 1}], "p", T + 10)
    assert [r["t"] for r in I.pending(p)] == [T + 10]


def test_outcomes_are_only_what_an_answer_establishes():
    assert I.outcome_of({"filled": 0.5, "average": 100.0, "status": "closed"}) == I.FILL
    assert I.outcome_of({"filled": 0.0, "average": None, "status": "open"}) == I.REST
    assert I.outcome_of({"filled": 0, "status": "canceled"}) == I.CANCEL
    assert I.outcome_of({"filled": 0, "status": "rejected"}) == I.REJECT
    assert I.outcome_of({"filled": None, "average": None}) is None     # accepted, nothing established: stays open
    assert I.outcome_of({"filled": 0.5, "average": None}) is None      # a size with no price
    assert I.outcome_of(None) is None and I.outcome_of("ok") is None


def test_only_the_exchange_saying_no_closes_a_record_after_an_error():
    ccxt = pytest.importorskip("ccxt")
    assert I.refused(ccxt.InvalidOrder("could not immediately match against any resting orders"))
    assert I.refused(ccxt.InsufficientFunds("Insufficient margin"))
    assert not I.refused(ccxt.RequestTimeout("timed out"))             # may have reached the book
    assert not I.refused(ccxt.NetworkError("connection reset"))
    assert not I.refused(ccxt.ExchangeError("503 temporarily unavailable"))
    assert not I.refused(ConnectionError("reset"))


def test_a_close_that_cannot_be_written_never_raises(tmp_path):
    d = tmp_path / "a_dir"
    d.mkdir()
    assert I.record_close(d, "0xaa", I.FILL) is False                  # a directory is not a file: the record would stay open
    assert I.record_close(tmp_path / "x", "0xaa", "maybe") is False


def test_a_torn_last_line_is_not_joined_and_bad_lines_are_skipped(tmp_path):
    p = tmp_path / I.INFLIGHT
    I.record_open(p, [{"cloid": "0x1", "coin": "BTC", "side": 1, "qty": 1}], "p", T)
    with open(p, "ab") as f:
        f.write(b'{"c": "0x2", "t": 1, "ev": "op')                      # a power cut mid-append
    I.record_open(p, [{"cloid": "0x3", "coin": "ETH", "side": -1, "qty": 2}], "p", T + 1)
    assert [r["c"] for r in I.pending(p)] == ["0x1", "0x3"]
    assert I.read(tmp_path / "missing.jsonl") == {}


def test_compaction_drops_old_closed_records_and_keeps_every_open_one(tmp_path):
    p = tmp_path / I.INFLIGHT
    day = 86_400_000
    I.record_open(p, [{"cloid": "0xold", "coin": "BTC", "side": 1, "qty": 1}], "p", T - 30 * day)          # never answered: kept for ever
    for i in range(6):
        I.record_open(p, [{"cloid": f"0x{i}", "coin": "BTC", "side": 1, "qty": 1}], "p", T - 20 * day)
        I.record_close(p, f"0x{i}", I.FILL, now_ms=T - 20 * day)
    I.record_open(p, [{"cloid": "0xnew", "coin": "BTC", "side": 1, "qty": 1}], "p", T)
    I.record_close(p, "0xnew", I.FILL, now_ms=T)
    assert I.compact(p, T, over=100) == 0                              # not yet worth a rewrite
    assert I.compact(p, T, over=5) == 12
    assert set(I.read(p)) == {"0xold", "0xnew"} and [r["c"] for r in I.pending(p)] == ["0xold"]


# ---------------------------------------------------------------- mainnet: the fsync'd id line is the record

def test_mainnet_sent_line_is_the_open_record_and_the_foreign_check_still_reads_it(tmp_path, monkeypatch):
    from apex.live import mainnet as M
    monkeypatch.chdir(tmp_path)
    M.sent_record(T)
    M.record_sent("0xAB", T + 1)                                       # the old form: an id and a time
    M.record_sent("0xCD", T + 2, order={"coin": "BTC", "side": -1, "qty": 0.01, "pass": "2026-11-20T10:25:00"})
    I.record_close(M.SENT, "0xcd", I.FILL)
    ids, since = M.sent_record(T + 3)
    assert ids == {"0xab", "0xcd"} and since == T                      # what _foreign_fills reads is unchanged
    lines = [json.loads(x) for x in M.SENT.read_text(encoding="utf-8").splitlines()]
    assert lines[0] == {"since": T} and lines[1] == {"c": "0xab", "t": T + 1}
    assert lines[2] == {"c": "0xcd", "t": T + 2, "ev": "open", "coin": "BTC", "side": -1, "qty": 0.01, "pass": "2026-11-20T10:25:00"}
    assert I.read(M.SENT)["0xcd"]["outcome"] == "fill" and "0xab" not in I.read(M.SENT)       # an old line is no in-flight record
    assert M.refused_by_exchange is not None and M.TRANSIENT_WORDS == I.TRANSIENT_WORDS


class _Ex:
    """A stand-in for the guarded ccxt object MainnetVenue sends through."""
    urls = {"api": {"public": "https://api.hyperliquid.xyz", "private": "https://api.hyperliquid.xyz"}}

    def __init__(self, answer=None, error=None):
        self.answer, self.error, self.sent = answer, error, []
        self.markets = {"BTC/USDC:USDC": {"swap": True, "quote": "USDC", "active": True, "info": {"name": "BTC"}, "base": "BTC"}}

    def load_markets(self):
        return self.markets

    def amount_to_precision(self, sym, q):
        return f"{abs(float(q)):.5f}"

    def price_to_precision(self, sym, p):
        return f"{float(p):.1f}"

    def create_order(self, sym, kind, side, amount, price, params):
        self.sent.append(params["clientOrderId"])
        if self.error is not None:
            raise self.error
        return self.answer


@pytest.mark.parametrize("answer,error,outcome", [
    ({"filled": 0.01, "average": 100000.0}, None, "fill"),
    ({"filled": None, "average": None, "status": "open"}, None, "rest"),
    ({"filled": None, "average": None}, None, None),                   # accepted, nothing established: open for reconcile
    (None, "InvalidOrder", "reject"),
    (None, "RequestTimeout", None),                                    # may have reached the book: open, never re-sent
])
def test_mainnet_submit_opens_a_record_before_the_send_and_closes_it_only_on_an_outcome(tmp_path, monkeypatch, answer, error, outcome):
    ccxt = pytest.importorskip("ccxt")
    from apex.desk.execution import Order
    from apex.live import mainnet as M
    monkeypatch.chdir(tmp_path)
    M.STATE.mkdir(parents=True)
    M.ARMED.write_text(json.dumps({"at": "2026-11-20T00:00:00"}), encoding="utf-8")
    monkeypatch.setattr(M, "require_mainnet", lambda ex: None)
    ex = _Ex(answer, getattr(ccxt, error)("no") if error else None)
    v = M.MainnetVenue(ex, "0x" + "a" * 40, 5000.0, post=lambda *a, **k: pytest.fail("no read is needed for a close"))
    v.pass_id = "2026-11-20T10:25:00"
    seen = []
    real = M.inflight.append_lines

    def spy(path, recs, header=None, sync=True):
        seen.append(("open" if sync else "close", list(ex.sent)))
        return real(path, recs, header, sync)
    monkeypatch.setattr(M.inflight, "append_lines", spy)
    v.submit(Order("BTC", -1, 0.01, True, 100000.0, "plan-1"))
    assert seen[0] == ("open", [])                                     # written before anything was sent
    cid = M.order_cloid("plan-1").lower()
    rec = I.read(M.SENT)[cid]
    assert (rec["coin"], rec["side"], rec["qty"], rec["pass"]) == ("BTC", -1, 0.01, "2026-11-20T10:25:00")
    assert rec.get("outcome") == outcome and ex.sent == [M.order_cloid("plan-1")]       # sent once, whatever came back


# ---------------------------------------------------------------- testnet: the venue's helpers

def test_testnet_intent_failure_is_noted_and_never_stops_the_order(tmp_path):
    from apex.live import stack_testnet as tn
    v = types.SimpleNamespace(state=tmp_path / "missing_dir_file")
    v.state.write_text("a file where the folder should be")           # nothing can be written under it
    tn.StackTestnetVenue.intent(v, [("0xaa", "BTC", 1, 0.1)])
    assert "inflight_error" in v.__dict__
    ok = types.SimpleNamespace(state=tmp_path, pass_now=None)
    tn.StackTestnetVenue.intent(ok, [("0xbb", "BTC", 1, 0.1)])
    tn.StackTestnetVenue.settle(ok, "0xbb", I.REST)
    assert I.read(tmp_path / I.INFLIGHT)["0xbb"]["outcome"] == "rest"

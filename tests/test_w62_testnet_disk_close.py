"""W62 H-6 (Lane B): on a full disk the testnet copy's reduce-only closes still go (journal-less, as mainnet's record_sent), and its
openings are refused. Stand-in exchange and info endpoint only (test_stack_exec's): nothing here reaches a network."""
import errno

import pytest

from apex.desk import execution as E
from apex.live import stack_testnet as tn
from tests import test_stack_exec as X
from tests.test_stack_exec import _no_venue_meta  # noqa: F401
from tests.test_testnet_handoff import go
from tests.test_testnet_order_path import BatchEx
from tests.test_testnet_resting import RestEx


def _full(*a, **k):
    raise OSError(errno.ENOSPC, "No space left on device")


@pytest.fixture
def venue(tmp_path, monkeypatch):
    monkeypatch.setattr(E, "BATCH_FILE", tmp_path / "BATCH")
    monkeypatch.setattr(tn, "PAPER_ON_TESTNET", frozenset())
    tn.drop_exchange()

    def make(ex):
        go(tmp_path, ex, X.SAT)
        v, spot = tn.open_venue("stack_c", tmp_path / "stack_c" / "testnet", X.SAT, X.KEYS, X.fake_info(ex), ex, lambda: X.MIDS, lambda: {})
        v.real_account()
        return v, spot
    yield make
    tn.drop_exchange()


def _disk_full(monkeypatch, fills_too: bool = True):
    monkeypatch.setattr(tn.StackTestnetVenue, "own", _full)
    monkeypatch.setattr(tn.StackTestnetVenue, "own_many", _full)
    if fills_too:                                                         # False: only owned.json fails (a file held open on Windows)
        monkeypatch.setattr(tn, "_append", _full)


def _held(ex):
    c = next(k for k, q in ex.pos.items() if q and k != "HYPE")
    return c, ex.pos[c]


def _close(ex, c, q):
    return tn.Order(c, -1 if q > 0 else 1, abs(q), True, X.TN_MIDS[c], "0x" + "c" * 32)


def _opening(ex, c, q):
    return tn.Order(c, 1 if q > 0 else -1, abs(q), False, X.TN_MIDS[c], "0x" + "d" * 32)


@pytest.mark.parametrize("fills_too", [True, False])
def test_a_close_goes_and_an_opening_is_refused_on_a_full_disk(venue, monkeypatch, fills_too):
    ex = X.FakeEx()
    v, _ = venue(ex)
    c, q = _held(ex)
    _disk_full(monkeypatch, fills_too)
    n = len(ex.sent)
    f = v._submit(_opening(ex, c, q))
    assert not f.ok and len(ex.sent) == n                                 # an opening order never goes without its owned record
    f = v._submit(_close(ex, c, q))
    assert f.ok and len(ex.sent) == n + 1 and ex.pos[c] == pytest.approx(0.0, abs=1e-9)
    assert v.__dict__["journal_error"].startswith("fills" if fills_too else "owned.json")


def test_resting_closes_rest_on_a_full_disk(tmp_path, venue, monkeypatch):
    sw = tmp_path / "RESTING_CLOSES"
    sw.write_text("owner go", encoding="utf-8")
    monkeypatch.setattr(tn, "RESTING_SWITCH", sw)
    ex = RestEx()
    v, _ = venue(ex)
    c, _q = _held(ex)
    v.__dict__["stuck_now"] = {c: 5000.0}
    ex.books = {c: [[{"px": str(X.TN_MIDS[c] * 0.93), "sz": "1", "n": 1}], [{"px": str(X.TN_MIDS[c] * 1.07), "sz": "1", "n": 1}]]}
    _disk_full(monkeypatch)
    real_save = tn.hx._save
    monkeypatch.setattr(tn.hx, "_save", lambda p, d: _full() if p.name == tn.RESTING else real_save(p, d))
    r = v.rest_closes()
    assert r[c]["ok"] and len(ex.open) == 1 and v.__dict__["journal_error"]


def test_a_spot_sale_goes_and_a_spot_buy_is_refused_on_a_full_disk(venue, monkeypatch):
    ex = X.FakeEx()
    v, spot = venue(ex)
    assert isinstance(spot, tn.RecordedSpot)
    _disk_full(monkeypatch)
    n = len(ex.sent)
    ok, err = spot.trade(1, 1.0, X.TN_MIDS["HYPE"], "0x" + "e" * 32)
    assert not ok and len(ex.sent) == n
    ok, err = spot.trade(-1, 1.0, X.TN_MIDS["HYPE"], "0x" + "f" * 32)
    assert ok and len(ex.sent) == n + 1, err


def test_a_batch_on_a_full_disk_sends_its_closes_and_refuses_its_openings(venue, monkeypatch):
    ex = BatchEx()
    v, _ = venue(ex)
    held = [(k, q) for k, q in ex.pos.items() if q and k != "HYPE"]
    assert len(held) >= 2
    (c1, q1), (c2, q2) = held[:2]
    orders = [_close(ex, c1, q1), _opening(ex, c2, q2)]
    legs = []
    for i, o in enumerate(orders):
        f, leg = v._prepare(o)
        assert f is None, f
        legs.append((i, leg))
    _disk_full(monkeypatch)
    out = [None, None]
    v._send_legs(orders, legs, out)
    assert out[0].ok and ex.pos[c1] == pytest.approx(0.0, abs=1e-9)
    assert not out[1].ok and "opening refused" in out[1].error and ex.pos[c2] == pytest.approx(q2)
    wire = [w["c"] for a in ex.actions for w in a["action"]["orders"]]
    assert wire == [orders[0].cloid]

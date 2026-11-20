"""The second review of f896566 (lane B's mainnet fixes), fixed on lane E1: the sent-id record after a power cut, closes that go when the
record cannot be written, a check that cannot run is said, legacy stop fills, the open-orders line, and the owner's wording.
Built on the end-to-end world of tests/test_mainnet_e2e.py: nothing reaches the network."""
from __future__ import annotations

import pandas as pd

from apex.desk.execution import Order
from tests.test_mainnet_e2e import ADDR, HOST, M, ready, world, xs  # noqa: F401  (world is the fixture)


class V:
    def __init__(self, fills):
        self.fills = fills

    def recent_fills(self, since):
        return list(self.fills)


def now_ms():
    return int(pd.Timestamp.now(tz="UTC").timestamp() * 1000)


def _now():
    return pd.Timestamp.now(tz="UTC").tz_localize(None)


def _armed_long_ago():
    M._save(M.ARMED, {"at": "2020-01-01T00:00:00+00:00", "host": HOST})


def test_1_a_torn_last_line_does_not_swallow_the_next_own_id(world):
    _armed_long_ago()
    t0 = now_ms() - 3600_000
    M.sent_record(t0)
    M.record_sent("0x" + "a" * 32, t0 + 1)
    with open(M.SENT, "a", encoding="utf-8") as f:                   # a power cut mid-append: no newline at the end
        f.write('{"c": "0xbbbb')
    own = M.order_cloid("0xafter")
    M.record_sent(own, t0 + 10)
    assert own.lower() in M.sent_record()[0]
    assert M._foreign_fills(V([{"cloid": own, "time": t0 + 20, "coin": "BTC"}]), _now()) == [] and not M.HALT.exists()


def test_1b_record_sent_fsyncs_before_the_order_goes(world, monkeypatch):
    import os
    synced = []
    real = os.fsync
    monkeypatch.setattr(M.os, "fsync", lambda fd: synced.append(fd) or real(fd))
    M.record_sent("0x" + "c" * 32)
    assert synced


def test_4_a_record_with_no_start_line_starts_now_and_is_rewritten(world):
    _armed_long_ago()
    t0 = now_ms() - 3600_000
    own = M.order_cloid("0xown")
    M.sent_record(t0)
    M.record_sent(own, t0 + 1)
    M.SENT.write_text("")                                            # came back empty after a power cut
    assert M._foreign_fills(V([{"cloid": own, "time": t0 + 20, "coin": "BTC"}]), _now()) == [] and not M.HALT.exists()
    first = M.SENT.read_text(encoding="utf-8").splitlines()[0]
    assert '"since"' in first and not list(M.STATE.glob("sent_cloids.jsonl.*.tmp"))
    M.record_sent(own, now_ms())                                     # an empty file gets its start line before the first id
    M.SENT.write_text("")
    M.record_sent(own, now_ms())
    assert '"since"' in M.SENT.read_text(encoding="utf-8").splitlines()[0]


def test_3_bad_bytes_and_non_object_lines_do_not_turn_detection_off(world):
    _armed_long_ago()
    t0 = now_ms() - 3600_000
    M.sent_record(t0)
    with open(M.SENT, "ab") as f:
        f.write(b"123\n\xff\xfe\x00garbage\n[1, 2]\n")
    other = M.order_cloid("0xother", host="OTHER-PC")
    new = M._foreign_fills(V([{"cloid": other, "time": now_ms(), "coin": "BTC"}]), _now())
    assert new == [other.lower()] and M.HALT.exists() and len(world.said) == 1


def test_3b_a_foreign_fill_check_failing_two_passes_in_a_row_is_said_once(world):
    class Broken:
        def recent_fills(self, since):
            raise ConnectionError("no answer")
    M._foreign_fills(Broken(), _now())
    assert world.said == []                                          # one pass: a passing fault
    M._foreign_fills(Broken(), _now())
    M._foreign_fills(Broken(), _now())
    assert len(world.said) == 1 and "could not run" in world.said[0]
    M._foreign_fills(V([]), _now())                                  # it runs again: cleared, and said again if it fails again
    M._foreign_fills(Broken(), _now())
    M._foreign_fills(Broken(), _now())
    assert len(world.said) == 2


def test_5_a_legacy_stop_fill_after_the_sync_forgot_it_does_not_halt(world):
    _armed_long_ago()
    t0 = now_ms() - 3600_000
    M.sent_record(t0)
    leg = xs.LEGACY_PREFIX + "1" * 16
    xs.remember(M.STATE, resting={"BTC": {"cloid": leg}})
    f = [{"cloid": leg, "time": t0 + 20, "coin": "BTC"}]
    assert M._foreign_fills(V(f), _now()) == []
    xs.remember(M.STATE, resting={})                                 # the sync after the stop filled drops it from the record
    assert M._foreign_fills(V(f), _now()) == [] and not M.HALT.exists()
    stranger = xs.LEGACY_PREFIX + "2" * 16                           # a legacy stop this machine never held: an older loop's
    assert M._foreign_fills(V([{"cloid": stranger, "time": now_ms(), "coin": "ETH"}]), _now()) == [stranger] and M.HALT.exists()


def test_2_an_unrecordable_close_still_goes_but_an_opening_order_does_not(world, monkeypatch):
    v = M.MainnetVenue(world, ADDR, 5000.0, world.post)
    world.pos = {"BTC": 0.01}
    monkeypatch.setattr(M, "record_sent", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    f = v.submit(Order("BTC", -1, 0.01, True, 100000.0, "0xclose"))
    assert f.ok and len(world.sent) == 1                             # a trip's or a FLATTEN's close is not held back by a full disk
    f = v.submit(Order("ETH", 1, 0.1, False, 3000.0, "0xopen"))
    assert not f.ok and "OSError" in f.error and len(world.sent) == 1


def test_7_an_unread_open_orders_list_has_its_own_line_and_does_not_hold_the_loop(world, monkeypatch):
    import inspect
    ready(world, monkeypatch)
    rows = {i["key"]: i for i in M.readiness(post=lambda url, json=None, timeout=None: (_ for _ in ()).throw(OSError("x"))
                                                    if json["type"] == "frontendOpenOrders" else world.post(url, json, timeout), save=False)["items"]}
    it = rows.get("open_orders")
    assert it and not it["ok"] and it["soft"] and it["label"] == "Open orders could not be read: check again" and "foreign_stops" not in rows
    assert "check again" in M.ready_who("open_orders")["todo"].lower()
    assert '"foreign_stops", "open_orders", "clock")]' in inspect.getsource(M.one_pass)        # blocks arming, never the armed loop


def test_6_8_9_the_owners_wording():
    import inspect
    from pathlib import Path
    assert "Flatten on that machine, or cancel them on app.hyperliquid.xyz" in M.READY_WHO["foreign_stops"]["todo"]
    readme = Path(__file__).resolve().parents[1].joinpath("deploy", "README.md").read_text(encoding="utf-8")
    assert "Flatten on that machine, or cancel them on app.hyperliquid.xyz" in readme and "step 3's disarm cancels them" not in readme
    assert "take_over_lock" in inspect.getdoc(M._release_on_signal)
    src = inspect.getsource(M._tell_owner)
    assert "it may have stopped after some orders went: check the account" in src and "Nothing new was opened" not in src

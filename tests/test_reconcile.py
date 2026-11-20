"""Reconciliation (apex/live/reconcile.py): every finding type on synthetic inputs, the expected-position rules, the readers on a fake
info endpoint, the testnet and mainnet entry points writing reconcile.json, and the hl_status lines. Nothing here reaches a network."""
import json
from pathlib import Path

import pandas as pd
import pytest

from apex.live import inflight
from apex.live import reconcile as rc

NOW = 1_800_000_000_000
OLD = NOW - 600_000                                   # ten minutes ago: past the grace
OURS = ("0xaa", "0xbb")


def ours(c):
    return c.startswith(OURS)


def kinds(rep):
    return sorted(f.kind for f in rep.findings)


def one(rep, kind):
    got = [f for f in rep.findings if f.kind == kind]
    assert len(got) == 1, (kind, rep.findings)
    return got[0]


def run(expected=None, venue=None, orders=(), records=(), **kw):
    return rc.reconcile("t", {} if expected is None else expected, {} if venue is None else venue, list(orders), list(records),
                        ours=kw.pop("ours", ours), now_ms=NOW, **kw)


# ---------------------------------------------------------------- the seven questions, one at a time

def test_agreement_is_matched_and_nothing_else():
    rep = run({"BTC": 0.5, "ETH": -2.0}, {"BTC": 0.5, "ETH": -2.0})
    assert kinds(rep) == ["matched", "matched"] and rep.worst == rc.OK and rep.open() == []
    assert rep.to_dict()["ok"] and rep.to_dict()["report_only"]


def test_a_gap_inside_half_a_lot_is_rounding_and_one_beyond_is_a_size_mismatch():
    assert kinds(run({"BTC": 0.5}, {"BTC": 0.50004}, lots={"BTC": 0.0001})) == ["matched"]
    f = one(run({"BTC": 0.5}, {"BTC": 0.5001}, lots={"BTC": 0.0001}), rc.SIZE_MISMATCH)
    assert f.severity == rc.ALERT and f.coin == "BTC" and "0.5001" in f.line and "0.5" in f.line and "more than rounding" in f.line
    assert one(run({"ETH": 1.0}, {"ETH": -1.0}), rc.SIZE_MISMATCH).detail == {"expected": 1.0, "venue": -1.0}     # a flip is a mismatch


def test_with_no_lot_known_only_float_noise_is_forgiven():
    assert kinds(run({"BTC": 0.1 + 0.2}, {"BTC": 0.3})) == ["matched"]
    assert kinds(run({"BTC": 0.3}, {"BTC": 0.301})) == ["size_mismatch"]


def test_a_position_the_book_does_not_know_of():
    f = one(run({}, {"SOL": 3.0}), rc.UNKNOWN_POSITION)
    assert f.severity == rc.ALERT and f.line == "SOL: the venue holds 3 that the book does not know of"


def test_a_book_position_missing_on_the_venue():
    f = one(run({"AVAX": -4.0}, {}), rc.MISSING_POSITION)
    assert f.severity == rc.ALERT and "expects -4 but the venue holds none" in f.line


def test_dust_both_sides_of_half_a_lot_is_not_a_position():
    assert run({"BTC": 0.00002}, {"BTC": 0.0}, lots={"BTC": 0.0001}).findings == []


def test_a_resting_order_of_ours_with_no_intent_is_an_orphan_and_one_with_an_intent_matches():
    orders = [{"cloid": "0xaa01", "coin": "BTC", "side": -1, "sz": 0.5}, {"cloid": "0xaa02", "coin": "ETH", "side": 1, "sz": 2.0}]
    rep = run(orders=orders, intents=["0xAA02"])
    f = one(rep, rc.ORPHAN_ORDER)
    assert f.cloid == "0xaa01" and f.severity == rc.WARN and "sell 0.5" in f.line and "no record of an intent" in f.line
    assert one(rep, rc.MATCHED).cloid == "0xaa02"


def test_an_order_whose_record_is_in_flight_is_not_an_orphan():
    rec = {"c": "0xaa03", "t": OLD, "coin": "BTC", "side": 1, "qty": 0.1, "pass": "p", "venue": {"state": "rest", "status": "open"}}
    rep = run(orders=[{"cloid": "0xaa03", "coin": "BTC", "side": 1, "sz": 0.1}], records=[rec])
    assert kinds(rep) == ["inflight_resolved", "matched"]


def test_an_intent_with_no_order_and_no_fill_is_a_lost_intent():
    rec = {"c": "0xaa04", "t": OLD, "coin": "ETH", "side": -1, "qty": 1.5, "pass": "2026-11-20T10:20:00", "venue": {"state": "absent"}}
    f = one(run(records=[rec]), rc.LOST_INTENT)
    assert f.severity == rc.WARN and f.cloid == "0xaa04" and "ETH sell 1.5" in f.line and "no order and no fill" in f.line and "Not sent again" in f.line


def test_foreign_orders_are_named_with_or_without_an_id():
    rep = run(orders=[{"cloid": "0xcc01", "coin": "BTC", "side": 1, "sz": 1}, {"cloid": "", "coin": "ETH", "side": -1, "sz": 2}])
    got = [f for f in rep.findings if f.kind == rc.FOREIGN_ORDER]
    assert len(got) == 2 and all(f.severity == rc.WARN for f in got)
    assert any("placed by hand" in f.line for f in got) and any("0xcc01" in f.line for f in got)


# ---------------------------------------------------------------- in-flight records: every one listed by id

@pytest.mark.parametrize("state", ["fill", "rest", "cancel", "reject"])
def test_an_answered_record_is_listed_as_resolved(state):
    rec = {"c": "0xaa05", "t": OLD, "coin": "BTC", "side": 1, "qty": 0.2, "venue": {"state": state, "filled": 0.2 if state == "fill" else None}}
    f = one(run(records=[rec]), rc.INFLIGHT_RESOLVED)
    assert f.cloid == "0xaa05" and f.severity == rc.INFO and f"the venue says {state}" in f.line and f.detail["outcome"] == state


def test_a_record_too_recent_is_listed_not_judged_and_one_not_looked_up_is_unchecked():
    recent = {"c": "0xaa06", "t": NOW - 5_000, "coin": "BTC", "side": 1, "qty": 0.2, "venue": {"state": "absent"}}
    f = one(run(records=[recent]), rc.INFLIGHT_RECENT)
    assert f.severity == rc.INFO and "too recent" in f.line
    blind = {"c": "0xaa07", "t": OLD, "coin": "BTC", "side": 1, "qty": 0.2, "venue": {"state": None, "detail": "orderStatus ConnectionError"}}
    f = one(run(records=[blind]), rc.INFLIGHT_UNCHECKED)
    assert f.severity == rc.WARN and "never sent again" in f.line and "ConnectionError" in f.line


def test_unknown_inputs_are_said_and_nothing_is_compared():
    rep = rc.reconcile("t", None, None, None, [], ours=ours, now_ms=NOW, why_unknown="the fills could not be read")
    assert kinds(rep) == ["book_unknown", "venue_unreadable", "venue_unreadable"]
    assert "the fills could not be read" in one(rep, rc.BOOK_UNKNOWN).line


def test_findings_come_worst_first_and_the_report_says_its_worst():
    rep = run({"BTC": 1.0}, {"BTC": 1.0, "SOL": 1.0}, orders=[{"cloid": "0xcc", "coin": "X", "side": 1, "sz": 1}])
    assert [f.severity for f in rep.findings] == [rc.ALERT, rc.WARN, rc.OK]
    d = rep.to_dict()
    assert d["worst"] == rc.ALERT and not d["ok"] and d["counts"] == {"unknown_position": 1, "foreign_order": 1, "matched": 1}
    json.dumps(d)                                                              # it is what reconcile.json holds


# ---------------------------------------------------------------- the book's expected positions

def fill(coin, sz, side, t, tid, cloid="0xaa"):
    return {"coin": coin, "sz": str(sz), "side": side, "time": t, "tid": tid, "cloid": cloid}


def test_testnet_expected_is_the_snapshot_moved_by_our_own_fills_since():
    owned = {"perp": {"BTC": 1.0}, "cloids": ["0xaa1"], "at_ms": 100, "accounted_fill_ids": ["BTC:1"]}
    fills = [fill("BTC", 1, "B", 100, 1, "0xaa1"),                 # already in the snapshot
             fill("BTC", 0.25, "A", 150, 2, "0xaa1"),              # ours, since
             fill("ETH", 5, "B", 160, 3, "0xff"),                  # not ours
             fill("@107", 3, "B", 170, 4, "0xaa1"),                # spot: the hedge is on paper
             fill("ETH", 1, "A", 50, 5, "0xaa1")]                  # before the snapshot
    exp, why = rc.expected_from_owned(owned, fills, lambda c: c.startswith("0xaa"), "0xme")
    assert exp == {"BTC": 0.75} and why == ""
    assert rc.expected_from_owned(owned, None, ours, "0xme") == (None, "the account's fills since the last snapshot could not be read in full")
    assert rc.expected_from_owned({"perp": {"BTC": 2}}, None, ours, "0xme") == ({"BTC": 2.0}, "")        # nothing sent since


def test_testnet_expected_counts_the_venues_liquidation_of_our_leg():
    owned = {"perp": {"ZRO": -10.0}, "cloids": ["0xaa1"], "at_ms": 100, "accounted_fill_ids": []}
    liq = {**fill("ZRO", 10, "B", 200, 9, ""), "liquidation": {"liquidatedUser": "0xME"}}
    assert rc.expected_from_owned(owned, [liq], ours, "0xme")[0] == {"ZRO": 0.0}


def test_mainnet_expected_starts_flat_at_arming_and_is_kept_as_a_running_total():
    pos, led, why = rc.expected_from_fills({}, [fill("BTC", 0.1, "B", 1000, 1), fill("BTC", 0.1, "B", 1000, 2), fill("ETH", 1, "B", 900, 3)],
                                           ours, "0xme", "2026-11-20T00:00:00", 950)
    assert pos == {"BTC": 0.2} and led["at_ms"] == 1000 and led["tids_at"] == ["1", "2"] and why == ""
    pos2, led2, _ = rc.expected_from_fills(led, [fill("BTC", 0.1, "B", 1000, 2), fill("BTC", 0.2, "A", 1100, 4)], ours, "0xme", "2026-11-20T00:00:00", 950)
    assert pos2 == {} and led2["at_ms"] == 1100                        # the boundary fill is not counted twice; a flat coin drops out
    pos3, _, _ = rc.expected_from_fills(led2, [], ours, "0xme", "2026-11-21T00:00:00", 5000)
    assert pos3 == {}                                                  # armed again: flat again
    assert rc.expected_from_fills(led, None, ours, "0xme", "2026-11-20T00:00:00", 950)[:2] == (None, None)


# ---------------------------------------------------------------- readers on a fake info endpoint

class FakeInfo:
    def __init__(self, pos=None, orders=None, fills=(), status=None, fail=()):
        self.pos, self.orders, self.fills, self.status, self.fail, self.calls = pos or {}, orders or {}, list(fills), status or {}, set(fail), []

    def __call__(self, body):
        t = body["type"]
        self.calls.append(t)
        if t in self.fail:
            raise ConnectionError(t)
        dex = body.get("dex", "")
        if t == "clearinghouseState":
            return {"assetPositions": [{"position": {"coin": c, "szi": str(q)}} for c, q in self.pos.items() if (dex == "xyz") == c.startswith("xyz:")]}
        if t == "frontendOpenOrders":
            return list(self.orders.get(dex, []))
        if t == "userFillsByTime":
            return [f for f in self.fills if f["time"] >= body["startTime"]][:rc.FILL_PAGE]
        if t == "orderStatus":
            return self.status.get(body["oid"], {"status": "unknownOid"})
        if t == "meta":
            return {"universe": [{"name": "BTC", "szDecimals": 4}]} if not dex else {"universe": [{"name": "xyz:CL", "szDecimals": 2}]}
        raise AssertionError(t)


def test_readers_take_every_dex_and_the_open_orders_as_rows():
    info = FakeInfo(pos={"BTC": 0.5, "xyz:CL": -2}, orders={"": [{"coin": "BTC", "side": "A", "sz": "0.5", "cloid": "0xAA", "oid": 7}],
                                                           "xyz": [{"coin": "xyz:CL", "side": "B", "sz": "2", "cloid": None, "oid": 8}]})
    assert rc.venue_positions(info, "0xme", ["", "xyz"]) == {"BTC": 0.5, "xyz:CL": -2.0}
    rows = rc.open_orders(info, "0xme", ["", "xyz"])
    assert rows[0]["cloid"] == "0xaa" and rows[0]["side"] == -1 and rows[1]["cloid"] == "" and rows[1]["sz"] == 2.0
    assert rc.lot_sizes(info, ["", "xyz"]) == {"BTC": 0.0001, "xyz:CL": 0.01}
    with pytest.raises(ConnectionError):
        rc.venue_positions(FakeInfo(fail={"clearinghouseState"}), "0xme", [""])


def test_fills_are_read_page_by_page_and_too_many_are_incomplete():
    many = [fill("BTC", 1, "B", 1000 + i, i) for i in range(rc.FILL_PAGE + 10)]
    got = rc.fills_since(FakeInfo(fills=many), "0xme", 0)
    assert len(got) == rc.FILL_PAGE + 10                               # the boundary millisecond is not counted twice
    assert rc.fills_since(FakeInfo(fills=many), "0xme", 0, pages=1) is None


def test_resolve_asks_the_venue_by_client_id_and_never_sends():
    recs = [{"c": c, "t": OLD, "coin": "BTC", "side": 1, "qty": 1} for c in ("0xf1", "0xf2", "0xf3", "0xf4", "0xf5", "0xf6")]
    recs.append({"c": "0xf7", "t": NOW - 1000, "coin": "BTC", "side": 1, "qty": 1})
    status = {"0xf2": {"status": "order", "order": {"status": "open", "order": {"oid": 2}}},
              "0xf3": {"status": "order", "order": {"status": "canceled", "order": {"oid": 3, "origSz": "1", "sz": "1"}}},
              "0xf4": {"status": "order", "order": {"status": "perpMarginRejected", "order": {"oid": 4}}},
              "0xf6": {"status": "order", "order": {"status": "canceled", "order": {"oid": 6, "origSz": "1", "sz": "0.4"}}}}
    info = FakeInfo(fills=[fill("BTC", 1, "B", OLD + 10, 1, "0xf1")], status=status)
    out = {r["c"]: r["venue"] for r in rc.resolve(info, "0xme", recs, info.fills, NOW)}
    assert out["0xf1"]["state"] == "fill" and out["0xf1"]["filled"] == 1.0
    assert [out[c]["state"] for c in ("0xf2", "0xf3", "0xf4", "0xf5")] == ["rest", "cancel", "reject", "absent"]
    assert out["0xf6"]["state"] is None and "0.6 filled" in out["0xf6"]["detail"]          # part filled, fill not seen: not concluded
    assert out["0xf7"] == {"state": "recent"}
    assert info.calls.count("orderStatus") == 6 and not {"order", "cancelByCloid"} & set(info.calls)
    no_fills = rc.resolve(info, "0xme", recs[4:5], None, NOW)[0]["venue"]
    assert no_fills["state"] is None                                   # unknown id but the fills unread: not called absent


# ---------------------------------------------------------------- testnet: the start of each pass

def post_for(info):
    class R:
        def __init__(self, j):
            self.j = j

        def raise_for_status(self):
            pass

        def json(self):
            return self.j
    return lambda url, json, timeout: R(info(json))


def test_testnet_pass_writes_the_report_and_closes_only_what_the_venue_answered(tmp_path):
    st = tmp_path / "stack_c" / "testnet"
    st.mkdir(parents=True)
    (st / "owned.json").write_text(json.dumps({"perp": {"BTC": 0.5}, "cloids": ["0xaa1", "0xaa2", "0xaa3"], "at_ms": OLD - 60_000,
                                               "accounted_fill_ids": [], "dexes": [""]}), encoding="utf-8")
    p = st / inflight.INFLIGHT
    inflight.record_open(p, [{"cloid": "0xaa2", "coin": "BTC", "side": 1, "qty": 0.1}], "pass-1", OLD)
    inflight.record_open(p, [{"cloid": "0xaa3", "coin": "ETH", "side": 1, "qty": 1.0}], "pass-1", OLD)
    info = FakeInfo(pos={"BTC": 0.6, "SOL": 2.0}, fills=[fill("BTC", 0.1, "B", OLD + 5, 11, "0xaa2")],
                    orders={"": [{"coin": "BTC", "side": "A", "sz": "0.6", "cloid": "0xdead", "oid": 1}]})
    d = rc.testnet_pass(st, "0xme", post_for(info), pd.Timestamp(NOW, unit="ms"), "stack_c")
    assert json.loads((st / rc.FILE).read_text(encoding="utf-8")) == json.loads(json.dumps(d, default=str))
    got = {f["kind"]: f for f in d["findings"]}
    assert got["matched"]["coin"] == "BTC"                             # 0.5 + our 0.1 fill
    assert got["unknown_position"]["coin"] == "SOL" and got["foreign_order"]["cloid"] == "0xdead"
    assert got["inflight_resolved"]["cloid"] == "0xaa2" and got["lost_intent"]["cloid"] == "0xaa3"
    assert d["inputs"]["inflight_open"] == ["0xaa2", "0xaa3"] and sorted(d["inputs"]["closed_now"]) == ["0xaa2", "0xaa3"]
    assert inflight.pending(p) == [] and inflight.read(p)["0xaa2"]["via"] == "reconcile"
    assert not {"order", "cancelByCloid"} & set(info.calls)


def test_testnet_pass_without_an_account_does_nothing_and_a_fault_is_a_report(tmp_path):
    assert rc.testnet_pass(tmp_path, "", lambda *a, **k: pytest.fail("read")) is None
    d = rc.testnet_pass(tmp_path, "0xme", post_for(FakeInfo(fail={"clearinghouseState", "frontendOpenOrders", "userFillsByTime", "meta"})))
    assert {f["kind"] for f in d["findings"]} == {"venue_unreadable"} and (tmp_path / rc.FILE).exists()


def test_a_testnet_pass_runs_reconcile_first_and_trades_exactly_as_before(tmp_path, monkeypatch):
    """The whole cycle on test_stack_exec's stand-in exchange: the report is written, every order has an in-flight record closed on its
    fill, and what the cycle did is what it does with reconcile switched off."""
    from apex.live import stack_testnet as tn
    from tests import test_stack_exec as X
    monkeypatch.setattr(X.s, "margin_modes", lambda *a, **k: {})
    monkeypatch.setattr(X.s, "usdc_rates", lambda *a, **k: {"supply": 0.03, "borrow": 0.05})
    on_ex, off_ex = X.FakeEx(), X.FakeEx()
    on = X.tn_run(tmp_path / "on", on_ex)
    monkeypatch.setattr(rc, "testnet_pass", lambda *a, **k: None)
    off = X.tn_run(tmp_path / "off", off_ex)
    strip = lambda r: {k: r[k] for k in ("status", "orders", "failed", "skipped")}      # noqa: E731
    assert strip(on) == strip(off) and on_ex.pos == off_ex.pos and on["testnet"]["status"] == off["testnet"]["status"] == "ok"
    st = tmp_path / "on" / "stack_c" / "testnet"
    assert (st / rc.FILE).exists() and not (tmp_path / "off" / "stack_c" / "testnet" / rc.FILE).exists()
    recs = inflight.read(st / inflight.INFLIGHT)
    sent = {str(f["cloid"]).lower() for f in on_ex.fills}
    assert sent and set(recs) == sent and all(r.get("outcome") == "fill" for r in recs.values())
    assert all(r["pass"] == X.SAT.isoformat() for r in recs.values())
    assert tn.inflight is inflight


# ---------------------------------------------------------------- mainnet: at readiness

def test_mainnet_readiness_reads_only_and_keeps_outcomes_out_of_the_loops_file(tmp_path, monkeypatch):
    from apex.live import mainnet as M
    monkeypatch.chdir(tmp_path)
    sent = M.SENT
    M.record_sent("0xaa01", OLD, order={"coin": "BTC", "side": 1, "qty": 0.1, "pass": "p1"})
    before = sent.read_bytes()
    status = {"0xaa01": {"status": "order", "order": {"status": "filled", "order": {"oid": 1}}}}
    info = FakeInfo(status=status)
    monkeypatch.setattr(M, "info", lambda body, post=None: info(body))
    d = rc.mainnet_readiness("0xme", None, {"BTC": 0.1}, now_ms=NOW)
    assert sent.read_bytes() == before                                 # SENT is the armed loop's alone
    assert d["resolved"]["0xaa01"]["outcome"] == "fill" and not d["inputs"]["armed"]
    assert {f["kind"] for f in d["findings"]} == {"unknown_position", "inflight_resolved"}      # not armed: it expects to hold nothing
    again = rc.mainnet_readiness("0xme", None, {}, now_ms=NOW + 1000)
    assert again["inputs"]["inflight_open"] == [] and "0xaa01" in again["resolved"]
    assert (M.STATE / rc.FILE).exists()


def test_mainnet_readiness_when_armed_builds_the_book_from_this_machines_fills(tmp_path, monkeypatch):
    from apex.live import exch_stops as xs
    from apex.live import mainnet as M
    monkeypatch.chdir(tmp_path)
    M.STATE.mkdir(parents=True)
    M.ARMED.write_text(json.dumps({"at": pd.Timestamp(OLD - 3_600_000, unit="ms").isoformat(), "by": "owner"}), encoding="utf-8")
    mine = M.order_cloid("plan-1")
    other = M.ORDER_PREFIX + xs.host_tag("another-pc") + "0" * 16
    info = FakeInfo(fills=[fill("BTC", 0.2, "B", OLD, 1, mine), fill("ETH", 1, "B", OLD, 2, other)],
                    orders={"": [{"coin": "ETH", "side": "A", "sz": "1", "cloid": other, "oid": 5}]})
    monkeypatch.setattr(M, "info", lambda body, post=None: info(body))
    d = rc.mainnet_readiness("0xme", None, {"BTC": 0.2, "ETH": 1.0}, now_ms=NOW)
    got = {f["kind"]: f for f in d["findings"]}
    assert got["matched"]["coin"] == "BTC" and got["unknown_position"]["coin"] == "ETH" and got["foreign_order"]["cloid"] == other
    assert d["ledger"]["pos"] == {"BTC": 0.2}


def test_mainnet_readiness_wiring_changes_no_item(tmp_path, monkeypatch):
    from apex.live import mainnet as M
    monkeypatch.chdir(tmp_path)
    calls = []
    monkeypatch.setattr(rc, "mainnet_readiness", lambda *a, **k: calls.append(a) or (_ for _ in ()).throw(RuntimeError("boom")))
    from tests import test_mainnet as TM
    cfg = {**M.DEFAULTS, "address": TM.ADDR, "agent_address": TM.AGENT}
    r = M.readiness(TM.NOW, TM.fake_post(), cfg)
    assert calls and r["items"] and M.READY.exists()                   # a raising report changes nothing in readiness


# ---------------------------------------------------------------- hl_status

def report_file(tmp_path, findings, at=pd.Timestamp("2026-11-20 10:00")):
    p = tmp_path / rc.FILE
    p.write_text(json.dumps({"at": at.isoformat(), "findings": findings}), encoding="utf-8")
    return p


def test_status_lines_name_every_open_finding_and_raise_one_problem_without_sizes(tmp_path):
    rep = run({"BTC": 1.0}, {"BTC": 1.2, "SOL": 1.0}, lots={"BTC": 0.001})
    p = report_file(tmp_path, rep.to_dict()["findings"])
    lines, bad = rc.status_lines(p, "stack_c testnet copy", pd.Timestamp("2026-11-20 10:30"))
    assert len(lines) == 3 and "2 finding(s)" in lines[0] and any("SOL" in x for x in lines)
    assert len(bad) == 1 and "size mismatch BTC" in bad[0] and "unknown position SOL" in bad[0] and "1.2" not in bad[0]
    p2 = report_file(tmp_path, run({"BTC": 1.0}, {"BTC": 1.4, "SOL": 3.0}, lots={"BTC": 0.001}).to_dict()["findings"])
    assert rc.status_lines(p2, "stack_c testnet copy", pd.Timestamp("2026-11-20 10:30"))[1] == bad      # the same episode: the same problem text


def test_status_lines_are_quiet_when_matched_old_or_not_alerting(tmp_path):
    assert rc.status_lines(report_file(tmp_path, run({"BTC": 1}, {"BTC": 1}).to_dict()["findings"]), "x", pd.Timestamp("2026-11-20 10:30")) == ([], [])
    p = report_file(tmp_path, run({}, {"SOL": 1}).to_dict()["findings"])
    lines, bad = rc.status_lines(p, "x", pd.Timestamp("2026-11-20 20:00"))
    assert lines and not bad                                           # older than STALE_H
    assert rc.status_lines(p, "mainnet", pd.Timestamp("2026-11-20 10:30"), alert=False)[1] == []
    info_only = report_file(tmp_path, run(records=[{"c": "0xaa", "t": NOW - 1000, "coin": "BTC", "side": 1, "qty": 1, "venue": {"state": "recent"}}]).to_dict()["findings"])
    lines, bad = rc.status_lines(info_only, "x", pd.Timestamp("2026-11-20 10:30"))
    assert lines and not bad
    assert rc.status_lines(tmp_path / "none.json", "x", pd.Timestamp("2026-11-20")) == ([], [])


def test_hl_status_shows_the_testnet_report(tmp_path):
    from apex import hl_status as hs
    d = tmp_path / "stack_c"
    (d / "testnet").mkdir(parents=True)
    (d / "testnet" / "testnet_status.json").write_text(json.dumps({"ran": "2026-11-20T10:00:00", "status": "ok", "last_ok": "2026-11-20T10:00:00"}), encoding="utf-8")
    report_file(d / "testnet", run({}, {"SOL": 1}).to_dict()["findings"])
    lines, bad = hs.testnet_lines("stack_c", d, pd.Timestamp("2026-11-20 10:30"))
    assert any("reconcile" in x for x in lines) and any("unknown position SOL" in b for b in bad)

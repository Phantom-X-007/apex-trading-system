"""Wave 51-2: IC Markets MT5 gold / FX, Deribit options and Polymarket / Kalshi live rails.

Rejection, reduction bypass, idempotency (lookup first), disarmed-by-default, proof gate, MT5 inverted SL / wide spread / stale bridge,
the Deribit naked-short hard block, binary price bounds and the calibration gate, and the hash-chained journal (tamper, power cut,
no secrets). Everything runs against an in-memory fake venue: no network, no real clock (a fixed PC-clock value in ms).
"""
from __future__ import annotations

import ast
import json
import os
import pathlib
import random
import threading
import time
from datetime import date, datetime, timezone
from decimal import Decimal as D
from pathlib import Path

import pytest

from apex.live import deribit_options_exec as drb
from apex.live import mt5_gold_fx_exec as mt5
from apex.live import prediction_markets_exec as pm

ROOT = Path(__file__).resolve().parents[1]
RAILS = (mt5, drb, pm)
NOW = 1_800_000_000_000                       # 2027-01-15 08:00 UTC on the PC clock
EXPIRY = date(2027, 3, 26)                    # ~70 days after NOW
SECRET = "s3cr3t-never-journal-me-0123456789"
CYCLE = "2027-01-15T08"


class Clock:
    def __init__(self, t: int = NOW) -> None:
        self.t = t

    def __call__(self) -> int:
        return self.t


class FakeVenue:
    """In-memory venue: remembers every accepted order by cloid (as a real venue's open orders + history would). fill is the share of
    each accepted order that fills at once (below 1 the order rests "open"); delay_s widens race windows for the thread tests."""

    def __init__(self, accept: bool = True, remember: bool = True, fill: D = D(1), delay_s: float = 0.0) -> None:
        self.accept, self.remember, self.fill, self.delay_s = accept, remember, fill, delay_s
        self.book: dict = {}
        self.sent: list = []
        self.calls: list = []
        self.lookup_error: Exception | None = None
        self.send_error: Exception | None = None

    def lookup(self, cloid):
        self.calls.append(("lookup", cloid))
        if self.delay_s:
            time.sleep(self.delay_s)
        if self.lookup_error is not None:
            raise self.lookup_error
        return self.book.get(cloid)

    def send(self, payload):
        self.calls.append(("send", payload["cloid"]))
        if self.delay_s:
            time.sleep(self.delay_s)
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(dict(payload))
        amount = D(payload.get("amount", payload.get("volume", payload.get("size"))))
        filled = str(amount * self.fill) if self.accept else "0"
        status = ("filled" if self.fill >= 1 else "open") if self.accept else "rejected_by_venue"
        if self.accept and self.remember:
            self.book[payload["cloid"]] = {"status": status, "instrument_name": payload.get("instrument_name"),
                                           "direction": payload.get("side"), "filled_amount": filled,
                                           "reduce_only": payload.get("reduce_only")}
        return {"accepted": self.accept, "status": status, "filled_amount": filled, "api_secret": SECRET, "auth": {"bearer": SECRET}}


class PositionVenue(FakeVenue):
    """A venue that also reports the live position of an instrument (transport.position)."""

    def __init__(self, pos, **kw) -> None:
        super().__init__(**kw)
        self.pos = pos
        self.position_error: Exception | None = None

    def position(self, instrument):
        if self.position_error is not None:
            raise self.position_error
        return self.pos


def _env(module, armed: bool) -> dict:
    return {module.FLAG_ENV: "1"} if armed else {}


# ------------------------------------------------------------------------------------------------ builders
def mt5_rail(tmp_path, venue=None, *, armed=True, proof=True, clock=None, name="mt5.json", **kw):
    return mt5.Mt5GoldFxRail(tmp_path / name, transport=venue, env=_env(mt5, armed), proof_gate_passed=proof,
                             now_ms=clock or Clock(), **kw)


def mt5_order(**over):
    base = dict(symbol="XAUUSD", side="BUY", lots="0.10", cycle=CYCLE, entry_price="2650.10", stop_loss="2640.00", bid="2650.00",
                ask="2650.10", heartbeat_recv_ms=NOW - 500)
    base.update(over)
    return mt5.Mt5Order(**base)


def drb_rail(tmp_path, venue=None, *, armed=True, proof=True, clock=None, name="drb.json", **kw):
    kw.setdefault("max_structure_loss_usd", "3000")      # a 90k/85k put spread x 0.5 BTC = $2,500 + fees fits; the default is $1,000
    return drb.DeribitOptionsRail(tmp_path / name, transport=venue, env=_env(drb, armed), proof_gate_passed=proof,
                                  now_ms=clock or Clock(), **kw)


PUT_90K = drb.OptionLeg("BTC", EXPIRY, "90000", "P")
PUT_85K = drb.OptionLeg("BTC", EXPIRY, "85000", "P")


def drb_order(leg=PUT_85K, side="BUY", **over):
    base = dict(leg=leg, side=side, amount="0.5", cycle=CYCLE, limit_price="0.0100", mark_price="0.0100", mark_iv="0.62",
                underlying_price_usd="100000", quote_recv_ms=NOW - 200)
    base.update(over)
    return drb.OptionOrder(**base)


def pm_rail(tmp_path, venue=None, *, armed=True, proof=True, clock=None, name="pm.json", **kw):
    return pm.PredictionMarketsRail(tmp_path / name, transport=venue, env=_env(pm, armed), proof_gate_passed=proof,
                                    now_ms=clock or Clock(), **kw)


def pm_order(**over):
    base = dict(venue="polymarket", market_id="nyc-high-temp-2027-01-16-45f", outcome="YES", side="BUY", shares="100",
                limit_price="0.40", cycle=CYCLE, model_prob="0.50", brier_ece_calibrated=True, time_to_expiry_s=86_400,
                market_exposure_usd="0")
    base.update(over)
    return pm.BinaryOrder(**base)


def _tamper(path: Path, mutate) -> None:
    lines = path.read_bytes().splitlines()
    if len(lines) > 1 and json.loads(lines[0]).get("format") == pm.JOURNAL_FORMAT:   # the prediction rail's JSONL journal (W62 H-3)
        recs = [json.loads(x) for x in lines[1:]]
        mutate(recs)
        path.write_bytes(b"".join(x + b"\n" for x in [lines[0]] + [json.dumps(r).encode("utf-8") for r in recs]))
        return
    doc = json.loads(path.read_text(encoding="utf-8"))
    mutate(doc["records"])
    path.write_text(json.dumps(doc), encoding="utf-8")


# ------------------------------------------------------------------------------------------------ module-level guarantees
@pytest.mark.parametrize("module", RAILS, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_modules_ship_disarmed_and_never_claim_live(module):
    assert module.LIVE_ORDER_CAPABLE is False
    assert module.EXECUTION_MODE == "DISARMED_RAIL"
    assert module.FLAG_ENV in ("APEX_MT5_LIVE_ARMED", "APEX_DERIBIT_LIVE_ARMED", "APEX_PREDICTION_LIVE_ARMED")
    assert isinstance(module.DisarmedTransport().send({"cloid": "x"}), dict)
    assert module.DisarmedTransport().send({"cloid": "x"})["accepted"] is False
    assert module.DisarmedTransport().lookup("x") is None


@pytest.mark.parametrize("module", RAILS, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_arming_flag_must_be_exactly_one(module, tmp_path):
    cls = {mt5: mt5.Mt5GoldFxRail, drb: drb.DeribitOptionsRail, pm: pm.PredictionMarketsRail}[module]
    for value, armed in ((None, False), ("0", False), ("", False), ("true", False), ("yes", False), ("2", False), ("1", True)):
        env = {} if value is None else {module.FLAG_ENV: value}
        assert cls(tmp_path / "j.json", env=env).armed() is armed, value
    assert cls(tmp_path / "j.json", env={}).proof_gate_passed is False          # the proof gate is closed by default too
    assert cls(tmp_path / "j.json", env={}, proof_gate_passed="yes").proof_gate_passed is False


FORBIDDEN_IMPORTS = {"socket", "ssl", "requests", "urllib", "http", "httpx", "aiohttp", "websocket", "websockets", "ccxt",
                     "MetaTrader5", "web3", "eth_account", "py_clob_client", "subprocess", "asyncio", "pickle"}
ALLOWED_IMPORTS = {"__future__", "hashlib", "json", "os", "re", "threading", "time", "dataclasses", "datetime", "decimal", "pathlib",
                   "typing", "msvcrt", "fcntl"}     # the last two: the prediction journal's OS writer lock (W62 H-3), local files only


@pytest.mark.parametrize("module", RAILS, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_modules_make_no_network_imports(module):
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    seen = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            seen.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                # only apex/fsutil.py (durable writes) and apex/live/host_stamp.py (the journal's host stamp, W63; local, no network)
                assert ((node.module == "fsutil" and node.level == 2)
                        or (node.module is None and node.level == 1 and [a.name for a in node.names] == ["host_stamp"])), ast.unparse(node)
            else:
                seen.add((node.module or "").split(".")[0])
    assert not seen & FORBIDDEN_IMPORTS
    assert seen <= ALLOWED_IMPORTS, seen - ALLOWED_IMPORTS


def _kernel(module) -> str:
    src = Path(module.__file__).read_text(encoding="utf-8")
    start = src.index("# " + "=" * 101 + " rail kernel (Wave 51-2)")
    end = src.index("# " + "=" * 101, start + 10)
    return src[start:end]


def test_rail_kernel_is_identical_in_all_three_rails():
    kernels = {m.__name__: _kernel(m) for m in RAILS}
    assert len(set(kernels.values())) == 1, "the Wave 51-2 rail kernel drifted between files"
    assert "def _dispatch" in kernels[mt5.__name__] and "class HashChainJournal" in kernels[mt5.__name__]


# ------------------------------------------------------------------------------------------------ kernel (all three rails)
@pytest.mark.parametrize("module", RAILS, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_dec_is_exact_and_refuses_floats_bools_nan_inf(module):
    assert module.dec("0.10", "x") == D("0.10") and str(module.dec("0.10", "x")) == "0.10"
    assert module.dec(3, "x") == D(3)
    assert module.dec(D("2650.1"), "x") == D("2650.1")
    for bad in (0.1, 1.0, True, False, "NaN", "sNaN", "Infinity", "-inf", "abc", "", None, [1], b"1"):
        with pytest.raises(module.RailInputError):
            module.dec(bad, "x")


@pytest.mark.parametrize("module", RAILS, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_step_rounding_property(module):
    rng = random.Random(51_2)
    for _ in range(2_000):
        step = rng.choice((D("0.01"), D("0.1"), D("1"), D("0.0001"), D("0.00001"), D("0.0005")))
        x = D(rng.randrange(0, 10_000_000)).scaleb(-rng.randrange(0, 7))
        lo, hi = module.floor_to_step(x, step), module.ceil_to_step(x, step)
        assert lo <= x <= hi
        assert lo % step == 0 and hi % step == 0
        assert x - lo < step and hi - x < step
        assert (lo == hi) == (x % step == 0)


@pytest.mark.parametrize("module", RAILS, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_journal_chain_verifies_and_detects_every_tamper(module, tmp_path):
    path = tmp_path / "j.json"
    j = module.HashChainJournal(path, "schema.v1")
    assert j.verify() == (True, "ok") and j.head() == f"{module.GENESIS}:schema.v1"
    recs = [j.append("INTENT", f"c{i}", NOW + i, {"n": i, "px": D("1.25")}) for i in range(4)]
    assert j.verify() == (True, "ok")
    assert j.head() == recs[-1]["hash"]
    assert [r["prev"] for r in recs[1:]] == [r["hash"] for r in recs[:-1]]
    good = path.read_text(encoding="utf-8")

    mutations = {
        "edit a value": lambda rs: rs[1]["data"].__setitem__("px", "9.99"),
        "edit an event": lambda rs: rs[2].__setitem__("event", "ACK"),
        "delete a middle record": lambda rs: rs.pop(1),
        "reorder": lambda rs: rs.reverse(),
        "insert a forged record": lambda rs: rs.insert(2, dict(rs[1])),
        "rehash one record only": lambda rs: (rs[1]["data"].__setitem__("n", 7),
                                              rs[1].__setitem__("hash", module._link(rs[1]["prev"],
                                                                                     {k: v for k, v in rs[1].items() if k != "hash"}))),
    }
    for label, mutate in mutations.items():
        path.write_text(good, encoding="utf-8")
        _tamper(path, mutate)
        ok, why = j.verify()
        assert not ok and why.startswith("JOURNAL_TAMPERED"), label
        with pytest.raises(module.JournalTampered):
            j.append("INTENT", "next", NOW, {})                     # nothing is ever appended to a broken chain
    path.write_text(json.dumps({"schema": "other.v1", "records": []}), encoding="utf-8")
    assert j.verify()[0] is False
    path.unlink()                                                    # deleted history is not "no history" while the .bak remains
    ok, why = j.verify()
    assert not ok and why.startswith("JOURNAL_TAMPERED")


@pytest.mark.parametrize("module", RAILS, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_journal_survives_power_cut_through_bak_and_fails_closed_without_one(module, tmp_path):
    path = tmp_path / "j.json"
    told: list = []
    j = module.HashChainJournal(path, "schema.v1", notify=told.append)
    j.append("INTENT", "c0", NOW, {"n": 0})
    j.append("ACK", "c0", NOW, {"accepted": True})
    path.write_bytes(b"\x00" * 64)                                   # torn by a power cut: .bak holds the last good bytes
    assert [r["event"] for r in j.records()] == ["INTENT", "ACK"]
    assert told, "the owner is told once when the .bak is used"
    path.with_name(path.name + ".bak").write_bytes(b"{half a doc")
    with pytest.raises(module.JournalError) as e:
        j.records()
    assert e.value.reason == "JOURNAL_UNREADABLE"


@pytest.mark.parametrize("module", RAILS, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_journal_never_writes_secret_named_fields(module, tmp_path):
    path = tmp_path / "j.json"
    j = module.HashChainJournal(path, "schema.v1")
    j.append("ACK", "c0", NOW, {"api_secret": SECRET, "nested": {"private_key": SECRET, "ok": 1, "Passphrase": SECRET},
                                "rows": [{"password": SECRET, "signature": SECRET, "API_KEY": SECRET}], "access_token": SECRET})
    text = path.read_text(encoding="utf-8") + path.with_name(path.name + ".bak").read_text(encoding="utf-8")
    assert SECRET not in text
    assert j.records()[0]["data"] == {"nested": {"ok": 1}, "rows": [{}]}


# ------------------------------------------------------------------------------------------------ MT5 gold / FX
def test_mt5_disarmed_by_default_and_proof_gated(tmp_path):
    venue = FakeVenue()
    r = mt5_rail(tmp_path, venue, armed=False, proof=False)
    res = r.submit(mt5_order())
    assert res.status == mt5.REJECTED and {"NOT_ARMED", "PROOF_GATE_NOT_PASSED"} <= set(res.reasons)
    res = mt5_rail(tmp_path, venue, armed=True, proof=False, name="b.json").submit(mt5_order())
    assert res.status == mt5.REJECTED and res.reasons == ("PROOF_GATE_NOT_PASSED",)
    res = mt5_rail(tmp_path, venue, armed=False, proof=True, name="c.json").submit(mt5_order())
    assert res.status == mt5.REJECTED and res.reasons == ("NOT_ARMED",)
    assert venue.sent == [] and venue.calls == []                    # refused before the venue is even asked
    res = mt5_rail(tmp_path, venue, name="d.json").submit(mt5_order())
    assert res.status == mt5.ACCEPTED and len(venue.sent) == 1


def test_mt5_default_transport_sends_nothing_even_when_armed(tmp_path):
    r = mt5.Mt5GoldFxRail(tmp_path / "j.json", env={mt5.FLAG_ENV: "1"}, proof_gate_passed=True, now_ms=Clock())
    res = r.submit(mt5_order())
    assert res.status == mt5.NOT_ACCEPTED and res.reasons == ("DISARMED_NOOP",)
    assert isinstance(r.transport, mt5.DisarmedTransport)


def test_mt5_lots_round_down_never_up(tmp_path):
    venue = FakeVenue()
    r = mt5_rail(tmp_path, venue)
    cases = {"0.019": D("0.01"), "0.0199999": D("0.01"), "0.10": D("0.10"), "1.009": D("1.00"), "0.57": D("0.57")}
    for i, (lots, want) in enumerate(cases.items()):
        res = r.submit(mt5_order(lots=lots, leg=f"l{i}"))
        assert res.status == mt5.ACCEPTED, (lots, res.reasons)
        assert res.payload["volume"] == want and res.payload["volume"] <= D(lots)
    assert r.submit(mt5_order(lots="0.009", leg="a")).reasons == ("BELOW_MIN_LOT",)
    assert r.submit(mt5_order(lots="1.01", leg="b")).reasons == ("ABOVE_MAX_LOT",)
    assert r.submit(mt5_order(lots="0", leg="c")).reasons == ("LOTS_NOT_POSITIVE",)
    assert r.submit(mt5_order(lots=0.1, leg="d")).reasons == ("LOTS_INVALID",)       # binary float refused, never converted
    assert r.submit(mt5_order(symbol="BTCUSD", leg="e")).reasons == ("SYMBOL_NOT_ALLOWLISTED",)


def test_mt5_stop_loss_is_mandatory_and_direction_checked(tmp_path):
    r = mt5_rail(tmp_path, FakeVenue())
    assert "STOP_LOSS_MISSING" in r.submit(mt5_order(stop_loss=None)).reasons
    assert "STOP_LOSS_INVERTED" in r.submit(mt5_order(stop_loss="2660.00")).reasons                 # BUY with SL above entry
    assert "STOP_LOSS_INVERTED" in r.submit(mt5_order(stop_loss="2650.10")).reasons                 # SL at entry
    assert "STOP_LOSS_INVERTED" in r.submit(mt5_order(stop_loss="2650.095")).reasons                # rounds onto the entry
    assert "STOP_LOSS_INSIDE_SPREAD" in r.submit(mt5_order(stop_loss="2650.05")).reasons            # BUY closes at the bid
    assert "STOP_LOSS_NOT_POSITIVE" in r.submit(mt5_order(stop_loss="-1")).reasons
    assert "STOP_LOSS_INVALID" in r.submit(mt5_order(stop_loss=2640.0)).reasons
    sell = dict(side="SELL", entry_price="2650.00")
    assert "STOP_LOSS_INVERTED" in r.submit(mt5_order(stop_loss="2640.00", **sell)).reasons         # SELL with SL below entry
    assert "STOP_LOSS_INSIDE_SPREAD" in r.submit(mt5_order(stop_loss="2650.05", **sell)).reasons    # SELL closes at the ask
    assert "TAKE_PROFIT_INVERTED" in r.submit(mt5_order(take_profit="2600.00")).reasons
    ok = r.submit(mt5_order(stop_loss="2660.004", take_profit="2600.006", leg="s", **sell))
    assert ok.status == mt5.ACCEPTED
    assert ok.payload["sl"] == D("2660.00") and ok.payload["tp"] == D("2600.01")                  # both moved toward the entry
    ok = r.submit(mt5_order(stop_loss="2640.005", leg="b"))
    assert ok.status == mt5.ACCEPTED and ok.payload["sl"] == D("2640.01")


def test_mt5_wide_spread_and_bad_quotes_fail_closed(tmp_path):
    r = mt5_rail(tmp_path, FakeVenue())
    assert r.submit(mt5_order(bid="2650.00", ask="2652.00")).reasons == ("SPREAD_TOO_WIDE",)       # ~7.5 bp, e.g. at rollover
    assert "QUOTE_INVALID" in r.submit(mt5_order(bid="2650.20", ask="2650.10")).reasons             # crossed
    assert "QUOTE_INVALID" in r.submit(mt5_order(bid="0", ask="2650.10")).reasons
    assert "BID_MISSING" in r.submit(mt5_order(bid=None)).reasons
    assert "ASK_INVALID" in r.submit(mt5_order(ask="NaN")).reasons
    wide_ok = mt5_rail(tmp_path, FakeVenue(), max_spread_bp="10", name="w.json")
    assert wide_ok.submit(mt5_order(bid="2650.00", ask="2652.00", stop_loss="2640")).status == mt5.ACCEPTED


def test_mt5_stale_missing_or_future_bridge_heartbeat_fails_closed(tmp_path):
    clock = Clock()
    r = mt5_rail(tmp_path, FakeVenue(), clock=clock)
    assert r.submit(mt5_order(heartbeat_recv_ms=NOW - 5_001)).reasons == ("BRIDGE_HEARTBEAT_STALE",)   # weekend close / dead terminal
    assert r.submit(mt5_order(heartbeat_recv_ms=None)).reasons == ("BRIDGE_HEARTBEAT_MISSING",)
    assert r.submit(mt5_order(heartbeat_recv_ms=True)).reasons == ("BRIDGE_HEARTBEAT_MISSING",)
    assert r.submit(mt5_order(heartbeat_recv_ms=str(NOW))).reasons == ("BRIDGE_HEARTBEAT_MISSING",)
    assert r.submit(mt5_order(heartbeat_recv_ms=NOW + 5_000)).reasons == ("BRIDGE_HEARTBEAT_CLOCK",)
    assert r.submit(mt5_order(heartbeat_recv_ms=NOW - 5_000)).status == mt5.ACCEPTED


def test_mt5_reductions_bypass_every_entry_gate(tmp_path):
    venue = FakeVenue()
    halt = tmp_path / "HALT"
    halt.write_text("x")
    r = mt5_rail(tmp_path, venue, armed=False, proof=False, halt_file=halt, max_spread_bp="0.0001")
    r.halt()
    close = r.submit(mt5_order(side="SELL", reduce_only=True, position_ticket=7001, stop_loss=None, bid="1", ask="9",
                               heartbeat_recv_ms=None, entry_price=None))
    assert close.status == mt5.ACCEPTED and close.risk_reducing
    sent = venue.sent[-1]
    assert sent["reduce_only"] is True and sent["position_ticket"] == 7001 and sent["sl"] is None
    for action in ("HALT", "FLATTEN"):                                  # risk actions force reduce-only even without the flag
        res = r.submit(mt5_order(symbol="US30", side="BUY", lots="3.333", reduce_only=False, risk_action=action, position_ticket=9,
                                 leg=action))
        assert res.status == mt5.ACCEPTED and venue.sent[-1]["reduce_only"] is True and venue.sent[-1]["risk_action"] == action
    assert r.submit(mt5_order()).status == mt5.REJECTED                 # while an opening stays blocked


def test_mt5_reduction_without_position_ticket_is_malformed(tmp_path):
    venue = FakeVenue()
    r = mt5_rail(tmp_path, venue)
    for ticket in (None, 0, -5, True, "7001"):
        res = r.submit(mt5_order(side="SELL", reduce_only=True, position_ticket=ticket))
        assert res.status == mt5.REJECTED and res.reasons == ("REDUCE_NEEDS_POSITION_TICKET",), ticket
    assert venue.sent == []
    assert r.submit(mt5_order(side="SELL", lots="0.005", reduce_only=True, position_ticket=1)).status == mt5.NOTHING_TO_REDUCE
    assert r.submit(mt5_order(risk_action="PANIC")).reasons == ("RISK_ACTION_INVALID",)


def test_mt5_flatten_closes_every_position_and_holds_flat(tmp_path):
    venue = FakeVenue()
    r = mt5_rail(tmp_path, venue, armed=False, proof=False)
    out = r.flatten([mt5.Mt5Position("XAUUSD", "BUY", "0.30", 11), mt5.Mt5Position("EURUSD", "SELL", "1.50", 12)], cycle=CYCLE)
    assert [x.status for x in out] == [mt5.ACCEPTED, mt5.ACCEPTED]
    assert [(s["side"], s["position_ticket"], s["volume"]) for s in venue.sent] == [("SELL", 11, D("0.30")), ("BUY", 12, D("1.50"))]
    assert all(s["risk_action"] == "FLATTEN" and s["reduce_only"] for s in venue.sent)
    assert r.halted()
    r2 = mt5_rail(tmp_path, venue, name="other.json")
    r2.flatten([], cycle=CYCLE)
    assert "HALTED" in r2.submit(mt5_order()).reasons


def test_mt5_cloid_comment_and_magic_are_deterministic(tmp_path):
    a, b = mt5_rail(tmp_path, name="a.json"), mt5_rail(tmp_path, name="b.json")
    o = mt5_order()
    assert a.cloid(o) == b.cloid(o)
    assert a.cloid(o) != a.cloid(mt5_order(cycle="2027-01-15T09"))
    assert a.cloid(o) != a.cloid(mt5_order(reduce_only=True))
    assert a.cloid(o) != mt5_rail(tmp_path, account_tag="icm2", name="c.json").cloid(o)
    assert len(a.cloid(o)) == 24 and len(a.cloid(o)) <= 31 and a.cloid(o).isalnum()
    assert mt5.magic_for("gold_trend") == mt5.magic_for("gold_trend") != mt5.magic_for("fx_carry")
    assert all(1 <= mt5.magic_for(s) < 2 ** 31 for s in ("a", "b", "gold_trend", ""))
    res = mt5_rail(tmp_path, FakeVenue(), name="d.json").submit(o)
    assert res.payload["comment"] == res.cloid == a.cloid(o) and res.payload["magic"] == mt5.magic_for("apex")


def test_mt5_lookup_first_never_resends_even_after_restart(tmp_path):
    venue = FakeVenue()
    r = mt5_rail(tmp_path, venue)
    first = r.submit(mt5_order())
    assert first.status == mt5.ACCEPTED
    assert venue.calls == [("lookup", first.cloid), ("send", first.cloid)]   # lookup FIRST
    again = r.submit(mt5_order())
    assert again.status == mt5.DUPLICATE and again.cloid == first.cloid
    restarted = mt5_rail(tmp_path, venue)                               # same journal, new process
    assert restarted.submit(mt5_order()).status == mt5.DUPLICATE
    assert len(venue.sent) == 1
    events = [x["event"] for x in r.journal.records()]
    assert events == ["INTENT", "ACK", "DUPLICATE", "DUPLICATE"]       # the intent is journalled BEFORE the send


def test_mt5_crash_between_intent_and_ack_waits_then_resends_only_if_venue_has_nothing(tmp_path):
    clock = Clock()
    venue = FakeVenue()
    r = mt5_rail(tmp_path, venue, clock=clock)
    fresh = lambda **kw: mt5_order(heartbeat_recv_ms=clock.t, **kw)    # noqa: E731 - the bridge keeps beating meanwhile
    venue.send_error = TimeoutError("bridge timed out")
    res = r.submit(fresh())
    assert res.status == mt5.SEND_UNKNOWN and res.reasons == ("SEND_RAISED_TimeoutError",)
    venue.send_error = None
    clock.t += 5_000
    assert r.submit(fresh()).reasons == ("SEND_UNRESOLVED_WAIT",)      # a late order may still show at the bridge
    assert venue.sent == []
    clock.t += 30_000
    assert r.submit(fresh()).status == mt5.ACCEPTED and len(venue.sent) == 1
    # Same crash, but the order DID reach the bridge: the lookup finds it and nothing is resent.
    venue2 = FakeVenue()
    r2 = mt5_rail(tmp_path, venue2, clock=clock, name="two.json")
    venue2.send_error = ConnectionResetError()
    lost = r2.submit(fresh())
    venue2.send_error = None
    venue2.book[lost.cloid] = {"status": "filled"}
    clock.t += 60_000
    assert r2.submit(fresh()).status == mt5.DUPLICATE and venue2.sent == []


def test_mt5_payload_change_under_the_same_cloid_is_refused(tmp_path):
    clock = Clock()
    venue = FakeVenue()
    r = mt5_rail(tmp_path, venue, clock=clock)
    venue.send_error = TimeoutError()
    r.submit(mt5_order(lots="0.10"))
    venue.send_error = None
    clock.t += 60_000
    assert r.submit(mt5_order(lots="0.20", heartbeat_recv_ms=clock.t)).reasons == ("CLOID_PAYLOAD_MISMATCH",)
    assert r.submit(mt5_order(lots="0.10", entry_price="2650.20", stop_loss="2641", bid="2650.10", ask="2650.20",
                              heartbeat_recv_ms=clock.t)).status == mt5.ACCEPTED   # a fresh price for the same intent is fine


def test_mt5_lookup_unavailable_blocks_openings_not_reductions(tmp_path):
    venue = FakeVenue()
    venue.lookup_error = ConnectionError("bridge down")
    r = mt5_rail(tmp_path, venue)
    assert r.submit(mt5_order()).reasons == ("LOOKUP_UNAVAILABLE",)
    assert venue.sent == []
    assert r.submit(mt5_order(side="SELL", reduce_only=True, position_ticket=5)).status == mt5.ACCEPTED


def test_mt5_acked_order_missing_at_venue_needs_reconciliation(tmp_path):
    venue = FakeVenue(remember=False)
    r = mt5_rail(tmp_path, venue)
    assert r.submit(mt5_order()).status == mt5.ACCEPTED
    assert r.submit(mt5_order()).reasons == ("RECONCILE_REQUIRED",)
    assert len(venue.sent) == 1


def test_mt5_venue_refusal_lets_the_same_cloid_try_again(tmp_path):
    venue = FakeVenue(accept=False)
    r = mt5_rail(tmp_path, venue)
    first = r.submit(mt5_order())
    assert first.status == mt5.NOT_ACCEPTED and first.reasons == ("rejected_by_venue",)
    venue.accept = True
    second = r.submit(mt5_order())
    assert second.status == mt5.ACCEPTED and second.cloid == first.cloid and len(venue.sent) == 2


def test_mt5_tampered_journal_blocks_openings_but_never_reductions(tmp_path):
    venue = FakeVenue()
    r = mt5_rail(tmp_path, venue)
    assert r.submit(mt5_order()).status == mt5.ACCEPTED
    _tamper(r.journal.path, lambda rs: rs[0]["data"]["payload"].__setitem__("volume", "9.99"))
    res = r.submit(mt5_order(cycle="2027-01-15T09"))
    assert res.status == mt5.REJECTED and res.reasons == ("JOURNAL_TAMPERED",)
    close = r.submit(mt5_order(side="SELL", reduce_only=True, position_ticket=77))
    assert close.status == mt5.ACCEPTED and venue.sent[-1]["reduce_only"] is True
    assert len(venue.sent) == 2


def test_mt5_acks_are_journalled_without_secrets(tmp_path):
    r = mt5_rail(tmp_path, FakeVenue())
    res = r.submit(mt5_order())
    assert SECRET not in r.journal.path.read_text(encoding="utf-8")
    assert SECRET not in json.dumps(res.venue)
    assert r.journal.verify() == (True, "ok")


# ------------------------------------------------------------------------------------------------ Deribit options
def test_deribit_instrument_names_and_validation():
    assert drb.instrument_name(PUT_90K) == "BTC-26MAR27-90000-P"
    assert drb.instrument_name(drb.OptionLeg("ETH", date(2027, 1, 5), 4000, "C")) == "ETH-5JAN27-4000-C"
    for bad in (drb.OptionLeg("BTC", EXPIRY, "90000.5", "P"), drb.OptionLeg("BTC", EXPIRY, "0", "P"),
                drb.OptionLeg("BTC", EXPIRY, "90000", "X"), drb.OptionLeg("btc", EXPIRY, "90000", "P"),
                drb.OptionLeg("BTC", "2027-03-26", "90000", "P"), drb.OptionLeg("BTC", EXPIRY, 90000.0, "P")):
        with pytest.raises(drb.RailInputError):
            drb.instrument_name(bad)
    assert drb.expiry_ms(EXPIRY) % 86_400_000 == 8 * 3_600_000          # 08:00 UTC


def test_deribit_disarmed_by_default_and_proof_gated(tmp_path):
    venue = FakeVenue()
    assert {"NOT_ARMED", "PROOF_GATE_NOT_PASSED"} <= set(drb_rail(tmp_path, venue, armed=False, proof=False).submit(drb_order()).reasons)
    assert drb_rail(tmp_path, venue, proof=False, name="b.json").submit(drb_order()).reasons == ("PROOF_GATE_NOT_PASSED",)
    assert venue.sent == []
    r = drb.DeribitOptionsRail(tmp_path / "c.json", env={drb.FLAG_ENV: "1"}, proof_gate_passed=True, now_ms=Clock())
    assert r.submit(drb_order()).status == drb.NOT_ACCEPTED           # default transport: a no-op


def test_deribit_buys_otm_put_tail_hedge_when_armed_and_proven(tmp_path):
    venue = FakeVenue()
    r = drb_rail(tmp_path, venue)
    res = r.submit(drb_order(amount="0.57", limit_price="0.01009"))
    assert res.status == drb.ACCEPTED, res.reasons
    sent = venue.sent[0]
    assert sent["method"] == "private/buy" and sent["instrument_name"] == "BTC-26MAR27-85000-P"
    assert sent["amount"] == D("0.5") and sent["price"] == D("0.0100")          # amount and price both rounded DOWN
    assert sent["label"] == sent["cloid"] == res.cloid and len(res.cloid) == 32 and sent["reduce_only"] is False
    assert r.submit(drb_order(amount="0.57", limit_price="0.01009")).status == drb.DUPLICATE
    assert len(venue.sent) == 1


def test_deribit_naked_short_is_hard_blocked_even_armed_and_proven(tmp_path):
    venue = FakeVenue()
    r = drb_rail(tmp_path, venue)
    for kw in ({}, {"wing": PUT_85K}, {"defined_risk_wing_id": "apxwing"}, {"wing": PUT_85K, "defined_risk_wing_id": "bad id!"}):
        res = r.submit(drb_order(PUT_90K, "SELL", **kw))
        assert res.status == drb.REJECTED and "NAKED_SHORT_BLOCKED" in res.reasons, kw
    res = r.submit(drb_order(PUT_90K, "SELL", wing=PUT_85K, defined_risk_wing_id="apxnotatvenue"))
    assert res.reasons == ("NAKED_SHORT_BLOCKED", "WING_NOT_HELD")
    assert venue.sent == []
    assert drb.DeribitOptionsRail(tmp_path / "default.json").max_structure_loss_usd == D("1000")


def test_deribit_short_wing_must_be_protective_and_matching(tmp_path):
    r = drb_rail(tmp_path, FakeVenue())
    cases = {
        "WING_NOT_PROTECTIVE": dict(leg=PUT_85K, wing=PUT_90K),                                          # put wing ABOVE the short
        "WING_NOT_PROTECTIVE ": dict(leg=drb.OptionLeg("BTC", EXPIRY, "120000", "C"), wing=drb.OptionLeg("BTC", EXPIRY, "110000", "C")),
        "WING_MISMATCH": dict(leg=PUT_90K, wing=drb.OptionLeg("BTC", date(2027, 6, 25), "85000", "P")),  # calendar: not defined risk
        "WING_MISMATCH ": dict(leg=PUT_90K, wing=drb.OptionLeg("BTC", EXPIRY, "85000", "C")),
        "WING_MISMATCH  ": dict(leg=PUT_90K, wing=drb.OptionLeg("ETH", EXPIRY, "85000", "P")),
    }
    for want, kw in cases.items():
        res = r.submit(drb_order(kw["leg"], "SELL", wing=kw["wing"], defined_risk_wing_id="apxw"))
        assert res.reasons[0] == "NAKED_SHORT_BLOCKED" and want.strip() in res.reasons, (want, res.reasons)


def test_deribit_short_needs_its_wing_filled_at_the_venue_and_unpledged(tmp_path):
    venue = FakeVenue()
    r = drb_rail(tmp_path, venue)
    wing_name = drb.instrument_name(PUT_85K)
    short = dict(wing=PUT_85K, defined_risk_wing_id="apxwing1", limit_price="0.0200", mark_price="0.0200")
    venue.book["apxwing1"] = {"instrument_name": wing_name, "direction": "buy", "filled_amount": "0.3"}
    assert r.submit(drb_order(PUT_90K, "SELL", **short)).reasons == ("NAKED_SHORT_BLOCKED", "WING_UNDERSIZED")   # partial fill
    venue.book["apxwing1"] = {"instrument_name": wing_name, "direction": "sell", "filled_amount": "1"}
    assert r.submit(drb_order(PUT_90K, "SELL", **short)).reasons == ("NAKED_SHORT_BLOCKED", "WING_NOT_HELD")     # a short wing
    venue.book["apxwing1"] = {"instrument_name": "BTC-26MAR27-80000-P", "direction": "buy", "filled_amount": "1"}
    assert r.submit(drb_order(PUT_90K, "SELL", **short)).reasons == ("NAKED_SHORT_BLOCKED", "WING_NOT_HELD")     # another strike
    venue.book["apxwing1"] = {"instrument_name": wing_name, "direction": "buy", "filled_amount": 1.0}
    assert r.submit(drb_order(PUT_90K, "SELL", **short)).reasons == ("NAKED_SHORT_BLOCKED", "WING_RECORD_INVALID")
    venue.lookup_error = ConnectionError()
    assert r.submit(drb_order(PUT_90K, "SELL", **short)).reasons == ("NAKED_SHORT_BLOCKED", "WING_LOOKUP_UNAVAILABLE")
    venue.lookup_error = None
    venue.book["apxwing1"] = {"instrument_name": wing_name, "direction": "buy", "filled_amount": "0.7"}
    first = r.submit(drb_order(PUT_90K, "SELL", **short))
    assert first.status == drb.ACCEPTED, first.reasons
    assert venue.sent[-1]["wing_id"] == "apxwing1" and venue.sent[-1]["method"] == "private/sell"
    # The same 0.7 wing cannot cover a second 0.5 short (0.5 already pledged): no double counting.
    second = r.submit(drb_order(PUT_90K, "SELL", cycle="2027-01-15T09", **short))
    assert second.reasons == ("NAKED_SHORT_BLOCKED", "WING_UNDERSIZED")
    assert r.pledged("apxwing1") == D("0.5")


def test_deribit_structure_worst_loss_must_fit_the_cap(tmp_path):
    venue = FakeVenue()
    venue.book["apxw"] = {"instrument_name": "BTC-26MAR27-80000-P", "direction": "buy", "filled_amount": "5"}
    r = drb_rail(tmp_path, venue)
    wide = drb.OptionLeg("BTC", EXPIRY, "80000", "P")
    res = r.submit(drb_order(PUT_90K, "SELL", wing=wide, defined_risk_wing_id="apxw", limit_price="0.02", mark_price="0.02"))
    assert res.reasons == ("STRUCTURE_LOSS_ABOVE_CAP",)                 # 10,000 x 0.5 + fees = $5,030 > $3,000
    roomy = drb_rail(tmp_path, venue, max_structure_loss_usd="6000", name="roomy.json")
    res = roomy.submit(drb_order(PUT_90K, "SELL", wing=wide, defined_risk_wing_id="apxw", limit_price="0.02", mark_price="0.02"))
    assert res.status == drb.ACCEPTED


def test_deribit_vertical_buys_the_wing_first_and_prechecks_the_short(tmp_path):
    venue = FakeVenue()
    r = drb_rail(tmp_path, venue)
    wing = drb_order(PUT_85K, "BUY", amount="0.5", limit_price="0.0100", mark_price="0.0100")
    short = drb_order(PUT_90K, "SELL", amount="0.5", limit_price="0.0200", mark_price="0.0200", wing=PUT_85K,
                      defined_risk_wing_id=r.cloid(wing))
    w, s = r.submit_vertical(wing, short)
    assert (w.status, s.status) == (drb.ACCEPTED, drb.ACCEPTED), (w.reasons, s.reasons)
    assert [x["side"] for x in venue.sent] == ["BUY", "SELL"] and venue.sent[1]["wing_id"] == w.cloid
    # A short that would fail its cap is caught BEFORE any wing is bought.
    venue2 = FakeVenue()
    r2 = drb_rail(tmp_path, venue2, max_structure_loss_usd="100", name="tight.json")
    short2 = drb_order(PUT_90K, "SELL", limit_price="0.0200", mark_price="0.0200", wing=PUT_85K, defined_risk_wing_id=r2.cloid(wing))
    w2, s2 = r2.submit_vertical(wing, short2)
    assert w2.status == s2.status == drb.REJECTED and "STRUCTURE_LOSS_ABOVE_CAP" in s2.reasons and venue2.sent == []
    # Legs that do not link (wrong wing id, or the wing smaller than the short) never send.
    unlinked = drb_order(PUT_90K, "SELL", limit_price="0.0200", mark_price="0.0200", wing=PUT_85K, defined_risk_wing_id="apxother")
    assert r2.submit_vertical(wing, unlinked)[1].reasons == ("VERTICAL_WING_NOT_LINKED",)
    big = drb_order(PUT_90K, "SELL", amount="1", limit_price="0.0200", mark_price="0.0200", wing=PUT_85K,
                    defined_risk_wing_id=r2.cloid(wing))
    assert r2.submit_vertical(wing, big)[1].reasons == ("WING_UNDERSIZED",)
    assert venue2.sent == []


def test_deribit_stale_mark_bad_iv_and_fat_fingers_fail_closed(tmp_path):
    clock = Clock()
    r = drb_rail(tmp_path, FakeVenue(), clock=clock)
    assert r.submit(drb_order(quote_recv_ms=NOW - 3_001)).reasons == ("QUOTE_STALE",)
    assert r.submit(drb_order(quote_recv_ms=None)).reasons == ("QUOTE_TIME_MISSING",)
    assert r.submit(drb_order(quote_recv_ms=NOW + 2_000)).reasons == ("QUOTE_CLOCK",)
    assert r.submit(drb_order(mark_iv="0")).reasons == ("IV_INVALID",)
    assert r.submit(drb_order(mark_iv="7.5")).reasons == ("IV_INVALID",)
    assert r.submit(drb_order(mark_iv=0.6)).reasons == ("MARK_IV_INVALID",)
    assert r.submit(drb_order(mark_price=None)).reasons == ("MARK_PRICE_MISSING",)
    assert r.submit(drb_order(limit_price="0.0200", amount="0.1")).reasons == ("LIMIT_THROUGH_MARK",)
    assert r.submit(drb_order(amount="5", limit_price="0.0110", mark_price="0.0100")).reasons == ("PREMIUM_ABOVE_CAP",)
    assert r.submit(drb_order(amount="0.05")).reasons == ("BELOW_MIN_AMOUNT",)
    assert r.submit(drb_order(amount="6")).reasons[0] == "ABOVE_MAX_AMOUNT"
    assert r.submit(drb_order(drb.OptionLeg("SOL", EXPIRY, "300", "P"))).reasons == ("CURRENCY_NOT_ALLOWLISTED",)
    clock.t = drb.expiry_ms(EXPIRY) - 1_000                            # an hour-or-less to expiry, and expired
    assert "EXPIRY_TOO_NEAR" in r.submit(drb_order(quote_recv_ms=clock.t)).reasons
    clock.t = drb.expiry_ms(EXPIRY) + 1
    assert "EXPIRY_TOO_NEAR" in r.submit(drb_order(quote_recv_ms=clock.t)).reasons
    clock.t = NOW
    far = drb.OptionLeg("BTC", date(2028, 12, 29), "85000", "P")
    assert r.submit(drb_order(far)).reasons == ("EXPIRY_TOO_FAR",)


def test_deribit_reduce_only_closes_bypass_every_gate_and_the_short_block(tmp_path):
    venue = FakeVenue()
    halt = tmp_path / "HALT"
    halt.write_text("x")
    r = drb_rail(tmp_path, venue, armed=False, proof=False, halt_file=halt)
    close_long = r.submit(drb_order(PUT_85K, "SELL", reduce_only=True, limit_price="0.01004", mark_price=None, mark_iv=None,
                                    quote_recv_ms=None, underlying_price_usd=None))
    assert close_long.status == drb.ACCEPTED and close_long.risk_reducing
    assert venue.sent[-1]["reduce_only"] is True and venue.sent[-1]["price"] == D("0.0100")      # SELL moved DOWN toward a fill
    cover = r.submit(drb_order(PUT_90K, "BUY", risk_action="FLATTEN", limit_price=None, mark_price=None, quote_recv_ms=None))
    assert cover.status == drb.ACCEPTED and venue.sent[-1]["type"] == "market" and venue.sent[-1]["reduce_only"] is True
    halt_close = r.submit(drb_order(PUT_90K, "BUY", risk_action="HALT", limit_price="0.01001", tag="h"))
    assert halt_close.status == drb.ACCEPTED and venue.sent[-1]["price"] == D("0.0105")         # BUY moved UP onto 0.0005 tick (>= 0.005)
    assert r.submit(drb_order(PUT_85K, "SELL", reduce_only=True, limit_price="-1", tag="neg")).reasons == ("LIMIT_PRICE_NOT_POSITIVE",)
    assert r.submit(drb_order(PUT_85K, "SELL", reduce_only=True, amount="0.04", tag="dust")).status == drb.NOTHING_TO_REDUCE
    assert r.submit(drb_order()).status == drb.REJECTED                 # openings stay blocked


def test_deribit_flatten_buys_shorts_back_first_and_never_uncovers_a_short(tmp_path):
    venue = FakeVenue()
    r = drb_rail(tmp_path, venue, armed=False, proof=False)
    eth_long = drb.OptionPosition(drb.OptionLeg("ETH", EXPIRY, "3000", "P"), "BUY", "2")
    book = [drb.OptionPosition(PUT_85K, "BUY", "0.5"), eth_long, drb.OptionPosition(PUT_90K, "SELL", "0.5")]
    out = r.flatten(book, cycle=CYCLE)
    assert [x.status for x in out] == [drb.ACCEPTED] * 3
    assert [(s["instrument_name"], s["side"]) for s in venue.sent] == [
        ("BTC-26MAR27-90000-P", "BUY"), ("BTC-26MAR27-85000-P", "SELL"), ("ETH-26MAR27-3000-P", "SELL")]   # the short goes first
    assert all(s["reduce_only"] and s["risk_action"] == "FLATTEN" and s["type"] == "market" for s in venue.sent)
    assert r.halted() and r.submit(drb_order()).status == drb.REJECTED
    # The short's buy-back is refused: its BTC put wing stays on (DEFERRED); the unrelated ETH long still closes.
    venue2 = FakeVenue(accept=False)
    r2 = drb_rail(tmp_path, venue2, armed=False, proof=False, name="two.json")
    out2 = r2.flatten(book, cycle=CYCLE)
    assert [x.status for x in out2] == [drb.NOT_ACCEPTED, drb.DEFERRED, drb.NOT_ACCEPTED]
    assert out2[1].reasons == ("SHORT_STILL_OPEN_WING_KEPT",)
    assert [s["instrument_name"] for s in venue2.sent] == ["BTC-26MAR27-90000-P", "ETH-26MAR27-3000-P"]


def test_deribit_tampered_journal_blocks_openings_and_short_pledges(tmp_path):
    venue = FakeVenue()
    r = drb_rail(tmp_path, venue)
    assert r.submit(drb_order()).status == drb.ACCEPTED
    _tamper(r.journal.path, lambda rs: rs.pop(0))
    assert r.submit(drb_order(cycle="2027-01-15T09")).reasons == ("JOURNAL_TAMPERED",)
    venue.book["apxw"] = {"instrument_name": drb.instrument_name(PUT_85K), "direction": "buy", "filled_amount": "5"}
    short = r.submit(drb_order(PUT_90K, "SELL", wing=PUT_85K, defined_risk_wing_id="apxw", limit_price="0.02", mark_price="0.02"))
    assert short.reasons == ("JOURNAL_TAMPERED",)                       # pledges cannot be counted: the short is refused
    assert r.submit(drb_order(PUT_85K, "SELL", reduce_only=True)).status == drb.ACCEPTED


# ------------------------------------------------------------------------------------------------ Polymarket / Kalshi
def test_prediction_disarmed_by_default_and_proof_gated(tmp_path):
    venue = FakeVenue()
    res = pm_rail(tmp_path, venue, armed=False, proof=False).submit(pm_order())
    assert {"NOT_ARMED", "PROOF_GATE_NOT_PASSED"} <= set(res.reasons)
    assert pm_rail(tmp_path, venue, proof=False, name="b.json").submit(pm_order()).reasons == ("PROOF_GATE_NOT_PASSED",)
    assert venue.sent == []
    assert pm_rail(tmp_path, venue, name="c.json").submit(pm_order()).status == pm.ACCEPTED


def test_prediction_venue_allowlist(tmp_path):
    r = pm_rail(tmp_path, FakeVenue())
    for venue in ("betfair", "Polymarket", "", None):
        assert "VENUE_NOT_ALLOWLISTED" in r.submit(pm_order(venue=venue)).reasons
    with pytest.raises(ValueError):
        pm.PredictionMarketsRail(tmp_path / "x.json", venues={"betfair": pm.DEFAULT_VENUES["kalshi"]})
    only_kalshi = pm_rail(tmp_path, FakeVenue(), venues={"kalshi": pm.DEFAULT_VENUES["kalshi"]}, name="k.json")
    assert "VENUE_NOT_ALLOWLISTED" in only_kalshi.submit(pm_order()).reasons


def test_prediction_strict_binary_price_and_probability_bounds(tmp_path):
    r = pm_rail(tmp_path, FakeVenue())
    for px in ("0", "0.00", "0.009", "0.995", "1", "1.00", "-0.4"):
        assert "LIMIT_PRICE_OUT_OF_BOUNDS" in r.submit(pm_order(limit_price=px)).reasons, px
        assert "LIMIT_PRICE_OUT_OF_BOUNDS" in r.submit(pm_order(side="SELL", reduce_only=True, limit_price=px)).reasons, px
    assert "LIMIT_PRICE_INVALID" in r.submit(pm_order(limit_price=0.4)).reasons
    for q in ("0", "1", "1.2", "-0.1"):
        assert "MODEL_PROB_OUT_OF_BOUNDS" in r.submit(pm_order(model_prob=q)).reasons, q
    assert "MODEL_PROB_MISSING" in r.submit(pm_order(model_prob=None)).reasons
    assert r.submit(pm_order(limit_price="0.01", tag="lo")).status == pm.ACCEPTED                   # both bounds are inclusive
    assert r.submit(pm_order(limit_price="0.99", model_prob="0.9999", tag="hi")).reasons == ("EDGE_BELOW_MIN",)  # <= 101 bp
    low_bar = pm_rail(tmp_path, FakeVenue(), min_edge_bp="50", name="low.json")
    assert low_bar.submit(pm_order(limit_price="0.99", model_prob="0.9999", tag="hi", shares="10")).status == pm.ACCEPTED


def test_prediction_uncalibrated_model_is_refused_whatever_the_edge(tmp_path):
    venue = FakeVenue()
    r = pm_rail(tmp_path, venue)
    for flag in (False, None, "true", 1):
        res = r.submit(pm_order(brier_ece_calibrated=flag, model_prob="0.95"))
        assert res.reasons == ("MODEL_NOT_CALIBRATED",), flag
    assert venue.sent == []


def test_prediction_net_edge_is_after_venue_fees(tmp_path):
    r = pm_rail(tmp_path, FakeVenue())
    # Polymarket (no fee): (0.515 - 0.50) / 0.50 = 300 bp > 250 bp.
    ok = r.submit(pm_order(limit_price="0.50", model_prob="0.515"))
    assert ok.status == pm.ACCEPTED and ok.payload["audit"]["net_edge_bp"] == D("300.00")
    # Exactly at the bar is not enough (strictly greater).
    assert r.submit(pm_order(limit_price="0.50", model_prob="0.5125", tag="b")).reasons == ("EDGE_BELOW_MIN",)
    # Kalshi: the same 300 bp gross loses 0.0175 a contract to fees -> -50 bp net.
    k = r.submit(pm_order(venue="kalshi", market_id="KXHIGHNY-27JAN16-B45", limit_price="0.50", model_prob="0.515"))
    assert k.reasons == ("EDGE_BELOW_MIN",) and k.payload["audit"]["fee_usd"] == D("1.75")
    assert pm.kalshi_fee(D("0.40"), D("10")) == D("0.17")             # 0.168 rounded UP to the cent
    assert pm.kalshi_fee(D("0.01"), D("1")) == D("0.01")


def test_prediction_per_market_loss_cap_and_expiry_buffer(tmp_path):
    r = pm_rail(tmp_path, FakeVenue())
    assert r.submit(pm_order(market_exposure_usd="460.01")).reasons == ("MARKET_LOSS_CAP",)       # 460.01 + 40 > 500
    assert r.submit(pm_order(market_exposure_usd="460", tag="a")).status == pm.ACCEPTED
    assert r.submit(pm_order(market_exposure_usd=None, tag="b")).reasons == ("MARKET_EXPOSURE_MISSING",)
    assert r.submit(pm_order(market_exposure_usd="-1", tag="c")).reasons == ("MARKET_EXPOSURE_INVALID",)
    assert r.submit(pm_order(time_to_expiry_s=3_599, tag="d")).reasons == ("EXPIRY_TOO_NEAR",)
    assert r.submit(pm_order(time_to_expiry_s=None, tag="e")).reasons == ("TIME_TO_EXPIRY_MISSING",)
    assert r.submit(pm_order(time_to_expiry_s=3_600, tag="f")).status == pm.ACCEPTED
    assert r.submit(pm_order(side="SELL", tag="g")).reasons == ("OPEN_SELL_NOT_SUPPORTED",)       # buy the other outcome instead


def test_prediction_sizes_and_prices_round_against_risk(tmp_path):
    venue = FakeVenue()
    r = pm_rail(tmp_path, venue)
    res = r.submit(pm_order(venue="kalshi", market_id="KXRAIN-27JAN16", shares="10.9", limit_price="0.405", model_prob="0.60"))
    assert res.status == pm.ACCEPTED
    sent = venue.sent[-1]
    assert sent["size"] == D("10") and sent["count"] == 10 and sent["price"] == D("0.40") and sent["price_cents"] == 40
    assert sent["client_order_id"] == res.cloid
    poly = r.submit(pm_order(shares="12.349", limit_price="0.409", tag="p"))
    assert venue.sent[-1]["size"] == D("12.34") and venue.sent[-1]["price"] == D("0.40")
    assert venue.sent[-1]["salt"] == pm.PredictionMarketsRail.salt(poly.cloid)
    assert r.submit(pm_order(venue="kalshi", market_id="KXRAIN-27JAN16", shares="0.9", tag="q")).reasons == ("BELOW_MIN_SIZE",)


def test_prediction_reductions_bypass_every_entry_gate(tmp_path):
    venue = FakeVenue()
    r = pm_rail(tmp_path, venue, armed=False, proof=False)
    r.halt()
    res = r.submit(pm_order(side="SELL", reduce_only=True, limit_price="0.555", brier_ece_calibrated=False, model_prob=None,
                            time_to_expiry_s=5, market_exposure_usd=None))
    assert res.status == pm.ACCEPTED and res.risk_reducing
    assert venue.sent[-1]["price"] == D("0.55") and venue.sent[-1]["reduce_only"] is True           # SELL moved DOWN toward a fill
    for action in ("HALT", "FLATTEN"):                                  # risk actions force reduce-only even without the flag
        out = r.submit(pm_order(venue="kalshi", market_id="KXRAIN-27JAN16", side="SELL", risk_action=action, tag=action,
                                brier_ece_calibrated=False))
        assert out.status == pm.ACCEPTED and venue.sent[-1]["reduce_only"] is True and venue.sent[-1]["risk_action"] == action
    assert r.submit(pm_order(side="SELL", reduce_only=True, shares="0.001", tag="dust")).status == pm.NOTHING_TO_REDUCE
    assert r.submit(pm_order()).status == pm.REJECTED


def test_prediction_flatten_sells_everything_and_holds_flat(tmp_path):
    venue = FakeVenue()
    r = pm_rail(tmp_path, venue, armed=False, proof=False)
    out = r.flatten([pm.BinaryPosition("polymarket", "nyc-high-temp-2027-01-16-45f", "YES", "100", "0.333"),
                     pm.BinaryPosition("kalshi", "KXRAIN-27JAN16", "NO", "7", "0.61")], cycle=CYCLE)
    assert [x.status for x in out] == [pm.ACCEPTED, pm.ACCEPTED]
    assert [(s["side"], s["price"], s["reduce_only"], s["risk_action"]) for s in venue.sent] == [
        ("SELL", D("0.33"), True, "FLATTEN"), ("SELL", D("0.61"), True, "FLATTEN")]
    assert r.halted() and "HALTED" in r.submit(pm_order()).reasons
    assert r.flatten([pm.BinaryPosition("kalshi", "KXRAIN-27JAN16", "NO", "7", "1.5")], cycle="c2")[0].reasons \
        == ("LIMIT_PRICE_OUT_OF_BOUNDS",)                               # malformed: the one thing a reduction can fail on


def test_prediction_lookup_first_idempotency_and_tamper(tmp_path):
    venue = FakeVenue()
    r = pm_rail(tmp_path, venue)
    first = r.submit(pm_order())
    assert first.status == pm.ACCEPTED
    assert r.submit(pm_order()).status == pm.DUPLICATE
    assert pm_rail(tmp_path, venue).cloid(pm_order()) == first.cloid
    assert len(venue.sent) == 1
    _tamper(r.journal.path, lambda rs: rs[1]["data"].__setitem__("accepted", False))
    assert r.submit(pm_order(cycle="2027-01-15T09")).reasons == ("JOURNAL_TAMPERED",)
    assert r.submit(pm_order(side="SELL", reduce_only=True)).status == pm.ACCEPTED


# ------------------------------------------------------------------------------------------------ PR #453 review regressions
# One block per finding (P0-1 .. P2-5) of the external review of 37bc0c10. Each fails on 37bc0c10 and passes after the fix.
SHORT_90K = dict(limit_price="0.0200", mark_price="0.0200")


def test_p0_1_a_reduce_only_buy_is_never_a_wing(tmp_path):
    venue = FakeVenue()
    r = drb_rail(tmp_path, venue)
    back = r.submit(drb_order(PUT_85K, "BUY", reduce_only=True))         # a short's buy-back: filled, BUY, the wing's instrument
    assert back.status == drb.ACCEPTED
    short = drb_order(PUT_90K, "SELL", wing=PUT_85K, defined_risk_wing_id=back.cloid, **SHORT_90K)
    assert r.submit(short).reasons == ("NAKED_SHORT_BLOCKED", "WING_IS_A_REDUCTION")     # the venue says reduce-only
    venue.book[back.cloid].pop("reduce_only")
    assert r.submit(short).reasons == ("NAKED_SHORT_BLOCKED", "WING_IS_A_REDUCTION")     # the journal says so too
    assert [s["side"] for s in venue.sent] == ["BUY"]


def test_p0_1_b_wing_closes_and_the_live_position_shrink_the_cover(tmp_path):
    venue = FakeVenue()
    r = drb_rail(tmp_path, venue)
    wing = r.submit(drb_order(PUT_85K, "BUY", amount="1", limit_price="0.0090", mark_price="0.0090"))
    assert wing.status == drb.ACCEPTED
    assert r.submit(drb_order(PUT_85K, "SELL", amount="0.6", reduce_only=True)).status == drb.ACCEPTED   # 0.6 of the wing sold
    short = dict(wing=PUT_85K, defined_risk_wing_id=wing.cloid, **SHORT_90K)
    assert r.submit(drb_order(PUT_90K, "SELL", **short)).reasons == ("NAKED_SHORT_BLOCKED", "WING_UNDERSIZED")   # 0.5 > 1 - 0.6
    assert r.submit(drb_order(PUT_90K, "SELL", amount="0.4", tag="s4", **short)).status == drb.ACCEPTED
    # The venue's live position overrides the order record: the long was sold elsewhere.
    pv = PositionVenue({"net_long_amount": "0.3"})
    r2 = drb_rail(tmp_path, pv, name="pos.json")
    w2 = r2.submit(drb_order(PUT_85K, "BUY", amount="1", limit_price="0.0090", mark_price="0.0090"))
    short2 = drb_order(PUT_90K, "SELL", wing=PUT_85K, defined_risk_wing_id=w2.cloid, **SHORT_90K)
    assert r2.submit(short2).reasons == ("NAKED_SHORT_BLOCKED", "WING_POSITION_TOO_SMALL")
    pv.pos = {"net_long_amount": 0.9}
    assert r2.submit(short2).reasons == ("NAKED_SHORT_BLOCKED", "WING_POSITION_INVALID")
    pv.pos = None
    assert r2.submit(short2).reasons == ("NAKED_SHORT_BLOCKED", "WING_POSITION_INVALID")
    pv.position_error = ConnectionError("down")
    assert r2.submit(short2).reasons == ("NAKED_SHORT_BLOCKED", "WING_POSITION_UNAVAILABLE")
    pv.position_error, pv.pos = None, {"net_long_amount": "1"}
    assert r2.submit(short2).status == drb.ACCEPTED and pv.sent[-1]["side"] == "SELL"


def test_p0_1_c_a_short_found_at_the_venue_still_pledges_its_wing(tmp_path):
    venue = FakeVenue()
    r = drb_rail(tmp_path, venue)
    venue.book["apxwing1"] = {"instrument_name": drb.instrument_name(PUT_85K), "direction": "buy", "filled_amount": "0.7",
                              "status": "filled"}
    short = drb_order(PUT_90K, "SELL", wing=PUT_85K, defined_risk_wing_id="apxwing1", **SHORT_90K)
    venue.book[r.cloid(short)] = {"status": "open", "filled_amount": "0"}   # already working (sent under an earlier journal)
    dup = r.submit(short)
    assert dup.status == drb.DUPLICATE and venue.sent == []
    rec = [x for x in r.journal.records() if x["event"] == "DUPLICATE"][-1]
    assert rec["data"]["payload"]["wing_id"] == "apxwing1" and rec["data"]["payload"]["amount"] == "0.5"
    assert r.pledged("apxwing1") == D("0.5")
    again = r.submit(drb_order(PUT_90K, "SELL", cycle="2027-01-15T09", wing=PUT_85K, defined_risk_wing_id="apxwing1", **SHORT_90K))
    assert again.reasons == ("NAKED_SHORT_BLOCKED", "WING_UNDERSIZED")


def test_p0_2_a_datetime_expiry_still_links_a_short_to_its_wing(tmp_path):
    short_leg = drb.OptionLeg("BTC", datetime(2027, 3, 26, 8, 0, tzinfo=timezone.utc), "90000", "P")
    assert drb.structure_key(short_leg) == drb.structure_key(PUT_85K)
    venue = FakeVenue(accept=False)
    r = drb_rail(tmp_path, venue, armed=False, proof=False)
    out = r.flatten([drb.OptionPosition(PUT_85K, "BUY", "0.5"), drb.OptionPosition(short_leg, "SELL", "0.5")], cycle=CYCLE)
    assert [x.status for x in out] == [drb.NOT_ACCEPTED, drb.DEFERRED]
    assert [s["side"] for s in venue.sent] == ["BUY"]


def test_p0_2_b_a_partial_or_resting_buy_back_keeps_the_wing(tmp_path):
    venue = FakeVenue(fill=D("0.5"))                                     # the buy-back fills half and rests
    r = drb_rail(tmp_path, venue, armed=False, proof=False)
    book = [drb.OptionPosition(PUT_85K, "BUY", "0.5"), drb.OptionPosition(PUT_90K, "SELL", "0.5")]
    out = r.flatten(book, cycle=CYCLE)
    assert [x.status for x in out] == [drb.ACCEPTED, drb.DEFERRED]
    assert [s["side"] for s in venue.sent] == ["BUY"]
    venue.book[out[0].cloid].update(status="filled", filled_amount="0.5")     # the buy-back completes
    out2 = r.flatten(book, cycle=CYCLE)                                  # same cycle, same ids: the venue is asked first
    assert [x.status for x in out2] == [drb.DUPLICATE, drb.ACCEPTED]
    assert [s["side"] for s in venue.sent] == ["BUY", "SELL"]
    amt = {"amount": D("0.5")}
    assert not drb.closed_in_full(drb.ExecResult(drb.ACCEPTED, "c", payload=amt, venue={"accepted": True}))   # no fill reported
    assert not drb.closed_in_full(drb.ExecResult(drb.ACCEPTED, "c", payload=amt, venue={"status": "open", "filled_amount": "0.5"}))
    assert not drb.closed_in_full(drb.ExecResult(drb.DUPLICATE, "c", payload=amt, venue={"status": "cancelled", "filled_amount": "0.5"}))
    assert not drb.closed_in_full(drb.ExecResult(drb.SEND_UNKNOWN, "c", payload=amt))
    assert drb.closed_in_full(drb.ExecResult(drb.ACCEPTED, "c", payload=amt, venue={"status": "filled", "filled_amount": "0.5"}))
    assert drb.closed_in_full(drb.ExecResult(drb.NOTHING_TO_REDUCE))


@pytest.mark.parametrize("status", ["rejected", "cancelled", "CANCELED", "expired"])
def test_p0_2_c_a_dead_venue_record_is_not_a_duplicate(tmp_path, status):
    venue = FakeVenue()
    r = mt5_rail(tmp_path, venue)
    close = mt5_order(side="SELL", reduce_only=True, position_ticket=41)
    venue.book[r.cloid(close)] = {"status": status, "filled_amount": "0"}
    assert r.submit(close).status == mt5.ACCEPTED and len(venue.sent) == 1           # the dead close goes again
    first = r.submit(mt5_order())
    assert first.status == mt5.ACCEPTED
    venue.book[first.cloid] = {"status": status, "filled_amount": "0"}              # accepted, then died unfilled
    assert r.submit(mt5_order()).status == mt5.ACCEPTED and len(venue.sent) == 3     # not RECONCILE_REQUIRED, not DUPLICATE
    venue.book[first.cloid] = {"status": status, "filled_amount": "0.02"}           # it traded before it died
    assert r.submit(mt5_order()).status == mt5.DUPLICATE
    venue.book[first.cloid] = {"status": status}                                    # fill unknown: treated as live
    assert r.submit(mt5_order()).status == mt5.DUPLICATE and len(venue.sent) == 3
    assert any(x["event"] == "VENUE_DEAD" for x in r.journal.records())


@pytest.mark.parametrize("module", RAILS, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_p0_2_c_dead_record_rule_is_the_same_in_every_rail(module):
    assert module.venue_record_dead({"status": "Rejected", "filled_amount": "0"})
    assert module.venue_record_dead({"order_state": "cancelled", "filled_amount": 0})
    for live in ({"status": "filled", "filled_amount": "0"}, {"status": "open", "filled_amount": "0"},
                 {"status": "cancelled", "filled_amount": "0.1"}, {"status": "expired"}, {"status": "cancelled", "filled_amount": 0.0}):
        assert not module.venue_record_dead(live), live


def test_p0_3_a_reduce_only_buy_cannot_bypass_the_binary_gates(tmp_path):
    venue = FakeVenue()
    r = pm_rail(tmp_path, venue, armed=False, proof=False)
    r.halt()
    for i, kw in enumerate(({"reduce_only": True}, {"risk_action": "HALT"}, {"risk_action": "FLATTEN"})):
        res = r.submit(pm_order(side="BUY", brier_ece_calibrated=False, model_prob=None, time_to_expiry_s=1, market_exposure_usd=None,
                                tag=f"b{i}", **kw))
        assert res.status == pm.REJECTED and res.reasons == ("REDUCE_MUST_BE_SELL",), kw
    assert venue.sent == []
    assert r.submit(pm_order(side="SELL", reduce_only=True)).status == pm.ACCEPTED


def _run_threads(fn, n):
    threads = [threading.Thread(target=fn, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not any(t.is_alive() for t in threads)


def test_p0_4_concurrent_submits_send_once_and_keep_one_chain(tmp_path):
    venue = FakeVenue(delay_s=0.02)
    rails = [mt5_rail(tmp_path, venue), mt5_rail(tmp_path, venue)]      # two rail objects, ONE journal: they share its lock
    assert rails[0]._lock is rails[1]._lock is rails[0].journal.lock
    results: list = []
    _run_threads(lambda i: results.append(rails[i % 2].submit(mt5_order())), 8)
    assert len(venue.sent) == 1
    assert sorted(x.status for x in results) == sorted([mt5.ACCEPTED] + [mt5.DUPLICATE] * 7)
    assert rails[0].journal.verify() == (True, "ok") and len(rails[0].journal.records()) == 9


@pytest.mark.parametrize("module", RAILS, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_p0_4_journal_appends_from_many_threads_keep_one_chain(module, tmp_path):
    path = tmp_path / "j.json"
    journals = [module.HashChainJournal(path, "schema.v1") for _ in range(4)]

    def go(k):
        for i in range(8):
            journals[k].append("INTENT", f"c{k}-{i}", NOW, {"i": i})

    _run_threads(go, 4)
    assert journals[0].verify() == (True, "ok") and len(journals[0].records()) == 32


def test_p0_4_two_threads_cannot_pledge_one_wing_twice(tmp_path):
    venue = FakeVenue(delay_s=0.02)
    r = drb_rail(tmp_path, venue)
    venue.book["apxwing1"] = {"instrument_name": drb.instrument_name(PUT_85K), "direction": "buy", "filled_amount": "0.5",
                              "status": "filled"}
    shorts = [drb_order(PUT_90K, "SELL", cycle=f"c{i}", wing=PUT_85K, defined_risk_wing_id="apxwing1", **SHORT_90K) for i in range(4)]
    results: list = []
    _run_threads(lambda i: results.append(r.submit(shorts[i])), 4)
    assert sorted(x.status for x in results) == sorted([drb.ACCEPTED] + [drb.REJECTED] * 3)
    assert len(venue.sent) == 1 and r.pledged("apxwing1") == D("0.5")


def test_p1_1_closing_two_tickets_of_one_symbol_in_one_cycle_sends_both(tmp_path):
    venue = FakeVenue()
    r = mt5_rail(tmp_path, venue)
    a = r.submit(mt5_order(side="SELL", reduce_only=True, position_ticket=101))
    b = r.submit(mt5_order(side="SELL", reduce_only=True, position_ticket=102))
    assert (a.status, b.status) == (mt5.ACCEPTED, mt5.ACCEPTED) and a.cloid != b.cloid
    assert [s["position_ticket"] for s in venue.sent] == [101, 102]


@pytest.mark.parametrize("which", ["journal", "bak", "corrupt", "folder"])
@pytest.mark.parametrize("module", RAILS, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_p1_2_symlinked_journal_paths_are_refused(module, which, tmp_path, monkeypatch):
    path = tmp_path / "dir" / "j.json"
    j = module.HashChainJournal(path, "schema.v1")
    j.append("INTENT", "c0", NOW, {})
    target = {"journal": path, "bak": path.with_name("j.json.bak"), "corrupt": path.with_name("j.json.corrupt"),
              "folder": path.parent}[which]
    real = pathlib.Path.is_symlink
    monkeypatch.setattr(pathlib.Path, "is_symlink", lambda self: self == target or real(self))
    ok, why = j.verify()
    assert not ok and why.startswith("JOURNAL_TAMPERED") and "symlink" in why
    with pytest.raises(module.JournalTampered):
        j.append("INTENT", "c1", NOW, {})


def test_p1_2_symlinked_journal_blocks_openings_and_a_symlinked_halt_file_halts(tmp_path, monkeypatch):
    halt = tmp_path / "HALT"                                             # does not exist: a dangling symlink there must still halt
    real = pathlib.Path.is_symlink
    monkeypatch.setattr(pathlib.Path, "is_symlink", lambda self: self == halt or real(self))
    r = mt5_rail(tmp_path, FakeVenue(), halt_file=halt)
    assert r.halted() and "HALTED" in r.submit(mt5_order()).reasons
    monkeypatch.setattr(pathlib.Path, "is_symlink", real)
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text("{}")
    try:
        os.symlink(elsewhere, tmp_path / "linked.json")
    except (OSError, NotImplementedError):
        return                                                           # this PC refuses symlinks: the monkeypatched cases cover it
    linked = mt5_rail(tmp_path, FakeVenue(), name="linked.json")
    assert linked.submit(mt5_order()).reasons == ("JOURNAL_TAMPERED",)


@pytest.mark.parametrize("module", RAILS, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_p1_3_journal_behind_or_diverging_from_its_bak_is_tampered(module, tmp_path):
    path = tmp_path / "j.json"
    j = module.HashChainJournal(path, "schema.v1")
    for i in range(3):
        j.append("INTENT", f"c{i}", NOW, {"i": i})
    good = path.read_bytes()
    _tamper(path, lambda rs: rs.pop())                                   # newest record cut off: verifies alone, behind its .bak
    ok, why = j.verify()
    assert not ok and why.startswith("JOURNAL_TAMPERED") and "behind its .bak" in why
    forged = module.HashChainJournal(tmp_path / "forged.json", "schema.v1")
    for i in range(3):
        forged.append("INTENT", f"x{i}", NOW, {"i": i})
    path.write_bytes(forged.path.read_bytes())                           # a re-hashed history of its own: diverges from the .bak
    ok, why = j.verify()
    assert not ok and "diverges from its .bak" in why
    path.write_bytes(good)
    j.bak.write_bytes(b"{torn")
    ok, why = j.verify()
    assert not ok and why.startswith("JOURNAL_TAMPERED")
    j.bak.write_bytes(good)
    assert j.verify() == (True, "ok")


@pytest.mark.parametrize("module", RAILS, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_p1_4_numbers_too_large_or_too_fine_are_refused_not_raised(module):
    for bad in ("1e999999", "1E+25", "1e-25", "9" * 35, "0." + "1" * 35, D("1E+30")):
        with pytest.raises(module.RailInputError):
            module.dec(bad, "x")
    assert module.dec("1E+24", "x") == D("1E+24")
    with pytest.raises(module.RailInputError):
        module.floor_to_step(D("1"), D("0"))
    for fn in (module.floor_to_step, module.ceil_to_step):
        with pytest.raises(module.RailInputError):
            fn(D("1E+24"), D("1E-24"))


def test_p1_4_rails_turn_out_of_range_numbers_into_rejections(tmp_path):
    assert mt5_rail(tmp_path, FakeVenue()).submit(mt5_order(lots="1e999999")).reasons == ("LOTS_INVALID",)
    zero_step = mt5_rail(tmp_path, FakeVenue(), symbols={"XAUUSD": mt5.SymbolSpec("XAUUSD", D("0.01"), lot_step=D("0"))}, name="z.json")
    assert zero_step.submit(mt5_order()).reasons == ("NUMBER_OUT_OF_RANGE",)
    assert zero_step.submit(mt5_order(side="SELL", reduce_only=True, position_ticket=3)).reasons == ("NUMBER_OUT_OF_RANGE",)
    assert drb_rail(tmp_path, FakeVenue(), name="d.json").submit(drb_order(amount="1E+30")).reasons == ("AMOUNT_INVALID",)
    fine_tick = drb_rail(tmp_path, FakeVenue(), name="t.json",
                         currencies={"BTC": drb.CurrencySpec("BTC", D("0.1"), D("0.1"), D("5"), D("1E-24"))})
    assert fine_tick.submit(drb_order(limit_price="1E+20")).reasons == ("NUMBER_OUT_OF_RANGE",)
    assert pm_rail(tmp_path, FakeVenue(), name="p.json").submit(pm_order(shares="9" * 40)).reasons == ("SHARES_INVALID",)


def test_p2_1_a_halt_or_flatten_order_halts_its_rail(tmp_path):
    m = mt5_rail(tmp_path, FakeVenue())
    assert not m.halted()
    assert m.submit(mt5_order(side="SELL", risk_action="HALT", position_ticket=5)).status == mt5.ACCEPTED
    assert m.halted() and "HALTED" in m.submit(mt5_order(leg="after")).reasons
    d = drb_rail(tmp_path, FakeVenue(), name="d.json")
    assert d.submit(drb_order(PUT_85K, "SELL", risk_action="FLATTEN")).status == drb.ACCEPTED and d.halted()
    p = pm_rail(tmp_path, FakeVenue(), name="p.json")
    assert p.submit(pm_order(side="SELL", risk_action="HALT")).status == pm.ACCEPTED and p.halted()
    malformed = mt5_rail(tmp_path, FakeVenue(), name="m2.json")
    assert malformed.submit(mt5_order(risk_action="FLATTEN")).reasons == ("REDUCE_NEEDS_POSITION_TICKET",)
    assert malformed.halted()                                           # the order failed, the halt it asked for still holds
    plain = mt5_rail(tmp_path, FakeVenue(), name="m3.json")
    plain.submit(mt5_order(side="SELL", reduce_only=True, position_ticket=9))
    assert not plain.halted()                                           # a plain reduce-only close does not halt


SECRET_SPELLINGS = ("refresh_token", "Refresh-Token", "X-API-KEY", "x_api_key", "KALSHI-ACCESS-KEY", "KALSHI-ACCESS-SIGNATURE",
                    "POLY_PASSPHRASE", "Session Token", "Set-Cookie", "jwt", "id_jwt", "AccessKey", "api key")


@pytest.mark.parametrize("module", RAILS, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_p2_2_secret_header_spellings_are_dropped(module, tmp_path):
    for k in SECRET_SPELLINGS:
        assert module.secret_key(k), k
    for k in ("price", "amount", "cloid", "salt", "instrument_name", "status", "filled_amount", "market_id", "venue_order_id",
              "reduce_only", "audit", "net_edge_bp", "client_order_id"):
        assert not module.secret_key(k), k
    j = module.HashChainJournal(tmp_path / "j.json", "schema.v1")
    j.append("ACK", "c0", NOW, {**{k: SECRET for k in SECRET_SPELLINGS}, "ok": 1, "headers": {"X-API-KEY": SECRET}})
    assert SECRET not in (tmp_path / "j.json").read_text(encoding="utf-8")
    assert j.records()[0]["data"] == {"ok": 1, "headers": {}}


@pytest.mark.parametrize("module", RAILS, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_p2_3_one_rails_journal_cannot_pass_as_anothers(module, tmp_path):
    path = tmp_path / "j.json"
    a = module.HashChainJournal(path, "apex.live.a.journal.v1")
    a.append("INTENT", "c0", NOW, {})
    a.append("ACK", "c0", NOW, {"accepted": True})
    assert a.records()[0]["prev"] == "GENESIS:apex.live.a.journal.v1"
    for p in (path, a.bak):                                              # relabel both copies as rail B's
        doc = json.loads(p.read_text(encoding="utf-8"))
        doc["schema"] = "apex.live.b.journal.v1"
        p.write_text(json.dumps(doc), encoding="utf-8")
    ok, why = module.HashChainJournal(path, "apex.live.b.journal.v1").verify()
    assert not ok and "chain broken at record 0" in why


def test_p2_3_an_mt5_journal_copied_into_the_deribit_rail_is_refused(tmp_path):
    m = mt5_rail(tmp_path, FakeVenue(), name="m.json")
    assert m.submit(mt5_order()).status == mt5.ACCEPTED
    for src, dst in ((m.journal.path, tmp_path / "d.json"), (m.journal.bak, tmp_path / "d.json.bak")):
        doc = json.loads(src.read_text(encoding="utf-8"))
        doc["schema"] = drb.JOURNAL_SCHEMA
        dst.write_text(json.dumps(doc), encoding="utf-8")
    assert drb_rail(tmp_path, FakeVenue(), name="d.json").submit(drb_order()).reasons == ("JOURNAL_TAMPERED",)


def test_p2_4_take_profit_must_clear_the_live_quote(tmp_path):
    r = mt5_rail(tmp_path, FakeVenue())
    buy = r.submit(mt5_order(entry_price="2650.00", stop_loss="2640", take_profit="2650.05"))      # above entry, inside the ask
    assert buy.reasons == ("TAKE_PROFIT_INSIDE_SPREAD",)
    sell = r.submit(mt5_order(side="SELL", entry_price="2650.10", stop_loss="2660", take_profit="2650.05"))   # inside the bid
    assert sell.reasons == ("TAKE_PROFIT_INSIDE_SPREAD",)
    assert r.submit(mt5_order(take_profit="2650.11", leg="ok")).status == mt5.ACCEPTED


def test_p2_5_edge_is_on_capital_at_risk_and_the_salt_fits_52_bits(tmp_path):
    r = pm_rail(tmp_path, FakeVenue())
    k = r.submit(pm_order(venue="kalshi", market_id="KXRAIN-27JAN16", shares="10", limit_price="0.40", model_prob="0.60"))
    assert k.status == pm.ACCEPTED and k.payload["audit"]["net_edge_bp"] == D("4388.49")      # (6 - 4 - 0.17) / (4 + 0.17)
    # 254 bp on the price alone, 245 bp once the fee is counted as capital at risk: refused.
    tight = r.submit(pm_order(venue="kalshi", market_id="KXRAIN-27JAN16", shares="100", limit_price="0.50", model_prob="0.5302",
                              tag="t"))
    assert tight.reasons == ("EDGE_BELOW_MIN",) and tight.payload["audit"]["net_edge_bp"] == D("245.41")
    for i in range(300):
        c = r.cloid(pm_order(cycle=f"c{i}"))
        s = pm.PredictionMarketsRail.salt(c)
        assert 0 <= s < 2 ** 52 and s <= 2 ** 53 - 1 and s == int(c[3:16], 16)

"""Wave 51-2: IC Markets MT5 gold / FX, Deribit options and Polymarket / Kalshi live rails.

Rejection, reduction bypass, idempotency (lookup first), disarmed-by-default, proof gate, MT5 inverted SL / wide spread / stale bridge,
the Deribit naked-short hard block, binary price bounds and the calibration gate, and the hash-chained journal (tamper, power cut,
no secrets). Everything runs against an in-memory fake venue: no network, no real clock (a fixed PC-clock value in ms).
"""
from __future__ import annotations

import ast
import json
import random
from datetime import date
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
    """In-memory venue: remembers every accepted order by cloid (as a real venue's open orders + history would)."""

    def __init__(self, accept: bool = True, remember: bool = True) -> None:
        self.accept, self.remember = accept, remember
        self.book: dict = {}
        self.sent: list = []
        self.calls: list = []
        self.lookup_error: Exception | None = None
        self.send_error: Exception | None = None

    def lookup(self, cloid):
        self.calls.append(("lookup", cloid))
        if self.lookup_error is not None:
            raise self.lookup_error
        return self.book.get(cloid)

    def send(self, payload):
        self.calls.append(("send", payload["cloid"]))
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(dict(payload))
        if self.accept and self.remember:
            amount = payload.get("amount", payload.get("volume", payload.get("size")))
            self.book[payload["cloid"]] = {"status": "filled", "instrument_name": payload.get("instrument_name"),
                                           "direction": payload.get("side"), "filled_amount": str(amount)}
        return {"accepted": self.accept, "status": "filled" if self.accept else "rejected_by_venue",
                "api_secret": SECRET, "auth": {"bearer": SECRET}}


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
ALLOWED_IMPORTS = {"__future__", "hashlib", "json", "os", "re", "time", "dataclasses", "datetime", "decimal", "pathlib", "typing"}


@pytest.mark.parametrize("module", RAILS, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_modules_make_no_network_imports(module):
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    seen = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            seen.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                assert node.module == "fsutil" and node.level == 2, ast.unparse(node)   # only apex/fsutil.py, for durable writes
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
    assert j.verify() == (True, "ok") and j.head() == module.GENESIS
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
    assert halt_close.status == drb.ACCEPTED and venue.sent[-1]["price"] == D("0.0101")         # BUY moved UP toward a fill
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

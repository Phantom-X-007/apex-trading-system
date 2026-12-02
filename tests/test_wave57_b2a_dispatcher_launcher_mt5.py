"""Wave 57 Batch B2A (Lane B): P0 reduction immunity, atomic multi-leg preflight, MainnetFleetRuntime wiring,
zero-cap reduction admission, non-recursive reduce mismatch, CLI emergency-halt exit codes, and MT5 multi-deal VWAP.

Offline only: every socket call is blocked by an autouse guard; no real orders or credentials are touched.
"""
from __future__ import annotations

import json
import socket
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

import pytest

from apex.live import deribit_mt5_pred_transports as T
from apex.live import mainnet_fleet_wiring as W
from apex.live import mt5_ea_verifier as V
from apex.live import top_profit_live_dispatcher as Disp
from apex.live import universal_fleet_launcher as F
from tests import test_wave53_mainnet_wiring_and_micro_canary as w53_wire
from tests import test_wave53_mt5_ea_contract as w53_mt5
from tests import test_wave53_top_profit_live_dispatcher as w53_disp

ROOT = Path(__file__).resolve().parents[1]
CLOCK = lambda: datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)  # noqa: E731
NOW = w53_disp.NOW
ACCEPT = w53_disp.ACCEPT


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*_a, **_k):
        raise AssertionError("network access attempted in an offline wave-57 test")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    for flag in w53_wire.ALL_FLAGS:
        monkeypatch.delenv(flag, raising=False)


class RecordingRail:
    """Fake rail distinguishing reduce() vs submit() calls."""

    def __init__(self, *, with_reduce: bool = True, with_submit: bool = True):
        self.submitted = []
        self.reduced = []
        self.halts = []
        self.flattens = []
        if not with_reduce:
            self.reduce = None
        if not with_submit:
            self.submit = None

    def submit(self, order):
        self.submitted.append(order)
        return {"sent": True, "via": "submit"}

    def reduce(self, order):
        self.reduced.append(order)
        return {"sent": True, "via": "reduce"}

    def halt(self, reason):
        self.halts.append(reason)

    def flatten(self, reason):
        self.flattens.append(reason)


def _reduce_and_flatten_batch(include_open: bool = True, include_halt: bool = False):
    book = w53_disp.Book()
    sigs = []
    if include_halt:
        sigs.append({"action": "HALT", "strategy_id": "STACK_OMNI_ALL_PILLARS", "reason": "owner emergency"})
    sigs.append(
        w53_disp.reduce_sig(
            "STACK_OMNI_ALL_PILLARS",
            "red1",
            [{"leg": "r", "rail_id": Disp.RAIL_HL, "venue": "hyperliquid", "symbol": "BTC", "side": "SELL", "notional_usd": "400"}],
            action="REDUCE",
        )
    )
    sigs.append(
        w53_disp.reduce_sig(
            "STACK_OMNI_ALL_PILLARS",
            "flat1",
            [{"leg": "f", "rail_id": Disp.RAIL_HL, "venue": "hyperliquid", "symbol": "ETH", "side": "SELL", "notional_usd": "600"}],
            action="FLATTEN",
        )
    )
    if include_open:
        sigs.append(w53_disp.make_signal(Disp.CATALOG["STACK_OMNI_ALL_PILLARS"], 5, book, sid="open1"))
    return w53_disp.build(sigs, book)


# ===================================================================================================== Defect 1 (P0)
@pytest.mark.parametrize(
    "condition",
    [
        "halt_latched_and_file",
        "venue_cap_not_set",
        "master_not_armed",
        "venue_not_armed",
        "journal_chain_broken",
        "journal_write_failed",
    ],
)
def test_p0_1_dispatch_batch_allows_reduce_and_flatten_under_all_five_conditions(tmp_path, monkeypatch, condition):
    env = {F.MASTER_ARM_ENV: "1", **{F.venue_arm_env(r): "1" for r in F.VENUE_RAILS}}
    caps = {r: 100_000 for r in F.VENUE_RAILS}
    if condition == "venue_cap_not_set":
        caps = {}
    elif condition == "master_not_armed":
        env.pop(F.MASTER_ARM_ENV)
    elif condition == "venue_not_armed":
        env.pop(F.venue_arm_env(Disp.RAIL_HL))

    if condition == "journal_chain_broken":
        (tmp_path / F.JOURNAL_NAME).write_bytes(b'{"corrupt":true}\n')

    fl = F.UniversalFleetLauncher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, venue_caps_usd=caps, env=env, clock=CLOCK)
    rail = RecordingRail(with_reduce=True)
    fl.register_rail(Disp.RAIL_HL, rail)

    if condition == "halt_latched_and_file":
        fl.emergency_global_halt("pre-existing halt")
        assert fl.halted and (tmp_path / F.GLOBAL_HALT_NAME).exists()

    if condition == "journal_write_failed":
        monkeypatch.setattr(F, "write_durable", lambda *_a, **_k: (_ for _ in ()).throw(OSError(28, "No space left on device")))

    batch = _reduce_and_flatten_batch(include_open=True, include_halt=False)
    out = Disp.TopProfitLiveDispatcher().dispatch_batch(fl, batch, envelope_sink=ACCEPT)
    by_reduce = {d["reduce_only"]: [] for d in out["cycle"]["decisions"]}
    for d in out["cycle"]["decisions"]:
        by_reduce[d["reduce_only"]].append(d)

    assert len(by_reduce[True]) == 2
    assert all(d["status"] == "DISPATCHED" for d in by_reduce[True]), by_reduce[True]
    assert len(by_reduce[False]) == 1 and by_reduce[False][0]["status"] == "BLOCKED"
    assert len(rail.reduced) == 2 and rail.submitted == []
    assert {o["symbol"] for o in rail.reduced} == {"hyperliquid:BTC", "hyperliquid:ETH"}

    # Idempotency holds even when journal was broken or write_durable failed
    again = Disp.TopProfitLiveDispatcher().dispatch_batch(fl, batch, envelope_sink=ACCEPT)
    for d in again["cycle"]["decisions"]:
        if d["reduce_only"]:
            assert d["status"] == "BLOCKED" and "DUPLICATE_INTENT_ID_ALREADY_DISPATCHED" in d["live_block_reasons"]
    assert len(rail.reduced) == 2


def test_p0_1_same_batch_halt_plus_reduce_and_flatten_still_dispatches_reductions(tmp_path):
    env = {F.MASTER_ARM_ENV: "1", F.venue_arm_env(Disp.RAIL_HL): "1"}
    fl = F.UniversalFleetLauncher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, venue_caps_usd={Disp.RAIL_HL: 100_000}, env=env, clock=CLOCK)
    rail = RecordingRail(with_reduce=True)
    fl.register_rail(Disp.RAIL_HL, rail)

    batch = _reduce_and_flatten_batch(include_open=True, include_halt=True)
    out = Disp.TopProfitLiveDispatcher().dispatch_batch(fl, batch, envelope_sink=ACCEPT)
    assert len(out["halt_reports"]) == 1 and out["halt_reports"][0]["halt_latched"] is True
    assert fl.halted and (tmp_path / F.GLOBAL_HALT_NAME).exists()
    assert len(rail.halts) == 1 and len(rail.flattens) == 1
    assert len(rail.reduced) == 2 and rail.submitted == []
    reds = [d for d in out["cycle"]["decisions"] if d["reduce_only"]]
    opens = [d for d in out["cycle"]["decisions"] if not d["reduce_only"]]
    assert len(reds) == 2 and all(d["status"] == "DISPATCHED" for d in reds)
    assert len(opens) == 1 and opens[0]["status"] == "BLOCKED" and "HALT_LATCHED" in opens[0]["live_block_reasons"]


def test_p0_1_reduce_routing_fallback_and_only_hard_blocks_stop_reductions(tmp_path, monkeypatch):
    env = {}
    fl = F.UniversalFleetLauncher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, venue_caps_usd={}, env=env, clock=CLOCK)
    submit_only = RecordingRail(with_reduce=False, with_submit=True)
    reduce_only_handler = RecordingRail(with_reduce=True, with_submit=False)
    fl.register_rail(Disp.RAIL_HL, submit_only)
    fl.register_rail(Disp.RAIL_CEX, reduce_only_handler)

    i_hl = F.StrategyIntent("r-hl-1", Disp.RAIL_HL, "s", "BTC", "SELL", "50", False, reduce_only=True)
    i_cex_r = F.StrategyIntent("r-cex-1", Disp.RAIL_CEX, "s", "BTCUSDT", "SELL", "50", False, reduce_only=True)
    i_cex_o = F.StrategyIntent("o-cex-1", Disp.RAIL_CEX, "s", "BTCUSDT", "BUY", "50", True, reduce_only=False)
    i_missing = F.StrategyIntent("r-mt5-1", Disp.RAIL_MT5, "s", "XAUUSD", "SELL", "50", False, reduce_only=True)

    rep = fl.run_cycle([i_hl, i_cex_r, i_cex_o, i_missing])
    by_id = {d["intent_id"]: d for d in rep["decisions"]}
    assert by_id["r-hl-1"]["status"] == "DISPATCHED" and len(submit_only.submitted) == 1
    assert by_id["r-cex-1"]["status"] == "DISPATCHED" and len(reduce_only_handler.reduced) == 1
    assert by_id["o-cex-1"]["status"] == "BLOCKED" and "NO_RAIL_HANDLER" in by_id["o-cex-1"]["live_block_reasons"]
    assert by_id["r-mt5-1"]["status"] == "BLOCKED" and by_id["r-mt5-1"]["live_block_reasons"] == ["NO_RAIL_HANDLER"]

    monkeypatch.setattr(F, "LIVE_LOCKED_RAILS", {Disp.RAIL_HL: "TEST_LOCK"})
    locked_rep = fl.run_cycle([F.StrategyIntent("r-hl-2", Disp.RAIL_HL, "s", "BTC", "SELL", "50", False, reduce_only=True)])
    assert locked_rep["decisions"][0]["status"] == "BLOCKED"
    assert locked_rep["decisions"][0]["live_block_reasons"] == ["RAIL_LIVE_LOCKED:TEST_LOCK"]


def test_p0_1_dispatch_batch_accepts_mainnet_fleet_runtime(tmp_path):
    env = w53_wire.live_env()
    fx = w53_wire.wire(tmp_path, env, rails=(w53_wire.HL,))
    book = w53_disp.Book()
    opener = w53_disp.make_signal(Disp.CATALOG["STACK_OMNI_ALL_PILLARS"], 1, book, sid="op1")
    opener["legs"][0]["notional_usd"] = "20"
    red = w53_disp.reduce_sig(
        "STACK_OMNI_ALL_PILLARS",
        "red1",
        [{"leg": "r", "rail_id": Disp.RAIL_HL, "venue": "hyperliquid", "symbol": "xyz:TSLA", "side": "SELL", "notional_usd": "20"}],
    )
    batch = w53_disp.build([opener, red], book)

    # Without envelope_sink in LIVE_MAINNET_CANARY, openings are refused EXECUTION_ENVELOPE_UNBOUND, reductions still go
    out_unbound = Disp.TopProfitLiveDispatcher().dispatch_batch(fx.rt, batch, envelope_sink=None)
    assert [u["code"] for u in out_unbound["envelope_unbound_refused"]] == ["EXECUTION_ENVELOPE_UNBOUND"]
    assert len(out_unbound["cycle"]["decisions"]) == 1
    assert out_unbound["cycle"]["decisions"][0]["path"] == "REDUCE_ONLY"
    assert out_unbound["cycle"]["decisions"][0]["rail_outcome"] == "VENUE_ACCEPTED"

    # With envelope_sink bound, opening dispatches through MainnetFleetRuntime.run_cycle()
    fx2 = w53_wire.wire(tmp_path / "bound", w53_wire.live_env(), rails=(w53_wire.HL,))
    out_bound = Disp.TopProfitLiveDispatcher().dispatch_batch(fx2.rt, batch, envelope_sink=ACCEPT)
    assert out_bound["envelope_bound"] is True and out_bound["envelope_unbound_refused"] == []
    paths = {d["path"]: d["rail_outcome"] for d in out_bound["cycle"]["decisions"]}
    assert paths == {"REDUCE_ONLY": "VENUE_ACCEPTED", "LAUNCHER": "VENUE_ACCEPTED"}
    assert [o["r"] for o in fx2.hl.orders()] == [True, False]  # reduction sent before opening


# ===================================================================================================== Defect 2 (P0)
def test_p0_2_preflight_omits_2leg_delta_neutral_atomically_when_leg2_handler_halted(tmp_path):
    env = w53_wire.live_env()
    fx = w53_wire.wire(tmp_path, env, rails=(w53_wire.CEX, w53_wire.HL))
    fx.rt.handlers[w53_wire.HL].halt("hl leg down")

    batch = w53_disp.one("SPOT_PERP_BASIS_CARRY_DN", cap="20")
    assert [e.intent.rail_id for e in batch.executables] == [Disp.RAIL_CEX, Disp.RAIL_HL]

    out = Disp.TopProfitLiveDispatcher().dispatch_batch(fx.rt, batch, envelope_sink=ACCEPT)
    assert out["cycle"] is None
    assert len(out["omitted_groups"]) == 1
    om = out["omitted_groups"][0]
    assert om["strategy_id"] == "SPOT_PERP_BASIS_CARRY_DN"
    assert any(r.startswith("RAIL_HALTED:") for rs in om["reasons"].values() for r in rs)
    assert fx.cex.to("/api/v3/order", "POST") == []
    assert fx.hl.posts == []


def test_p0_2_preflight_accumulates_per_rail_canary_reservations_across_and_within_groups(tmp_path):
    # Case A: Single-leg HL opening takes the 1 canary slot on HL; following 2-leg CEX+HL pair must be omitted whole!
    policy = W.MicroCanaryPolicy(max_order_notional_usd=D("25"), max_session_notional_usd=D("100"), max_orders_per_rail=1)
    fx = w53_wire.wire(tmp_path / "cross", w53_wire.live_env(), policy=policy, rails=(w53_wire.CEX, w53_wire.HL))
    book = w53_disp.Book()
    s_hl = w53_disp.make_signal(Disp.CATALOG["HLP_WHALE_TWAP_FLOW"], 1, book, sid="a_first_hl")
    s_pair = w53_disp.make_signal(Disp.CATALOG["SPOT_PERP_BASIS_CARRY_DN"], 2, book, sid="z_pair")
    # Ensure s_hl sorts before s_pair in (priority, group_hash) by giving s_hl priority 1 (both are P1, control via intent_id order)
    batch = w53_disp.build([s_hl, s_pair], book, cap="20")
    hl_id = next(e.intent.intent_id for e in batch.executables if e.signal_id == "a_first_hl")
    pair_min_id = min(e.intent.intent_id for e in batch.executables if e.signal_id == "z_pair")
    # Pick a signal_id for s_hl whose group hash sorts strictly before s_pair so HL lone leg is admitted first
    k = 0
    while hl_id >= pair_min_id:
        k += 1
        s_hl["signal_id"] = f"a_first_{k}"
        batch = w53_disp.build([s_hl, s_pair], book, cap="20")
        hl_id = next(e.intent.intent_id for e in batch.executables if e.signal_id == s_hl["signal_id"])
        pair_min_id = min(e.intent.intent_id for e in batch.executables if e.signal_id == "z_pair")

    out = Disp.TopProfitLiveDispatcher().dispatch_batch(fx.rt, batch, envelope_sink=ACCEPT)
    assert len(fx.hl.posts) == 1
    assert fx.cex.to("/api/v3/order", "POST") == []  # CEX leg of the 2-leg pair NEVER leaked!
    assert len(out["omitted_groups"]) == 1
    assert out["omitted_groups"][0]["strategy_id"] == "SPOT_PERP_BASIS_CARRY_DN"
    assert any("CANARY_ORDER_COUNT_EXCEEDED" in rs for rs in out["omitted_groups"][0]["reasons"].values())

    # Case B: Single 4-leg Deribit straddle exceeds max_orders_per_rail=2 within the same group -> omitted whole!
    policy2 = W.MicroCanaryPolicy(max_order_notional_usd=D("25"), max_session_notional_usd=D("100"), max_orders_per_rail=2)
    fx2 = w53_wire.wire(tmp_path / "straddle", w53_wire.live_env(), policy=policy2, rails=(w53_wire.DRB,))
    straddle = w53_disp.one("BVOL_VRP_SHORT_STRADDLE_HEDGED", cap="20")
    assert len(straddle.executables) == 4
    out2 = Disp.TopProfitLiveDispatcher().dispatch_batch(fx2.rt, straddle, envelope_sink=ACCEPT)
    assert out2["cycle"] is None and fx2.drb.orders == []
    assert len(out2["omitted_groups"]) == 1
    assert any("CANARY_ORDER_COUNT_EXCEEDED" in rs for rs in out2["omitted_groups"][0]["reasons"].values())

    # Case C: PAPER_SHADOW MainnetFleetRuntime through dispatch_batch still evaluates 2-leg groups via spec_checks without sending
    fx_paper = w53_wire.wire(tmp_path / "paper", w53_wire.live_env(), mode=W.MODE_PAPER_SHADOW, rails=(w53_wire.CEX, w53_wire.HL))
    pair = w53_disp.one("SPOT_PERP_BASIS_CARRY_DN", cap="20")
    out_paper = Disp.TopProfitLiveDispatcher().dispatch_batch(fx_paper.rt, pair)
    assert out_paper["omitted_groups"] == [] and out_paper["cycle"]["mode"] == W.MODE_PAPER_SHADOW
    assert len(out_paper["cycle"]["spec_checks"]) == 2
    assert fx_paper.hl.posts == [] and fx_paper.cex.to("/api/v3/order", "POST") == []

    # Case D: Custom 1-arg opening_refusals and raising opening_refusals both fail closed atomically
    env = {F.MASTER_ARM_ENV: "1", F.venue_arm_env(Disp.RAIL_CEX): "1", F.venue_arm_env(Disp.RAIL_HL): "1"}
    fl_custom = F.UniversalFleetLauncher(tmp_path / "custom", mode=F.MODE_LIVE_OWNER_ARMED,
                                         venue_caps_usd={Disp.RAIL_CEX: 1000, Disp.RAIL_HL: 1000}, env=env, clock=CLOCK)

    class OneArgRefuser(RecordingRail):
        def opening_refusals(self, notional):
            return ["CUSTOM_REFUSED"]

    class BoomRefuser(RecordingRail):
        def opening_refusals(self, notional, *, reserved_orders=0, reserved_notional=D(0)):
            raise RuntimeError("telemetry broken")

    cex_ok = RecordingRail()
    fl_custom.register_rail(Disp.RAIL_CEX, cex_ok)
    fl_custom.register_rail(Disp.RAIL_HL, OneArgRefuser())
    out_c1 = Disp.TopProfitLiveDispatcher().dispatch_batch(fl_custom, pair, envelope_sink=ACCEPT)
    assert out_c1["cycle"] is None and cex_ok.submitted == []
    assert any("CUSTOM_REFUSED" in rs for rs in out_c1["omitted_groups"][0]["reasons"].values())

    fl_custom.register_rail(Disp.RAIL_HL, BoomRefuser())
    out_c2 = Disp.TopProfitLiveDispatcher().dispatch_batch(fl_custom, pair, envelope_sink=ACCEPT)
    assert out_c2["cycle"] is None and cex_ok.submitted == []
    assert any("HANDLER_PREFLIGHT_ERROR:RuntimeError" in rs for rs in out_c2["omitted_groups"][0]["reasons"].values())


# ===================================================================================================== Defect 3 (P1)
@pytest.mark.parametrize("hl_answer,expect_raises", [
    (w53_wire.hl_ok({"error": "Order could not immediately match."}), False),
    (TimeoutError("venue timeout"), True),
])
def test_p1_3_handler_submit_reduce_only_mismatch_never_recursively_flattens(tmp_path, hl_answer, expect_raises):
    fx = w53_wire.wire(tmp_path, w53_wire.live_env(), hl_answers=[hl_answer], rails=(w53_wire.HL,))
    h = fx.rt.handlers[w53_wire.HL]
    red_order = W._order_of(w53_wire.intent(w53_wire.HL, 0, side="SELL", reduce_only=True))

    if expect_raises:
        with pytest.raises(W.SendUnconfirmed):
            h.submit(red_order)
    else:
        rec = h.submit(red_order)
        assert rec["path"] == "REDUCE_ONLY" and rec["rail_outcome"] == W.OUTCOME_REJECTED

    assert h.halted is True
    assert h.outcomes[red_order["intent_id"]]["path"] == "REDUCE_ONLY"
    assert h.last_flatten is None
    assert fx.unwind_calls == []
    assert len(fx.hl.posts) == 1  # only the single reduction attempt; no recursive flatten unwind!


# ===================================================================================================== Defect 4 (P1)
@pytest.mark.parametrize("bad_cap,expect_code", [(0, "NON_POSITIVE_VALUE"), ("0", "NON_POSITIVE_VALUE"), ("50.01", "CANARY_CAP_TOO_HIGH")])
def test_p1_4_zero_or_invalid_canary_cap_still_emits_halt_reduce_and_flatten(bad_cap, expect_code):
    book = w53_disp.Book()
    sigs = [
        {"action": "HALT", "strategy_id": "STACK_OMNI_ALL_PILLARS", "reason": "zero cap drill"},
        w53_disp.reduce_sig(
            "STACK_OMNI_ALL_PILLARS",
            "r0",
            [{"leg": "r", "rail_id": Disp.RAIL_HL, "venue": "hyperliquid", "symbol": "BTC", "side": "SELL", "notional_usd": "300"}],
            action="REDUCE",
        ),
        w53_disp.reduce_sig(
            "STACK_OMNI_ALL_PILLARS",
            "f0",
            [{"leg": "f", "rail_id": Disp.RAIL_HL, "venue": "hyperliquid", "symbol": "ETH", "side": "SELL", "notional_usd": "500"}],
            action="FLATTEN",
        ),
        w53_disp.make_signal(Disp.CATALOG["STACK_OMNI_ALL_PILLARS"], 3, book, sid="o0"),
    ]
    batch = Disp.TopProfitLiveDispatcher().build_executable_batch(sigs, book.state(), micro_canary_cap_usd=bad_cap, now_ms=NOW)
    assert len(batch.halt_requests) == 1 and batch.halt_requests[0]["action"] == "HALT"
    assert [e.signal_id for e in batch.executables] == ["f0", "r0"]
    assert all(e.intent.reduce_only for e in batch.executables)
    assert len(batch.rejections) == 1 and batch.rejections[0]["signal_id"] == "o0" and batch.rejections[0]["code"] == expect_code


# ===================================================================================================== Defect 5
def test_defect_5_helper_carry_exec_venue_adapters_rejected_and_mt5_unlocked():
    assert "carry_exec.venue_adapters" not in Disp.CATALOG
    book = w53_disp.Book()
    sig = w53_disp.base("carry_exec.venue_adapters", "h1", [w53_disp.leg(book, Disp.RAIL_HL, "hyperliquid", "BTC", "BUY", tag="a")])
    assert w53_disp.code(w53_disp.build([sig], book)) == "UNKNOWN_STRATEGY"
    assert Disp.coverage_inventory()["live_locked_rails"] == {}


# ===================================================================================================== Defect 6 (LOW)
def test_low_6_cli_emergency_halt_exits_2_when_unwired_or_flatten_failed_and_0_when_reduced(tmp_path, capsys, monkeypatch):
    # Case 1: standalone unwired CLI -> exit 2 + NO RAIL FLATTENED + positions_reduced=False
    rc = W.main(["--emergency-halt", "unwired drill", "--state-dir", str(tmp_path / "unwired")])
    cap = capsys.readouterr()
    doc = json.loads(cap.out)
    assert rc == 2
    assert doc["emergency_halt"]["positions_reduced"] is False
    assert "NO RAIL FLATTENED" in doc["emergency_halt"]["flatten_warning"]
    assert "NO RAIL FLATTENED" in cap.err

    # Case 2 & 3: build both runtimes before monkeypatching W.MainnetFleetRuntime
    fx_fail = w53_wire.wire(tmp_path / "no_unwind", w53_wire.live_env(), unwind=False, rails=(w53_wire.HL,))
    fx_ok = w53_wire.wire(tmp_path / "ok", w53_wire.live_env(), unwind=True, rails=(w53_wire.HL,))

    # Case 2: wired runtime with missing unwinder (HANDLER_ERROR) -> exit 2
    monkeypatch.setattr(W, "MainnetFleetRuntime", lambda *_a, **_k: fx_fail.rt)
    rc2 = W.main(["--emergency-halt", "no unwinder", "--state-dir", str(tmp_path / "no_unwind")])
    cap2 = capsys.readouterr()
    doc2 = json.loads(cap2.out)
    assert rc2 == 2 and doc2["emergency_halt"]["positions_reduced"] is False
    assert "NO RAIL FLATTENED" in doc2["emergency_halt"]["flatten_warning"]

    # Case 3: wired runtime where every wired rail flattens DISPATCHED -> exit 0 + positions_reduced=True
    monkeypatch.setattr(W, "MainnetFleetRuntime", lambda *_a, **_k: fx_ok.rt)
    rc3 = W.main(["--emergency-halt", "clean drill", "--state-dir", str(tmp_path / "ok")])
    cap3 = capsys.readouterr()
    doc3 = json.loads(cap3.out)
    assert rc3 == 0 and doc3["emergency_halt"]["positions_reduced"] is True
    assert cap3.err == ""


def test_low_6_mt5_default_payload_notional_with_contract_size():
    # Payload-provided contract_size on USD-quoted XAUUSD: 0.01 * 100 * 2500 = 2500.00
    n = W._default_payload_notional(
        w53_wire.MT5,
        {"symbol": "XAUUSD", "volume": D("0.01"), "contract_size": D("100"), "price": D("2500")},
    )
    assert n == D("2500.00")
    # Spec-provided contract_size
    spec = SimpleNamespace(contract_size=D("100000"))
    n2 = W._default_payload_notional(
        w53_wire.MT5,
        {"symbol": "EURUSD", "volume": D("0.01"), "price": D("1.08")},
        spec=spec,
    )
    assert n2 == D("1080.00")
    # Non-USD-quoted pair (USDJPY) fails closed (None -> requires owner USD estimator)
    assert W._default_payload_notional(
        w53_wire.MT5,
        {"symbol": "USDJPY", "volume": D("0.01"), "contract_size": D("100000"), "price": D("150")},
    ) is None
    # Missing contract_size or price returns None
    assert W._default_payload_notional(w53_wire.MT5, {"symbol": "XAUUSD", "volume": D("0.01")}) is None


# ===================================================================================================== Defect 7 (P2)
def test_p2_7_mt5_multi_deal_partial_fills_compute_vwap(tmp_path):
    desk = w53_mt5.Desk(tmp_path, armed=True)
    cl = w53_mt5.cloid("vwap-order")
    desk.s.history_orders.append(V.SimOrder(880_001, "XAUUSD", cl, 530001, "FILLED", "BUY", D("1.00"), D("0")))
    desk.s.deals += [
        V.SimDeal(880_010, 880_001, 880_001, "XAUUSD", "BUY", D("0.90"), D("2500.00"), cl, 530001),
        V.SimDeal(880_011, 880_001, 880_001, "XAUUSD", "BUY", D("0.10"), D("2600.00"), cl, 530001),
        # Unrelated later SL close on another order with rewritten comment must NEVER enter VWAP
        V.SimDeal(880_012, 880_099, 880_001, "XAUUSD", "SELL", D("1.00"), D("2400.00"), cl + "[sl 2400]", 530001),
    ]
    desk.signed(cl)
    desk.cycle()
    ack = desk.ack(cl)
    assert ack["status"] == "filled"
    assert ack["volume_filled"] == "1"
    assert ack["price"] == "2510.00"  # (0.90*2500 + 0.10*2600) / 1.00 = 2510.00, NOT 2600.00!

    # Verifier enforces VWAP formula in ApexLiveBridgeEA.mq5
    ea_src = (ROOT / "apex" / "live" / "mt5_ea" / "ApexLiveBridgeEA.mq5").read_text(encoding="ascii")
    assert V.verify_mql5_ea_source(ea_src)["ok"] is True
    broken = ea_src.replace("ack.price = notional / vol;", "ack.price = deal_px;", 1)
    assert "find_by_comment_order_exact" in V.verify_mql5_ea_source(broken)["failed"]


# ===================================================================================================== Defect 8 (P2)
def test_p2_8_mt5_readme_require_real_default_and_terminal_ack_runbook():
    text = (ROOT / "apex" / "live" / "mt5_ea" / "README.md").read_text(encoding="utf-8")
    assert "defaults to `require_real_account=True`" in text
    assert "ships demo-only" not in text
    assert 'res["filled_amount"]' in text and 'res["position_ticket"]' in text
    assert '("queued", "in_flight", "placed", "unknown")' in text


# ===================================================================================================== PR #475 review regressions
def test_review_p0_1_preflight_two_stage_fixed_point_and_cross_process_refresh(tmp_path):
    # (a) Stage 1 (MainnetFleetRuntime opening_refusals) runs BEFORE Stage 2 (launcher proof gate):
    #     Single-leg HL opening with proof_gate_passed=False consumes HL's 1 canary slot in Stage 1,
    #     so a following 2-leg CEX+HL pair MUST be omitted atomically before CEX leg is sent!
    policy = W.MicroCanaryPolicy(max_order_notional_usd=D("25"), max_session_notional_usd=D("100"), max_orders_per_rail=1)
    fx = w53_wire.wire(tmp_path / "stage_order", w53_wire.live_env(), policy=policy, rails=(w53_wire.CEX, w53_wire.HL))
    book = w53_disp.Book()
    s_hl = w53_disp.make_signal(Disp.CATALOG["HLP_WHALE_TWAP_FLOW"], 1, book, sid="u_hl_0")
    s_hl["proof_gate_passed"] = False
    s_pair = w53_disp.make_signal(Disp.CATALOG["SPOT_PERP_BASIS_CARRY_DN"], 2, book, sid="u_pair")
    batch = w53_disp.build([s_hl, s_pair], book, cap="20")
    hl_id = next(e.intent.intent_id for e in batch.executables if e.signal_id == s_hl["signal_id"])
    pair_hl_id = next(e.intent.intent_id for e in batch.executables if e.signal_id == "u_pair" and e.intent.rail_id == Disp.RAIL_HL)
    k = 0
    while hl_id >= pair_hl_id:
        k += 1
        s_hl["signal_id"] = f"u_hl_{k}"
        batch = w53_disp.build([s_hl, s_pair], book, cap="20")
        hl_id = next(e.intent.intent_id for e in batch.executables if e.signal_id == s_hl["signal_id"])
        pair_hl_id = next(e.intent.intent_id for e in batch.executables if e.signal_id == "u_pair" and e.intent.rail_id == Disp.RAIL_HL)

    out = Disp.TopProfitLiveDispatcher().dispatch_batch(fx.rt, batch, envelope_sink=ACCEPT)
    assert fx.cex.to("/api/v3/order", "POST") == []  # CEX leg never leaked!
    assert fx.hl.posts == []                         # lone HL leg blocked at Stage 2 PROOF_GATE_NOT_PASSED
    assert [g["strategy_id"] for g in out["omitted_groups"]] == ["SPOT_PERP_BASIS_CARRY_DN"]
    assert any("CANARY_ORDER_COUNT_EXCEEDED" in rs for rs in out["omitted_groups"][0]["reasons"].values())

    # (b) Cross-process journal refresh in _preflight prevents splitting a 2-leg pair when another process already sent leg 2
    env = {F.MASTER_ARM_ENV: "1", F.venue_arm_env(Disp.RAIL_CEX): "1", F.venue_arm_env(Disp.RAIL_HL): "1"}
    shared = tmp_path / "shared_state"
    fl_a = F.UniversalFleetLauncher(shared, mode=F.MODE_LIVE_OWNER_ARMED,
                                    venue_caps_usd={Disp.RAIL_CEX: 1000, Disp.RAIL_HL: 1000}, env=env, clock=CLOCK)
    fl_b = F.UniversalFleetLauncher(shared, mode=F.MODE_LIVE_OWNER_ARMED,
                                    venue_caps_usd={Disp.RAIL_CEX: 1000, Disp.RAIL_HL: 1000}, env=env, clock=CLOCK)
    r_cex_a, r_hl_a = RecordingRail(), RecordingRail()
    r_cex_b, r_hl_b = RecordingRail(), RecordingRail()
    fl_a.register_rail(Disp.RAIL_CEX, r_cex_a)
    fl_a.register_rail(Disp.RAIL_HL, r_hl_a)
    fl_b.register_rail(Disp.RAIL_CEX, r_cex_b)
    fl_b.register_rail(Disp.RAIL_HL, r_hl_b)

    pair = w53_disp.one("SPOT_PERP_BASIS_CARRY_DN", cap="20")
    hl_leg = next(e.intent for e in pair.executables if e.intent.rail_id == Disp.RAIL_HL)
    assert fl_a.run_cycle([hl_leg])["decisions"][0]["status"] == "DISPATCHED"

    out_b = Disp.TopProfitLiveDispatcher().dispatch_batch(fl_b, pair, envelope_sink=ACCEPT)
    assert out_b["cycle"] is None and r_cex_b.submitted == [] and r_hl_b.submitted == []
    assert any("DUPLICATE_INTENT_ID_ALREADY_DISPATCHED" in rs for rs in out_b["omitted_groups"][0]["reasons"].values())

    # (c) Fixed-point convergence: Pair 1 drops (HL unwired), freeing CEX's 1 canary slot for Pair 2
    policy_fp = W.MicroCanaryPolicy(max_order_notional_usd=D("25"), max_session_notional_usd=D("100"), max_orders_per_rail=1)
    fx_fp = w53_wire.wire(tmp_path / "fixed_pt", w53_wire.live_env(), policy=policy_fp, rails=(w53_wire.CEX, w53_wire.HL))
    book_fp = w53_disp.Book()
    # Pair 1 uses CEX + HL where HL fails Stage 2 (VENUE_NOT_ARMED on HL? No, both use HL; use CEX+MT5 vs CEX+HL!)
    # Better: Pair 1 is SPOT_PERP_BASIS_CARRY_DN with proof_gate_passed=False (passes Stage 1 CEX+HL, fails Stage 2),
    #         Pair 2 is XARB_DELTA_NEUTRAL with proof_gate_passed=True!
    #         Without fixed-point re-simulation, Pair 1 would eat CEX & HL slots in Stage 1 and wrongly drop Pair 2!
    p1 = w53_disp.make_signal(Disp.CATALOG["SPOT_PERP_BASIS_CARRY_DN"], 11, book_fp, sid="fp_bad")
    p1["proof_gate_passed"] = False
    p2 = w53_disp.make_signal(Disp.CATALOG["XARB_DELTA_NEUTRAL"], 12, book_fp, sid="fp_good")
    batch_fp = w53_disp.build([p1, p2], book_fp, cap="20")
    out_fp = Disp.TopProfitLiveDispatcher().dispatch_batch(fx_fp.rt, batch_fp, envelope_sink=ACCEPT)
    assert [g["strategy_id"] for g in out_fp["omitted_groups"]] == ["SPOT_PERP_BASIS_CARRY_DN"]
    assert len(fx_fp.cex.to("/api/v3/order", "POST")) == 1 and len(fx_fp.hl.posts) == 1


def test_review_p0_2_torn_journal_tail_never_double_executes_reduction(tmp_path, monkeypatch):
    state = tmp_path / "state"
    env = w53_wire.live_env()
    fl1 = F.UniversalFleetLauncher(state, mode=F.MODE_LIVE_OWNER_ARMED, venue_caps_usd={Disp.RAIL_HL: 1000}, env=env, clock=CLOCK)
    r1 = RecordingRail()
    fl1.register_rail(Disp.RAIL_HL, r1)
    red_old = w53_wire.intent(w53_wire.HL, 0, side="SELL", reduce_only=True, iid="red-before-crash")
    assert fl1.run_cycle([red_old])["decisions"][0]["status"] == "DISPATCHED"
    assert len(r1.reduced) == 1

    # Tear the tail of the journal (truncate final 5 bytes after complete LIVE_DISPATCH_INTENT prefix)
    jpath = state / F.JOURNAL_NAME
    jpath.write_bytes(jpath.read_bytes()[:-5])
    assert F.verify_fleet_journal(jpath)["reason"] == "TORN_OR_TRUNCATED_TAIL"

    # Restarted UniversalFleetLauncher MUST block red_old as duplicate, while allowing a fresh reduction once
    fl2 = F.UniversalFleetLauncher(state, mode=F.MODE_LIVE_OWNER_ARMED, venue_caps_usd={Disp.RAIL_HL: 1000}, env=env, clock=CLOCK)
    r2 = RecordingRail()
    fl2.register_rail(Disp.RAIL_HL, r2)
    assert fl2.journal.broken and fl2.journal.was_dispatched("red-before-crash")
    rep_dup = fl2.run_cycle([red_old])
    assert rep_dup["decisions"][0]["status"] == "BLOCKED"
    assert "DUPLICATE_INTENT_ID_ALREADY_DISPATCHED" in rep_dup["decisions"][0]["live_block_reasons"]
    assert r2.reduced == []

    # Restarted MainnetFleetRuntime on the SAME torn journal MUST also block red_old, allow fresh once, and respect LIVE_LOCKED_RAILS
    fx_rt = w53_wire.wire(tmp_path, env, rails=(w53_wire.HL,))  # uses tmp_path / "state"!
    assert fx_rt.rt.launcher.journal.broken and fx_rt.rt.launcher.journal.was_dispatched("red-before-crash")
    rep_rt_dup = fx_rt.rt.run_cycle([red_old])
    assert rep_rt_dup["decisions"][0]["status"] == "BLOCKED"
    assert rep_rt_dup["decisions"][0]["live_block_reasons"] == ["DUPLICATE_INTENT_ID_ALREADY_DISPATCHED"]
    assert fx_rt.hl.posts == []

    red_fresh = w53_wire.intent(w53_wire.HL, 1, side="SELL", reduce_only=True, iid="red-after-crash")
    rep_fresh = fx_rt.rt.run_cycle([red_fresh])
    assert rep_fresh["decisions"][0]["status"] == "DISPATCHED" and len(fx_rt.hl.posts) == 1
    rep_fresh_dup = fx_rt.rt.run_cycle([red_fresh])
    assert rep_fresh_dup["decisions"][0]["status"] == "BLOCKED"
    assert rep_fresh_dup["decisions"][0]["live_block_reasons"] == ["DUPLICATE_INTENT_ID_ALREADY_DISPATCHED"]
    assert len(fx_rt.hl.posts) == 1

    monkeypatch.setattr(F, "LIVE_LOCKED_RAILS", {w53_wire.HL: "LOCK_DRILL"})
    red_locked = w53_wire.intent(w53_wire.HL, 2, side="SELL", reduce_only=True, iid="red-locked")
    rep_locked = fx_rt.rt.run_cycle([red_locked])
    assert rep_locked["decisions"][0]["status"] == "BLOCKED"
    assert rep_locked["decisions"][0]["live_block_reasons"] == ["RAIL_LIVE_LOCKED:LOCK_DRILL"]


def test_review_p1_3_reduction_timeout_preserves_dispatch_error_unconfirmed_and_checks_order(tmp_path):
    # (a) MainnetFleetRuntime._reduce() preserves DISPATCH_ERROR_UNCONFIRMED on transport timeout
    fx = w53_wire.wire(tmp_path / "rt", w53_wire.live_env(), hl_answers=[TimeoutError("venue timeout")], rails=(w53_wire.HL,))
    d = fx.rt.run_cycle([w53_wire.intent(w53_wire.HL, 0, side="SELL", reduce_only=True)])["decisions"][0]
    assert d["path"] == "REDUCE_ONLY" and d["rail_outcome"] == W.OUTCOME_UNCONFIRMED
    assert d["status"] == "DISPATCH_ERROR_UNCONFIRMED"

    # (b) UniversalFleetLauncher._dispatch() routing to MainnetRailHandler.reduce() also preserves DISPATCH_ERROR_UNCONFIRMED
    fx2 = w53_wire.wire(tmp_path / "fl", w53_wire.live_env(), hl_answers=[TimeoutError("venue timeout")], rails=(w53_wire.HL,))
    rep = fx2.rt.launcher.run_cycle([w53_wire.intent(w53_wire.HL, 1, side="SELL", reduce_only=True)])
    assert rep["decisions"][0]["status"] == "DISPATCH_ERROR_UNCONFIRMED"
    assert rep["decisions"][0]["error"] == "SendUnconfirmed"

    # (c) MainnetRailHandler.reduce() guards _check_order just like submit() (returns BLOCKED, never raises MainnetWiringError)
    bad = fx2.rt.handlers[w53_wire.HL].reduce({"rail_id": w53_wire.HL, "reduce_only": True, "side": "SELL",
                                               "intent_id": "x", "client_id": "not-a-valid-cloid"})
    assert bad == {"sent": False, "rail_outcome": W.OUTCOME_BLOCKED, "detail": ["ORDER_INVALID"]}


def test_review_p1_4_emergency_global_halt_positions_reduced_is_strictly_honest(tmp_path):
    # (a) PAPER_SHADOW with wired rails -> positions_reduced MUST be False (nothing sent to venues)
    fx_paper = w53_wire.wire(tmp_path / "paper", w53_wire.live_env(), mode=W.MODE_PAPER_SHADOW, unwind=True, rails=(w53_wire.HL,))
    rep_paper = fx_paper.rt.emergency_global_halt("paper drill")
    assert rep_paper["positions_reduced"] is False and "NO RAIL FLATTENED" in rep_paper["flatten_warning"]

    # (b) LIVE_MAINNET_CANARY where unwind order is VENUE_REJECTED -> positions_reduced MUST be False
    rejected = w53_wire.hl_ok({"error": "Order could not immediately match."})
    fx_rej = w53_wire.wire(tmp_path / "rej", w53_wire.live_env(), hl_answers=[rejected], unwind=True, rails=(w53_wire.HL,))
    rep_rej = fx_rej.rt.emergency_global_halt("rejected unwind")
    assert rep_rej["rails"][w53_wire.HL]["flatten"] == "DISPATCHED"
    assert rep_rej["positions_reduced"] is False and "NO RAIL FLATTENED" in rep_rej["flatten_warning"]

    # (c) LIVE_MAINNET_CANARY where unwind provider raises -> flatten report has errors -> positions_reduced MUST be False
    def boom(_reason):
        raise RuntimeError("position lookup down")

    fx_err = w53_wire.wire(tmp_path / "err", w53_wire.live_env(), unwind_override=boom, rails=(w53_wire.HL,))
    rep_err = fx_err.rt.emergency_global_halt("provider raised")
    assert rep_err["flatten_reports"][w53_wire.HL]["errors"] == ["UNWIND_PROVIDER_RAISED:RuntimeError"]
    assert rep_err["positions_reduced"] is False

    # (d) LIVE_MAINNET_CANARY where every wired rail flattens with VENUE_ACCEPTED & no errors -> positions_reduced is True
    fx_ok = w53_wire.wire(tmp_path / "ok", w53_wire.live_env(), unwind=True, rails=(w53_wire.HL, w53_wire.MEV))
    rep_ok = fx_ok.rt.emergency_global_halt("clean live halt")
    assert rep_ok["positions_reduced"] is True and "flatten_warning" not in rep_ok


def test_review_p2_5_mt5_contract_size_precedence_and_all_priced_deal_guard(tmp_path):
    # (a) spec.contract_size mismatch raises CONTRACT_SIZE_MISMATCH; matching uses spec_cs; invalid symbols/zeroes return None
    spec = SimpleNamespace(contract_size=D("100"))
    with pytest.raises(W.MainnetWiringError) as exc:
        W._default_payload_notional(
            w53_wire.MT5,
            {"symbol": "XAUUSD", "volume": D("0.01"), "contract_size": D("10"), "price": D("2500")},
            spec=spec,
        )
    assert exc.value.code == "CONTRACT_SIZE_MISMATCH"
    assert W._default_payload_notional(
        w53_wire.MT5,
        {"symbol": "XAUUSD", "volume": D("0.01"), "contract_size": D("100"), "price": D("2500")},
        spec=spec,
    ) == D("2500.00")
    for bad_sym in ("USD", "USDUSD", "xauusd", "USDJPY", "EU"):
        assert W._default_payload_notional(
            w53_wire.MT5, {"symbol": bad_sym, "volume": D("0.01"), "contract_size": D("100"), "price": D("2500")}
        ) is None
    for zero_kw in ({"volume": D("0")}, {"contract_size": D("0")}, {"price": D("0")}):
        payload = {"symbol": "XAUUSD", "volume": D("0.01"), "contract_size": D("100"), "price": D("2500"), **zero_kw}
        assert W._default_payload_notional(w53_wire.MT5, payload) is None

    # (b) MT5 multi-deal order with one unpriced deal (price=0) refuses to emit depressed VWAP (ack.price stays None)
    desk = w53_mt5.Desk(tmp_path, armed=True)
    cl = w53_mt5.cloid("unpriced-deal")
    desk.s.history_orders.append(V.SimOrder(881_001, "XAUUSD", cl, 530001, "FILLED", "BUY", D("1.00"), D("0")))
    desk.s.deals += [
        V.SimDeal(881_010, 881_001, 881_001, "XAUUSD", "BUY", D("0.90"), D("2500.00"), cl, 530001),
        V.SimDeal(881_011, 881_001, 881_001, "XAUUSD", "BUY", D("0.10"), D("0"), cl, 530001),
    ]
    desk.signed(cl)
    desk.cycle()
    ack = desk.ack(cl)
    assert ack["status"] == "filled" and ack["volume_filled"] == "1" and ack["price"] is None

    ea_src = (ROOT / "apex" / "live" / "mt5_ea" / "ApexLiveBridgeEA.mq5").read_text(encoding="ascii")
    assert V.verify_mql5_ea_source(ea_src)["ok"] is True
    no_guard = ea_src.replace("all_priced = false;", "", 1).replace(" && all_priced", "", 1)
    assert "find_by_comment_order_exact" in V.verify_mql5_ea_source(no_guard)["failed"]

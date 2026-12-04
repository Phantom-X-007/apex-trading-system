"""Wave 62 B14 (Lane B, HELD for owner approval): apex/live/w62_live_wiring.py hands the Wave 60 fail-closed hooks their Wave 61
providers and the Wave 61 status writers their status_path. Fakes only: no network, no key, nothing armed outside a test's own env."""
from __future__ import annotations

import ast
import hashlib
import json
import threading
import time
from decimal import Decimal as D
from pathlib import Path

import pytest

from apex.live import exch_stops as xs
from apex.live import fleet_reconciler as fr
from apex.live import hl_carry_and_fade_bridge as br
from apex.live import live_status_feeds as F
from apex.live import live_ws_streams as W
from apex.live import onchain_relay_transports as relay_mod
from apex.live import stage5_7_live_executors as X
from apex.live import w60_wiring_providers as P
from apex.live import w62_live_wiring as WR
from tests import test_wave60_b5_stage5_7_live_executors as B5
from tests import test_wave60_b9_fleet_reconciler as B9
from tests.test_app import TOKEN, _req, phones, root, server  # noqa: F401
from tests.test_live_reachability import LIVE_ENTRY_POINTS, compute_live_reachable
from tests.test_wave60_b2_multibuilder_and_v3_deploy import HostRelay, evm_answers, evm_build, evm_fanout

ROOT = Path(__file__).resolve().parents[1]
MODULE = "apex/live/w62_live_wiring.py"
USER = "0x" + "ab" * 20
HOST = "apex-b14-test-host"
LIVE = {"APEX_MAINNET_MODE": "LIVE_MAINNET_CANARY"}
ALL_EXEC_FLAGS = {X.STAGE5_ARM_ENV: "1", X.STAGE6_ARM_ENV: "1", X.STAGE7_ARM_ENV: "1"}
HL, CEX = "HL_UNIVERSAL_PERP_HIP3", "CEX_MULTI_VENUE_PERP_SPOT"


@pytest.fixture()
def pub(monkeypatch):
    p = F.StatusPublisher(start_thread=False)
    monkeypatch.setattr(F, "PUBLISHER", p)
    return p


def ch(*rows):
    return {"assetPositions": [{"position": {"coin": c, "szi": s}} for c, s in rows]}


class HLT:
    """The HLUniversalTransport read surface HLPerpPositionReader / HypeSpotHeldFracReader bind to (_info, user_address)."""

    def __init__(self, answer):
        self.user_address, self.answer, self.bodies = USER, answer, []

    def _info(self, body):
        self.bodies.append(dict(body))
        ans = self.answer(body) if callable(self.answer) else self.answer
        if isinstance(ans, Exception):
            raise ans
        return ans


# ===================================================================================================== posture
def test_module_is_disarmed_and_no_live_entry_point_reaches_it_or_the_providers():
    assert WR.LIVE_ORDER_CAPABLE is False and P.LIVE_ORDER_CAPABLE is False
    reach = compute_live_reachable(ROOT)
    assert MODULE not in reach and "apex/live/w60_wiring_providers.py" not in reach
    for ep in LIVE_ENTRY_POINTS:
        assert "w62_live_wiring" not in (ROOT / ep).read_text(encoding="utf-8")
    tree = ast.parse((ROOT / MODULE).read_text(encoding="utf-8"))
    assert [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, float)] == []
    assert not [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "attr", "") in ("setdefault", "putenv")]


def test_status_paths_are_exactly_what_the_api_live_readers_open(tmp_path):
    from apex.app import data as AD
    p = WR.status_paths(tmp_path, env={})
    assert p["stage5_7"] == tmp_path / F.STAGE5_7_STATUS and p["ws_health"] == tmp_path / F.WS_HEALTH_STATUS
    assert p["relay_fanout"] == tmp_path / F.RELAY_FANOUT_STATUS and p["fleet_reconcile"] == tmp_path / "state" / "mainnet_fleet"
    assert WR.status_paths(tmp_path, env={F.FLEET_DIR_ENV: str(tmp_path / "x")})["fleet_reconcile"] == tmp_path / "x"
    assert WR.DEFAULT_ROOT == AD.ROOT


@pytest.mark.parametrize("env", [{}, {"APEX_MAINNET_MODE": "PAPER_SHADOW"}, {"APEX_MAINNET_MODE": " LIVE_MAINNET_CANARY"},
                                 {"APEX_MAINNET_MODE": "live_mainnet_full"}, ALL_EXEC_FLAGS])
def test_without_the_mode_arming_act_nothing_that_can_send_is_built(tmp_path, pub, env):
    assert WR.live_mode(env) is False
    venue, router = B5.FakeDeribit(), B5.FakeHedgeRouter()
    rail5 = B5.drb.DeribitOptionsRail(tmp_path / "drb.json", proof_gate_passed=True, env={}, now_ms=B5.Clock())
    assert WR.build_deribit_vol_executor(rail5, venue, router, hl_transport=HLT(ch()), env=env, root=tmp_path) is None
    poly, kal = B5.FakeBinaryVenue("polymarket"), B5.FakeBinaryVenue("kalshi")
    rail6 = B5.pmx.PredictionMarketsRail(tmp_path / "pm.json", proof_gate_passed=True, env={}, now_ms=B5.Clock())
    assert WR.build_prediction_arb_executor(rail6, poly, kal, env=env, root=tmp_path) is None
    rail7 = B5.defi.DefiYieldClmmRail(tmp_path / "defi.json", env={}, halt_path=tmp_path / "H", clock_ms=B5.Clock())
    relay = B5.make_relay(B5.FakeRelay(), armed=False, allow_network=False)
    assert WR.build_defi_clmm_executor(rail7, relay, tx_signer=B5.Signer(), eth_call_simulator=B5.Simulator(), env=env,
                                       root=tmp_path) is None
    assert isinstance(rail5.transport, B5.drb.DisarmedTransport) and isinstance(rail6.transport, B5.pmx.DisarmedTransport)
    assert isinstance(rail7.transport, B5.defi.DisarmedNoopTransport)                       # no rail was handed a sending transport
    assert venue.calls == [] and poly.calls == [] and kal.calls == [] and router.orders == []
    a = WR.rail_adapter(HL, read_positions=list, read_open_orders=list, known_ids=list, cancel=lambda o: True,
                        unwind=lambda o: True, env=env)
    assert a.cancel is None and a.unwind is None and isinstance(a.owns, P.CloidOwnership)
    pub.flush()
    assert not (tmp_path / "state").exists()                                                # and no status file was written


def test_a_disarmed_process_never_cancels_an_owned_orphan(tmp_path):
    calls = B9.Calls()
    known = "0x" + hashlib.sha256(b"rec").hexdigest()[:32]
    exp, live = B9._book()
    adapters = [WR.rail_adapter(r, read_positions=(lambda r=r: [p for p in live if p.rail == r]),
                                read_open_orders=(lambda r=r: [B9._order(HL, "1", cloid=known)] if r == HL else []),
                                known_ids=lambda: [known], cancel=lambda o: calls.cancels.append(o) or True, env={})
                for r in fr.STAGE_RAILS]
    out = WR.reconcile_boot(WR.build_fleet_reconciler(adapters, root=tmp_path, env={}), exp, now_ms=B9.NOW, stops_state_dir=None, env={})
    assert calls.cancels == [] and fr.ORPHAN_CANCEL_FAILED in [f["kind"] for f in out["findings"] if f.get("rail") == HL]
    assert HL in out["rails_halted"]


# ===================================================================================================== Stage 5
def test_stage5_builder_passes_both_position_readers_and_the_status_path(tmp_path, pub):
    venue = B5.PositionedDeribit()
    venue.positions[B5.drb.instrument_name(B5.option_order().leg)] = D("1")
    rail = B5.drb.DeribitOptionsRail(tmp_path / "drb.json", proof_gate_passed=True, env={"APEX_DERIBIT_LIVE_ARMED": "1"}, now_ms=B5.Clock())
    hl = HLT(ch(("BTC", "0.6")))
    ex = WR.build_deribit_vol_executor(rail, venue, B5.FakeHedgeRouter(), hl_transport=hl, env={**LIVE, X.STAGE5_ARM_ENV: "1"},
                                       root=tmp_path, now_ms=B5.Clock())
    assert isinstance(ex.hedge_position_reader, P.HLPerpPositionReader) and ex.hedge_position_reader.info == hl._info
    assert ex.hedge_position_reader("BTC") == D("0.6") and ex.option_position_reader(B5.drb.instrument_name(B5.option_order().leg)) == D(1)
    assert ex._status._board.path == tmp_path / F.STAGE5_7_STATUS
    r = ex.execute_option_with_hedge(B5.option_order(), option_delta=D("-0.4"), hedge=B5.hedge_spec(), margin=B5.margin())
    assert "OPTION_UNWIND_CAPPED_BY_POSITION" in r.reasons and D(venue.sends()[-1]["amount"]) == D("1")
    pub.flush()
    out = F.stage5_7(tmp_path)
    assert out["status"] == "OK" and [x["rail"] for x in out["rails"]] == ["DERIBIT_OPTIONS_VOL_SURFACE"]
    assert out["rails"][0]["reconcile_required"] is True and out["rails"][0]["state"] == "HALTED"


def test_stage5_unknown_from_the_hl_reader_still_fails_closed_in_the_executor(tmp_path, pub):
    rail = B5.drb.DeribitOptionsRail(tmp_path / "drb.json", proof_gate_passed=True, env={"APEX_DERIBIT_LIVE_ARMED": "1"}, now_ms=B5.Clock())
    router = B5.FakeHedgeRouter(answers=[RuntimeError("socket died")])
    ex = WR.build_deribit_vol_executor(rail, B5.FakeDeribit(), router, hl_transport=HLT(RuntimeError("down")),
                                       env={**LIVE, X.STAGE5_ARM_ENV: "1"}, root=tmp_path, now_ms=B5.Clock())
    r = ex.execute_option_with_hedge(B5.option_order(), option_delta=D("-0.4"), hedge=B5.hedge_spec(), margin=B5.margin())
    assert "HEDGE_POSITION_UNREADABLE" in r.reasons and "RECONCILE_REQUIRED" in r.reasons
    assert [o for o in router.orders if o.reduce_only] == []                                # unknown is never a take-back of 0 or all


def test_stage5_needs_a_readable_hl_transport_and_its_own_flag_still_gates_openings(tmp_path, pub):
    rail = B5.drb.DeribitOptionsRail(tmp_path / "drb.json", proof_gate_passed=True, env={}, now_ms=B5.Clock())
    with pytest.raises(WR.WiringRefused, match="HEDGE_POSITION_READER_UNAVAILABLE"):
        WR.build_deribit_vol_executor(rail, B5.FakeDeribit(), B5.FakeHedgeRouter(), hl_transport=None, env=LIVE, root=tmp_path)
    venue = B5.FakeDeribit()
    ex = WR.build_deribit_vol_executor(rail, venue, B5.FakeHedgeRouter(), hl_transport=HLT(ch()), env=LIVE, root=tmp_path,
                                       now_ms=B5.Clock())
    r = ex.execute_option_with_hedge(B5.option_order(), option_delta=D("-0.4"), hedge=B5.hedge_spec(), margin=B5.margin())
    assert r.status == "REFUSED" and any(x.startswith("EXECUTOR_DISARMED") for x in r.reasons) and venue.sends() == []


# ===================================================================================================== Stage 6
class ReadableKalshi(B5.FakeBinaryVenue):
    """The B5 Kalshi double plus the KalshiRestTransport read surface PredictionPositionReader uses (block_reason, _request)."""

    max_lookup_pages, page_limit = 3, 100

    def __init__(self, rows=None, status=200):
        super().__init__("kalshi", raise_on_buy=True)
        self._lock, self.rows, self.status, self.reads = threading.Lock(), rows or [], status, 0

    def block_reason(self, op):
        return None

    def _request(self, method, path, *, query=None, body=None):
        self.reads += 1
        assert method == "GET" and path == P.KALSHI_POSITIONS_PATH
        return self.status, {"market_positions": self.rows, "cursor": ""}


def _stage6(tmp_path, kalshi):
    rail = B5.pmx.PredictionMarketsRail(tmp_path / "pm.json", proof_gate_passed=True, env={"APEX_PREDICTION_LIVE_ARMED": "1"},
                                        now_ms=B5.Clock(), min_edge_bp=D("100"), max_market_loss_usd=D("500"))
    poly = B5.FakeBinaryVenue("polymarket")
    ex = WR.build_prediction_arb_executor(rail, poly, kalshi, env={**LIVE, X.STAGE6_ARM_ENV: "1"}, root=tmp_path, now_ms=B5.Clock())
    return ex, rail, poly


def test_stage6_builder_reads_shares_through_the_same_transports_and_caps_the_exit(tmp_path, pub):
    kal = ReadableKalshi(rows=[{"ticker": "kalshi-MKT-1", "position": -6, "position_fp": "-6.00"}])
    ex, rail, poly = _stage6(tmp_path, kal)
    assert isinstance(ex.position_reader, P.PredictionPositionReader)
    assert ex.position_reader.venues == {"polymarket": poly, "kalshi": kal}
    a, b = B5.pair()
    r = ex.execute_dutch_book_pair(a, b, shares=D("10"), cycle=B5.CYCLE, event_key="EVT-B14")
    assert r.status == "LEG1_UNKNOWN_EXITED" and rail.halted() and kal.reads >= 1
    assert kal.sends()[-1]["side"] == "SELL" and kal.sends()[-1]["count"] == 6                # the venue's 6 NO, not the leg's 10
    pub.flush()
    assert [x["rail"] for x in F.stage5_7(tmp_path)["rails"]] == ["PREDICTION_MARKETS_WEATHER"]


@pytest.mark.parametrize("kal", [ReadableKalshi(status=503), ReadableKalshi(rows=[{"ticker": "kalshi-MKT-1", "position": 1.5}]),
                                 B5.FakeBinaryVenue("kalshi", raise_on_buy=True)])
def test_stage6_unknown_shares_still_fail_closed_in_the_executor(tmp_path, pub, kal):
    ex, rail, _ = _stage6(tmp_path, kal)
    a, b = B5.pair()
    r = ex.execute_dutch_book_pair(a, b, shares=D("10"), cycle=B5.CYCLE, event_key="EVT-B14")
    assert "POSITION_UNREADABLE" in r.reasons and "RECONCILE_REQUIRED" in r.reasons and rail.halted()
    assert [s for s in kal.sends() if s["side"] == "SELL"] == []


# ===================================================================================================== Stage 7
class AddrSigner(B5.Signer):
    def __init__(self, address=None):
        super().__init__()
        self.address = address


def _stage7(tmp_path, signer=None, configured=None):
    rail = B5.defi.DefiYieldClmmRail(tmp_path / "defi.json", env={"APEX_DEFI_CLMM_LIVE_ARMED": "1"}, halt_path=tmp_path / "GLOBAL_HALT",
                                     max_action_notional_usd=D("100000"), clock_ms=B5.Clock())
    relay = B5.make_relay(B5.FakeRelay())
    ex = WR.build_defi_clmm_executor(rail, relay, tx_signer=signer or B5.Signer(), eth_call_simulator=B5.Simulator(),
                                     configured_signer=configured, env={**LIVE, X.STAGE7_ARM_ENV: "1"}, root=tmp_path,
                                     clock_ms=B5.Clock())
    return ex, rail, relay


def test_stage7_builder_binds_the_agreed_signer_or_refuses_to_build(tmp_path, pub):
    ex, _, _ = _stage7(tmp_path, configured=B5.SENDER.upper().replace("0X", "0x"))
    assert ex.signer_address == B5.SENDER.lower() and ex._status._board.path == tmp_path / F.STAGE5_7_STATUS
    with pytest.raises(WR.WiringRefused, match="SIGNER_ADDRESS_MISMATCH"):
        _stage7(tmp_path / "b", signer=AddrSigner("0x" + "cd" * 20))
    with pytest.raises(WR.WiringRefused, match="SIGNER_ADDRESS_INVALID"):
        _stage7(tmp_path / "c", configured="0x" + "00" * 20)


def test_stage7_rebalance_gets_exact_expected_amounts_and_unknown_is_refused_by_the_executor(tmp_path, pub):
    L = 10 ** 15
    exp1 = P.clmm_expected_amounts_out(600, 1020, L, current_tick=1200)[1]
    txs = B5.rebalance_txs(steps={X.SEL_DECREASE_LIQUIDITY: dict(liquidity=L, amount1_min=-(-exp1 * 9_990 // 10_000))})
    pos = B5.clmm_position()
    ex, _, _ = _stage7(tmp_path)
    assert WR.rebalance_with_expected_out(ex, pos, B5.rebalance_plan(txs=txs, expected_amounts_out=None)).status == relay_mod.STATE_SENT
    # calldata burning another token id: unknown. A caller's own guess never stands in for it; the executor refuses
    ex2, _, _ = _stage7(tmp_path / "b")
    r = WR.rebalance_with_expected_out(ex2, B5.clmm_position(token_id=43), B5.rebalance_plan(txs=txs, expected_amounts_out=(1, 1)))
    assert r.status != relay_mod.STATE_SENT and "EXPECTED_AMOUNTS_OUT_INVALID" in r.reasons


# ===================================================================================================== fleet reconciler
def test_core_loop_prefixes_need_an_explicit_unshared_host_id_on_the_hl_rail_only():
    kw = dict(read_positions=list, read_open_orders=list, known_ids=list, core_loop=True)
    for env in ({}, {"APEX_HOST_ID": "  "}, {"APEX_HOST_ID": "apex-server"}, {"APEX_HOST_ID": "APEX-SERVER"}):
        with pytest.raises(WR.WiringRefused, match="APEX_HOST_ID_REQUIRED_UNIQUE"):
            WR.rail_adapter(HL, env=env, **kw)
    with pytest.raises(WR.WiringRefused, match="CORE_LOOP_PREFIXES_HL_RAIL_ONLY"):
        WR.rail_adapter(CEX, env={"APEX_HOST_ID": HOST}, **kw)
    a = WR.rail_adapter(HL, env={"APEX_HOST_ID": HOST}, **kw)
    assert a.owns.hl_core_prefixes is True and a.owns.host == HOST
    other = WR.rail_adapter(CEX, read_positions=list, read_open_orders=list, known_ids=list, env={"APEX_HOST_ID": HOST})
    assert other.owns.hl_core_prefixes is False
    with pytest.raises(WR.WiringRefused, match="MORE_THAN_ONE"):
        WR.build_fleet_reconciler([a, WR.rail_adapter(HL, env={"APEX_HOST_ID": HOST}, **kw)], root=Path("unused"), env={})
    with pytest.raises(WR.WiringRefused, match="ADAPTER_OWNS_NOT_CLOID_OWNERSHIP"):
        WR.build_fleet_reconciler([B9._adapter(HL, B9.Calls(), owns=B9._mine)], root=Path("unused"), env={})


def test_live_boot_cancels_only_proven_orphans_keeps_stops_and_writes_the_receipt_the_api_reads(tmp_path):
    from apex.live import mainnet
    env = {**LIVE, "APEX_HOST_ID": HOST}
    calls = B9.Calls()
    exp, live = B9._book()
    known = "0x" + hashlib.sha256(b"router").hexdigest()[:32]
    stop = xs.stop_cloid("BTC", -1, 0.1, 90000.0, host=HOST)
    stops = tmp_path / "stops"
    stops.mkdir()
    (stops / xs.STATUS).write_text(json.dumps({"resting": {"BTC": {"cloid": stop}}}))
    hl_orders = [B9._order(HL, "1", cloid=known), B9._order(HL, "2", cloid=mainnet.order_cloid("p", "other-host")),
                 B9._order(HL, "3", cloid=stop, reduce_only=True), B9._order(HL, "4", cloid=mainnet.order_cloid("q", HOST))]

    def cancel(o):
        calls.cancels.append(o.venue_order_id)
        return True
    adapters = [WR.rail_adapter(r, read_positions=(lambda r=r: [p for p in live if p.rail == r]),
                                read_open_orders=(lambda r=r: hl_orders if r == HL else []), known_ids=lambda: [known],
                                cancel=cancel, core_loop=(r == HL), env=env) for r in fr.STAGE_RAILS]
    rec = WR.build_fleet_reconciler(adapters, root=tmp_path, env=env)
    out = WR.reconcile_boot(rec, exp, now_ms=B9.NOW, stops_state_dir=stops, env=env)
    by = {f["detail"]["venue_order_id"]: f["kind"] for f in out["findings"] if "venue_order_id" in f.get("detail", {})}
    assert sorted(calls.cancels) == ["1", "4"] and by["2"] == fr.FOREIGN_ORDER and by["3"] == fr.RESTING_INTENT_KEPT
    assert (tmp_path / "state" / "mainnet_fleet" / fr.RECEIPT_NAME).is_file()
    api = F.fleet_reconcile(tmp_path, env={}, now=B9.NOW / 1000 + 1)
    assert api["status"] == "OK" and api["pass_kind"] == "BOOT" and {"code": fr.FOREIGN_ORDER, "rail": HL} in api["findings"]


# ===================================================================================================== WS streams
def test_ws_cache_writes_the_health_file_the_api_reads(tmp_path, pub):
    cache = WR.ws_state_cache(root=tmp_path)
    now = time.time_ns() // 1_000_000
    cache.mark_connected(W.HYPERLIQUID, True, now, conn=cache.new_connection_id(W.HYPERLIQUID))
    cache.note_message(W.HYPERLIQUID, now)
    pub.flush()
    out = F.ws_health(tmp_path)
    assert out["status"] == "OK" and list(out["venues"]) == [W.HYPERLIQUID]


class Fetch:
    def __init__(self, answer):
        self.answer, self.urls = answer, []

    def __call__(self, method, url, headers, body):
        self.urls.append(url)
        return self.answer(url) if callable(self.answer) else self.answer


def test_okx_runner_parser_gets_ct_val_and_an_unknown_size_stays_in_contracts():
    swap = {"code": "0", "data": [{"instId": "BTC-USDT-SWAP", "ctVal": "0.01", "ctType": "linear"}]}
    prov = P.OkxCtValProvider(fetcher=Fetch((200, json.dumps(swap))), allow_network=True, inst_types=("SWAP",))
    cache = W.LiveVenueStateCache()
    run = WR.okx_runner(cache, "wss://ws.okx.com:8443/ws/v5/private", prov, ["BTC-USDT-SWAP", "ETH-USDT-SWAP"])
    assert run.parser.ct_val == {"BTC-USDT-SWAP": D("0.01")} and run.allow_network is False
    dead = P.OkxCtValProvider(fetcher=Fetch(RuntimeError("dns")), allow_network=True)
    assert WR.okx_runner(cache, "wss://ws.okx.com:8443/ws/v5/private", dead, ["BTC-USDT-SWAP"]).parser.ct_val == {}
    frame = {"arg": {"channel": "orders", "instType": "SWAP"}, "data": [{"instId": "ETH-USDT-SWAP", "clOrdId": "apxabc", "ordId": "9",
                                                                       "state": "filled", "side": "buy", "accFillSz": "3",
                                                                       "fillSz": "3", "fillPx": "3000", "tradeId": "t1",
                                                                       "uTime": "1796342400000"}]}
    ev = run.parser.parse(json.dumps(frame), 1_796_342_400_100).orders
    assert ev and all(e.qty_unit == "contracts" for e in ev)                                 # never converted by a guessed size
    with pytest.raises(WR.WiringRefused):
        WR.okx_runner(cache, "wss://ws.okx.com:8443/ws/v5/private", {"BTC-USDT-SWAP": D("0.01")}, [])


def test_binance_user_stream_runner_resolves_the_listen_key_url_at_connect_only():
    posted = []
    lk = P.BinanceListenKeyUrl(lambda m, u, h, b: posted.append(m) or (200, json.dumps({"listenKey": "LK" * 10})), "api-key")
    run = WR.binance_user_stream_runner(W.LiveVenueStateCache(), lk)
    assert run.allow_network is False and run._url_src is lk and posted == []                # constructing it called nothing
    with pytest.raises(W.WsNetworkDisabled):
        run._url_src()                                                                       # the provider's own gate holds
    with pytest.raises(WR.WiringRefused):
        WR.binance_user_stream_runner(W.LiveVenueStateCache(), "wss://fstream.binance.com/ws/x")


# ===================================================================================================== relay fanout + carry
def test_attached_fanout_writes_the_relay_file_the_route_serves(server, root, pub):
    fan = WR.attach_relay_status(evm_fanout(HostRelay(evm_answers()), root), root=root)
    b = evm_build(fan)
    fan.simulate(b.bundle_id)
    assert fan.send(b.bundle_id).status == "SENT"
    pub.flush()
    out = json.loads(_req(server, "/api/live/relay_fanout", headers={"X-APEX-Token": TOKEN})[1])
    assert out["status"] == "OK" and out["family"] == "EvmPrivateRelayTransport:ethereum"


def test_wired_stage5_7_board_is_what_the_route_serves(server, root, pub):
    rail = B5.drb.DeribitOptionsRail(root / "drb.json", proof_gate_passed=True, env={}, now_ms=B5.Clock())
    ex = WR.build_deribit_vol_executor(rail, B5.FakeDeribit(), B5.FakeHedgeRouter(), hl_transport=HLT(ch()), env=LIVE, root=root)
    pub.flush()
    out = json.loads(_req(server, "/api/live/stage5_7", headers={"X-APEX-Token": TOKEN})[1])
    assert out["status"] == "OK" and out["rails"][0]["state"] == "DISARMED" and ex.armed() is False


def spot(total):
    return {"balances": [{"coin": "USDC", "total": "5"}] + ([{"coin": "HYPE", "total": total}] if total is not None else [])}


def test_carry_spot_held_frac_is_read_every_cycle_and_unknown_holds_hype():
    answers = [spot("10"), spot("4"), RuntimeError("down")]
    hl = HLT(lambda body: answers.pop(0))
    reader = P.HypeSpotHeldFracReader.from_transport(hl)
    inp = br.BridgeInputs(positions={}, quotes={"HYPE": br.Quote(D("29"), D("31"), 0)}, equity_usd=D("1000"),
                          capital_usd={br.CARRY_STRATEGY_ID: D("1000")}, spot_held_frac=D("0.9"))
    assert WR.with_spot_held_frac(inp, reader).spot_held_frac == D("0.3")
    assert WR.with_spot_held_frac(inp, reader).spot_held_frac == D("0.12")                   # re-read, not cached
    assert WR.with_spot_held_frac(inp, reader).spot_held_frac is None                         # unreadable: None, never last value
    assert WR.with_spot_held_frac(br.BridgeInputs(positions={}, quotes={}, equity_usd=D("1000"), capital_usd={},
                                                  spot_held_frac=D("0.9")), reader).spot_held_frac is None
    snap = br.TargetSnapshot(strategy_id=br.CARRY_STRATEGY_ID, state="FRESH", weights={"BTC": D("0.1")}, hedge_frac=D("0.5"))
    w, why = br.hedge_weights(snap, None)
    assert w is None and "unread" in why

    class Bridge:
        def plan(self, i, flags, now_ms):
            self.seen = i
            return "PLAN"
    b, hl.answer = Bridge(), (lambda body: spot("10"))
    assert WR.plan_carry_cycle(b, inp, br.BridgeFlags(), 1, reader) == "PLAN" and b.seen.spot_held_frac == D("0.3")

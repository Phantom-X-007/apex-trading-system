"""Wave 62 B14 (Lane B, HELD for owner approval): apex/live/w62_live_wiring.py hands the Wave 60 fail-closed hooks their Wave 61
providers, the Wave 61 status writers their status_path, and every Wave 62 requirement its owner input (relay reduction_targets and
foreign_signer_allowlist, a policy-bound EVM signer, the chain_probe and a stable deleverage intent key, counsel records, bridge
positions_ms, opening_clip, forbidden_addresses). Each requirement: one test that the builder passes it, one that omitting it is refused
at BUILD time. Fakes only: no network, no live key (test-only keys), nothing armed outside a test's own env."""
from __future__ import annotations

import ast
import hashlib
import json
import time
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

from apex.live import deribit_mt5_pred_transports as PT
from apex.live import exch_stops as xs
from apex.live import fleet_reconciler as fr
from apex.live import hl_carry_and_fade_bridge as br
from apex.live import live_signers as LS
from apex.live import live_status_feeds as F
from apex.live import live_ws_streams as W
from apex.live import mainnet_fleet_wiring as MFW
from apex.live import onchain_relay_transports as relay_mod
from apex.live import stage5_7_live_executors as X
from apex.live import w60_wiring_providers as P
from apex.live import w62_live_wiring as WR
from tests import test_wave60_b5_stage5_7_live_executors as B5
from tests import test_wave60_b9_fleet_reconciler as B9
from tests import test_wave61_b4_wiring_providers as B4
from tests.pred_counsel_fixture import FIXTURES, PINS, counsel_env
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
TODAY = date(2027, 1, 15)                                   # B5's fixed clock; inside the minted counsel records' window
POOL, NPM, TOKEN7 = B5.POOL, B5.NPM, B5.TOKEN
CAP = 10 ** 30                                              # the owner's book-sized approval cap (test figure)
CFG = {"forbidden_addresses": ["0x" + "ee" * 20]}           # Intafaced's builder-fee address stand-in
TARGETS = {"pools": (POOL,), "position_managers": (NPM,), "tokens": (TOKEN7,)}
_REAL_SIGNED_ARM = getattr(WR, "signed_arm_present", None)                    # before the autouse stand-in below replaces it


@pytest.fixture(autouse=True)
def signed_arm(monkeypatch):
    """The repo's state/mainnet/ARMED is absent (mainnet ships disarmed), so every send-capable builder would refuse with
    MAINNET_SIGNED_ARM_REQUIRED; these tests stand in a signed ARMED on this host. The gate itself is tested below with this off."""
    state = {"armed": True}
    monkeypatch.setattr(WR, "signed_arm_present", lambda: state["armed"], raising=False)
    return state


@pytest.fixture()
def pub(monkeypatch):
    p = F.StatusPublisher(start_thread=False)
    monkeypatch.setattr(F, "PUBLISHER", p)
    return p


def ch(*rows):
    return {"assetPositions": [{"position": {"coin": c, "szi": s}} for c, s in rows]}


class HLT:
    """The HLUniversalTransport read surface HLPerpPositionReader / HypeSpotHeldFracReader bind to (_info, user_address)."""

    def __init__(self, answer, user=USER):
        self.user_address, self.answer, self.bodies = user, answer, []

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
    assert b"\r" not in (ROOT / MODULE).read_bytes()


def test_status_paths_are_exactly_what_the_api_live_readers_open(tmp_path):
    from apex.app import data as AD
    p = WR.status_paths(tmp_path, env={})
    assert p["stage5_7"] == tmp_path / F.STAGE5_7_STATUS and p["ws_health"] == tmp_path / F.WS_HEALTH_STATUS
    assert p["relay_fanout"] == tmp_path / F.RELAY_FANOUT_STATUS and p["fleet_reconcile"] == tmp_path / "state" / "mainnet_fleet"
    assert WR.status_paths(tmp_path, env={F.FLEET_DIR_ENV: str(tmp_path / "x")})["fleet_reconcile"] == tmp_path / "x"
    assert WR.DEFAULT_ROOT == AD.ROOT
    assert (F.STAGE5_7_STATUS, F.WS_HEALTH_STATUS, F.RELAY_FANOUT_STATUS) == (
        Path("state/live/stage5_7_status.json"), Path("state/live/ws_health.json"), Path("state/live/relay_fanout.json"))
    assert Path(MFW.DEFAULT_STATE_DIR) == Path("state") / "mainnet_fleet"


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
    rail7 = rail7_(tmp_path)
    relay = B5.make_relay(B5.FakeRelay(), armed=False, allow_network=False)
    assert WR.build_defi_clmm_executor(rail7, relay, tx_signer=B5.Signer(), eth_call_simulator=B5.Simulator(), chain_probe=None,
                                       tokens=[TOKEN7], max_approval_amount=CAP, env=env, root=tmp_path) is None
    assert WR.build_stage7_relay(rail7, tokens=[TOKEN7], env=env, **relay_kw()) is None
    assert WR.build_evm_fanout(rail7, tokens=[TOKEN7], env=env, root=tmp_path, **fanout_kw()) is None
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


# ===================================================================================================== #586 forbidden_addresses
def test_forbidden_addresses_are_checked_and_a_malformed_list_refuses():
    WR.check_separation([USER], CFG)
    WR.check_separation([USER], {"forbidden_addresses": []})                                 # empty: readiness warns; wiring passes
    with pytest.raises(WR.WiringRefused, match="FORBIDDEN_ADDRESS_IN_USE"):
        WR.check_separation([USER, CFG["forbidden_addresses"][0].upper().replace("0X", "0x")], CFG)
    for bad in ({"forbidden_addresses": "0x" + "ee" * 20}, {"forbidden_addresses": ["not-an-address"]}, None):
        with pytest.raises(WR.WiringRefused, match="FORBIDDEN_ADDRESSES_INVALID"):
            WR.check_separation([USER], bad if bad is not None else [])


def test_stage5_builder_refuses_a_forbidden_hl_account(tmp_path, pub):
    rail = B5.drb.DeribitOptionsRail(tmp_path / "drb.json", proof_gate_passed=True, env={}, now_ms=B5.Clock())
    with pytest.raises(WR.WiringRefused, match="FORBIDDEN_ADDRESS_IN_USE"):
        WR.build_deribit_vol_executor(rail, B5.FakeDeribit(), B5.FakeHedgeRouter(), hl_transport=HLT(ch(), user=CFG["forbidden_addresses"][0]),
                                      env=LIVE, root=tmp_path, mainnet_cfg=CFG)
    assert isinstance(rail.transport, B5.drb.DisarmedTransport)


# ===================================================================================================== Stage 5
def test_stage5_builder_passes_both_position_readers_and_the_status_path(tmp_path, pub):
    venue = B5.PositionedDeribit()
    venue.positions[B5.drb.instrument_name(B5.option_order().leg)] = D("1")
    rail = B5.drb.DeribitOptionsRail(tmp_path / "drb.json", proof_gate_passed=True, env={"APEX_DERIBIT_LIVE_ARMED": "1"}, now_ms=B5.Clock())
    hl = HLT(ch(("BTC", "0.6")))
    ex = WR.build_deribit_vol_executor(rail, venue, B5.FakeHedgeRouter(), hl_transport=hl, env={**LIVE, X.STAGE5_ARM_ENV: "1"},
                                       root=tmp_path, mainnet_cfg=CFG, now_ms=B5.Clock())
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
                                       env={**LIVE, X.STAGE5_ARM_ENV: "1"}, root=tmp_path, mainnet_cfg=CFG, now_ms=B5.Clock())
    r = ex.execute_option_with_hedge(B5.option_order(), option_delta=D("-0.4"), hedge=B5.hedge_spec(), margin=B5.margin())
    assert "HEDGE_POSITION_UNREADABLE" in r.reasons and "RECONCILE_REQUIRED" in r.reasons
    assert [o for o in router.orders if o.reduce_only] == []                                # unknown is never a take-back of 0 or all


def test_stage5_needs_a_readable_hl_transport_and_its_own_flag_still_gates_openings(tmp_path, pub):
    rail = B5.drb.DeribitOptionsRail(tmp_path / "drb.json", proof_gate_passed=True, env={}, now_ms=B5.Clock())
    with pytest.raises(WR.WiringRefused, match="HEDGE_POSITION_READER_UNAVAILABLE"):
        WR.build_deribit_vol_executor(rail, B5.FakeDeribit(), B5.FakeHedgeRouter(), hl_transport=None, env=LIVE, root=tmp_path)
    venue = B5.FakeDeribit()
    ex = WR.build_deribit_vol_executor(rail, venue, B5.FakeHedgeRouter(), hl_transport=HLT(ch()), env=LIVE, root=tmp_path,
                                       mainnet_cfg=CFG, now_ms=B5.Clock())
    r = ex.execute_option_with_hedge(B5.option_order(), option_delta=D("-0.4"), hedge=B5.hedge_spec(), margin=B5.margin())
    assert r.status == "REFUSED" and any(x.startswith("EXECUTOR_DISARMED") for x in r.reasons) and venue.sends() == []


# ===================================================================================================== Stage 6 (#569 counsel)
class GatedVenue(B5.FakeBinaryVenue):
    """The B5 Polymarket / Kalshi double plus the _GatedTransport eligibility surface (NEEDS_ELIGIBILITY, VENUE, _env_now,
    block_reason): its env names the owner's counsel record exactly as a real transport's would."""

    NEEDS_ELIGIBILITY = True

    def __init__(self, venue, env=None, blocked=None, **kw):
        super().__init__(venue, **kw)
        self.VENUE, self._genv, self.blocked = venue, counsel_env(venue) if env is None else env, blocked

    def _env_now(self):
        return self._genv

    def block_reason(self, op="send"):
        return self.blocked


class ReadableKalshi(GatedVenue):
    """Plus the KalshiRestTransport read surface PredictionPositionReader signs through (lock, key id, signer, clock, http): taken
    from a real KalshiRestTransport over a fake HTTP client, so the read path is the production one."""

    def __init__(self, rows=None, status=200, **kw):
        super().__init__("kalshi", raise_on_buy=True, **kw)
        body, self.reads = json.dumps({"market_positions": rows or [], "cursor": ""}), 0

        def routes(req):
            self.reads += 1
            return status, body
        inner = B4.kalshi(routes)
        for a in ("_lock", "_key_id", "_clock_ms", "_signer", "base_url", "_http", "max_lookup_pages", "page_limit"):
            setattr(self, a, getattr(inner, a))


def _stage6(tmp_path, kalshi, poly=None, **kw):
    rail = B5.pmx.PredictionMarketsRail(tmp_path / "pm.json", proof_gate_passed=True, env={"APEX_PREDICTION_LIVE_ARMED": "1"},
                                        now_ms=B5.Clock(), min_edge_bp=D("100"), max_market_loss_usd=D("500"))
    poly = poly if poly is not None else GatedVenue("polymarket")
    ex = WR.build_prediction_arb_executor(rail, poly, kalshi, env={**LIVE, X.STAGE6_ARM_ENV: "1"}, root=tmp_path, today=TODAY,
                                          mainnet_cfg=CFG, now_ms=B5.Clock(), **kw)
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


@pytest.mark.parametrize("kal", [lambda: ReadableKalshi(status=503), lambda: ReadableKalshi(rows=[{"ticker": "kalshi-MKT-1", "position": 1.5}]),
                                 lambda: GatedVenue("kalshi", raise_on_buy=True)])
def test_stage6_unknown_shares_still_fail_closed_in_the_executor(tmp_path, pub, kal):
    kal = kal()
    ex, rail, _ = _stage6(tmp_path, kal)
    a, b = B5.pair()
    r = ex.execute_dutch_book_pair(a, b, shares=D("10"), cycle=B5.CYCLE, event_key="EVT-B14")
    assert "POSITION_UNREADABLE" in r.reasons and "RECONCILE_REQUIRED" in r.reasons and rail.halted()
    assert [s for s in kal.sends() if s["side"] == "SELL"] == []


def _fixture_env(venue):
    tag = venue.upper()
    return {f"APEX_{tag}_COUNSEL_RECORD": str(FIXTURES / f"{venue}.json"), f"APEX_{tag}_COUNSEL_RECORD_SHA256": PINS[venue]}


@pytest.mark.parametrize("make, code", [
    (lambda: (B5.FakeBinaryVenue("polymarket"), GatedVenue("kalshi")), "POLYMARKET_ELIGIBILITY_GATE_MISSING"),
    (lambda: (GatedVenue("polymarket"), GatedVenue("polymarket")), "KALSHI_ELIGIBILITY_GATE_MISSING"),     # wrong venue in the slot
    (lambda: (GatedVenue("polymarket", env={}), GatedVenue("kalshi")), "POLYMARKET_COUNSEL_RECORD_MISSING"),
    (lambda: (GatedVenue("polymarket"), GatedVenue("kalshi", env={"APEX_KALSHI_COUNSEL_RECORD": counsel_env("kalshi")[
        "APEX_KALSHI_COUNSEL_RECORD"]})), "KALSHI_COUNSEL_RECORD_PIN_MISSING"),
    (lambda: (GatedVenue("polymarket", env={**counsel_env("polymarket"), "APEX_POLYMARKET_COUNSEL_RECORD_SHA256": "ab" * 32}),
              GatedVenue("kalshi")), "POLYMARKET_COUNSEL_RECORD_PIN_MISMATCH"),
    (lambda: (GatedVenue("polymarket", env=_fixture_env("polymarket")), GatedVenue("kalshi")), "POLYMARKET_COUNSEL_RECORD_FIXTURE_REFUSED"),
    (lambda: (GatedVenue("polymarket", env=counsel_env("kalshi")), GatedVenue("kalshi")), "POLYMARKET_COUNSEL_RECORD_MISSING"),
    (lambda: (GatedVenue("polymarket", blocked="NO_CLIENT_INJECTED"), GatedVenue("kalshi")), "POLYMARKET_TRANSPORT_BLOCKED"),
])
def test_stage6_without_the_owners_counsel_record_nothing_is_built(tmp_path, pub, make, code):
    poly, kal = make()
    with pytest.raises(WR.WiringRefused) as e:
        _stage6(tmp_path, kal, poly=poly)
    assert e.value.code == code and poly.calls == [] and kal.calls == []


def test_stage6_counsel_record_must_cover_today_and_a_real_transport_passes_without_a_geoblock_call(tmp_path):
    rail = B5.pmx.PredictionMarketsRail(tmp_path / "pm.json", proof_gate_passed=True, env={}, now_ms=B5.Clock())
    with pytest.raises(WR.WiringRefused, match="POLYMARKET_COUNSEL_RECORD_EXPIRED"):
        WR.build_prediction_arb_executor(rail, GatedVenue("polymarket"), GatedVenue("kalshi"), env=LIVE, root=tmp_path,
                                         today=date(2027, 8, 1), mainnet_cfg=CFG)
    real = B4.poly(tmp_path, lambda req: (200, json.dumps({"blocked": False})), env=counsel_env("polymarket"),
                   order_signer=lambda order, neg_risk: {"signature": "0x00"})
    WR.check_counsel_eligibility(real, PT.POLYMARKET_VENUE, TODAY)                          # the owner's record, via the transport's env
    assert real._http.seen == []                                                            # the geoblock is the opening's, not the build's
    with pytest.raises(WR.WiringRefused, match="POLYMARKET_TRANSPORT_BLOCKED"):
        WR.check_counsel_eligibility(B4.poly(tmp_path, None, env=counsel_env("polymarket"), http=None, order_signer=lambda order, neg_risk: {}), PT.POLYMARKET_VENUE, TODAY)
    with pytest.raises(WR.WiringRefused, match="FORBIDDEN_ADDRESS_IN_USE"):
        _stage6(tmp_path / "f", GatedVenue("kalshi"), poly=type("P", (GatedVenue,), {"address": CFG["forbidden_addresses"][0]})("polymarket"))


# ===================================================================================================== Stage 7
def rail7_(tmp_path, pins=True):
    tmp_path.mkdir(parents=True, exist_ok=True)
    return B5.defi.DefiYieldClmmRail(tmp_path / "defi.json", env={"APEX_DEFI_CLMM_LIVE_ARMED": "1"}, halt_path=tmp_path / "GLOBAL_HALT",
                                     max_action_notional_usd=D("100000"), clock_ms=B5.Clock(),
                                     contract_allowlist={"aave_v3": [POOL], "hyperswap_v3": [NPM]} if pins else None)


def relay_kw(poster=None, **kw):
    return dict(chain="ethereum", relay_url=B5.FLASHBOTS, balance_rpc_url=f"https://{B5.RPC_HOST}/v1", sender_address=B5.SENDER,
                min_gas_balance_wei=10 ** 17, balance_rpc_allowed_hosts=[B5.RPC_HOST], auth_signer=lambda body: B5.FB_SIG,
                allow_network=True, poster=poster or B5.FakeRelay(), **kw)


def fanout_kw(**kw):
    return dict(balance_rpc_url=f"https://{B5.RPC_HOST}/v1", balance_rpc_allowed_hosts=[B5.RPC_HOST], sender_address=B5.SENDER,
                min_gas_balance_wei=10 ** 17, auth_signer=lambda body: B5.FB_SIG, poster=B5.FakeRelay(), **kw)


class ChainRpc:
    """A JSON-RPC node for EvmChainProbe: head block / time, the signer's nonce AT a block, receipts found. Records every call."""

    def __init__(self, chain_id=1, head=B5.WINDOW.target_block, nonce=10, found=()):
        self.chain_id, self.head, self.nonce, self.found, self.calls = chain_id, head, nonce, set(found), []

    def __call__(self, url, body, headers):
        req = json.loads(body)
        m, params = req["method"], req["params"]
        self.calls.append((m, params))
        res = {"eth_chainId": hex(self.chain_id), "eth_getBlockByNumber": {"number": hex(self.head), "timestamp": hex(B5.NOW // 1000)},
               "eth_getTransactionCount": hex(self.nonce),
               "eth_getTransactionReceipt": ({"transactionHash": params[0], "blockNumber": hex(self.head)}
                                             if params and params[0] in self.found else None)}[m]
        return 200, json.dumps({"jsonrpc": "2.0", "id": 1, "result": res}).encode()


def signer7(rail, cap=CAP, **policy):
    kw = policy or WR.stage7_signer_kwargs(rail, tokens=[TOKEN7], max_approval_amount=cap, extra_calls={NPM: [X.SEL_MINT]})
    return WR.Stage7TxSigner(LS.EvmEip1559Signer(B5.SENDER_KEY, 1, **kw))


RELAY_ARMED = {**LIVE, relay_mod.EvmPrivateRelayTransport.ARM_ENV: "1"}


def _stage7(tmp_path, *, rail=None, relay=None, signer=None, probe="default", rpc=None, configured=None, env=None,
            relay_env=RELAY_ARMED, **kw):
    rail = rail if rail is not None else rail7_(tmp_path)
    relay = relay if relay is not None else WR.build_stage7_relay(rail, tokens=[TOKEN7], env=relay_env, **relay_kw())
    if probe == "default":
        probe = WR.EvmChainProbe.from_relay(relay, allow_network=True, poster=rpc or ChainRpc())
    ex = WR.build_defi_clmm_executor(rail, relay, tx_signer=signer if signer is not None else signer7(rail),
                                     eth_call_simulator=B5.Simulator(), chain_probe=probe, tokens=kw.pop("tokens", [TOKEN7]),
                                     max_approval_amount=kw.pop("cap", CAP), configured_signer=configured,
                                     env=env or {**LIVE, X.STAGE7_ARM_ENV: "1"}, root=tmp_path, mainnet_cfg=kw.pop("cfg", CFG),
                                     clock_ms=B5.Clock(), **kw)
    return ex, rail, relay


def test_stage7_builder_passes_every_w62_input(tmp_path, pub):
    ex, rail, relay = _stage7(tmp_path, configured=B5.SENDER.upper().replace("0X", "0x"))
    assert ex.signer_address == B5.SENDER.lower() and ex._status._board.path == tmp_path / F.STAGE5_7_STATUS
    assert isinstance(ex._chain_probe, WR.EvmChainProbe) and ex._chain_probe.endpoint == relay.balance_rpc   # #568
    assert relay.reduction_targets == {k: frozenset(v) for k, v in TARGETS.items()}                          # #606
    assert relay.foreign_signer_allowlist == frozenset()                                                       # #561, default empty
    pol = ex._signer.call_policy                                                                               # #574
    assert not pol.allow_any_call and pol.max_approval_amount == CAP
    assert {a.lower() for a in pol.approval_spenders} == {POOL, NPM}
    kw = WR.stage7_signer_kwargs(rail, tokens=[TOKEN7], max_approval_amount=CAP)
    assert tuple(kw) == LS.STAGE7_SIGNER_REQUIRED_KWARGS
    assert kw["allowed_calls"] == {POOL: [WR.SEL_REPAY, WR.SEL_WITHDRAW], NPM: sorted([X.SEL_DECREASE_LIQUIDITY, X.SEL_COLLECT]),
                                   TOKEN7: [X.SEL_APPROVE]} and kw["approval_spenders"] == [POOL, NPM]
    allow = WR.build_stage7_relay(rail, tokens=[TOKEN7], env=LIVE, foreign_signer_allowlist=[USER], **relay_kw())
    assert allow.foreign_signer_allowlist == frozenset({USER})


def test_stage7_fanout_legs_carry_the_rail_targets_and_publish_status(tmp_path, pub):
    rail = rail7_(tmp_path)
    fan = WR.build_evm_fanout(rail, tokens=[TOKEN7], env=LIVE, root=tmp_path, **fanout_kw())
    legs = [fan._transports[n] for n in fan._names]
    assert legs and all(t.reduction_targets == {k: frozenset(v) for k, v in TARGETS.items()} for t in legs)
    assert all(t.foreign_signer_allowlist == frozenset() for t in legs)
    word = lambda v: format(v, "064x")                                                        # noqa: E731
    repay = [(POOL, 0, "0x573ade81" + word(int(TOKEN7, 16)) + word(1) + word(2) + word(int(B5.SENDER, 16)))]
    assert fan.reduction_problem(repay) is None
    assert fan._status_board.path == tmp_path / F.RELAY_FANOUT_STATUS
    with pytest.raises(WR.WiringRefused, match="REDUCTION_TARGETS_FROM_RAIL_ONLY"):
        WR.build_evm_fanout(rail, tokens=[TOKEN7], env=LIVE, root=tmp_path, reduction_targets={"pools": [USER]}, **fanout_kw())


def _bad_relay(rail, **kw):
    return B5.make_relay(B5.FakeRelay(), **kw)


def _policy(rail, **over):
    kw = WR.stage7_signer_kwargs(rail, tokens=[TOKEN7], max_approval_amount=CAP)
    kw.update(over)
    return kw


@pytest.mark.parametrize("case, code", [
    ("no_pins", "STAGE7_CONTRACT_ALLOWLIST_REQUIRED"),
    ("no_tokens", "STAGE7_TOKENS_REQUIRED"),
    ("relay_without_targets", "RELAY_REDUCTION_TARGETS_MISMATCH"),
    ("relay_other_targets", "RELAY_REDUCTION_TARGETS_MISMATCH"),
    ("relay_no_network", "RELAY_NETWORK_DISABLED"),
    ("no_probe", "CHAIN_PROBE_REQUIRED"),
    ("bare_callable_probe", "CHAIN_PROBE_REQUIRED"),
    ("probe_no_network", "CHAIN_PROBE_NETWORK_DISABLED"),
    ("signer_without_policy", "STAGE7_SIGNER_POLICY_REQUIRED"),
    ("signer_allow_any_call", "STAGE7_SIGNER_ALLOW_ANY_CALL"),
    ("signer_missing_npm_calls", "STAGE7_SIGNER_DELEVERAGE_CALLS_MISSING"),
    ("signer_missing_spenders", "STAGE7_SIGNER_APPROVAL_SPENDERS_MISSING"),
    ("signer_default_cap", "STAGE7_SIGNER_APPROVAL_CAP_MISMATCH"),
    ("signer_mismatch", "SIGNER_ADDRESS_MISMATCH"),
    ("configured_zero", "SIGNER_ADDRESS_INVALID"),
    ("forbidden_signer", "FORBIDDEN_ADDRESS_IN_USE"),
    ("forbidden_list_malformed", "FORBIDDEN_ADDRESSES_INVALID"),
    ("relay_cannot_prove", "STAGE7_EXECUTOR_BOOT_REFUSED"),
])
def test_stage7_every_missing_w62_input_is_refused_at_build(tmp_path, pub, case, code):
    rail = rail7_(tmp_path, pins=case != "no_pins")
    kw: dict = {}
    if case == "no_tokens":
        kw["tokens"] = []
    elif case == "relay_without_targets":
        kw["relay"] = _bad_relay(rail, reduction_targets=None)
    elif case == "relay_other_targets":
        kw["relay"] = _bad_relay(rail, reduction_targets={"pools": [POOL], "position_managers": [NPM], "tokens": [USER]})
    elif case == "relay_no_network":
        kw["relay"] = WR.build_stage7_relay(rail, tokens=[TOKEN7], env=LIVE, **{**relay_kw(), "allow_network": False})
    elif case == "no_probe":
        kw["probe"] = None
    elif case == "bare_callable_probe":
        kw["probe"] = B5.FakeChain()
    elif case == "probe_no_network":
        kw["probe"] = WR.EvmChainProbe(f"https://{B5.RPC_HOST}/v1", [B5.RPC_HOST], poster=ChainRpc())
    elif case == "signer_without_policy":
        kw["signer"] = B5.Signer()
    elif case == "signer_allow_any_call":
        kw["signer"] = WR.Stage7TxSigner(LS.EvmEip1559Signer(B5.SENDER_KEY, 1, allow_any_call=True))
    elif case == "signer_missing_npm_calls":
        kw["signer"] = signer7(rail, **_policy(rail, allowed_calls={TOKEN7: ["095ea7b3"], POOL: ["573ade81", "69328dec"]}))
    elif case == "signer_missing_spenders":
        kw["signer"] = signer7(rail, **_policy(rail, approval_spenders=[POOL]))
    elif case == "signer_default_cap":
        kw["signer"] = signer7(rail, **_policy(rail, max_approval_amount=LS.DEFAULT_MAX_APPROVAL_AMOUNT))
    elif case == "signer_mismatch":
        kw["configured"] = "0x" + "cd" * 20
    elif case == "configured_zero":
        kw["configured"] = "0x" + "00" * 20
    elif case == "forbidden_signer":
        kw["cfg"] = {"forbidden_addresses": [B5.SENDER]}
    elif case == "forbidden_list_malformed":
        kw["cfg"] = {"forbidden_addresses": "nope"}
    elif case == "relay_cannot_prove":
        relay = WR.build_stage7_relay(rail, tokens=[TOKEN7], env=LIVE, **relay_kw())
        relay.reduction_problem = lambda calls: "NOT_A_PROVEN_REDUCTION"
        kw["relay"] = relay
    with pytest.raises(WR.WiringRefused) as e:
        _stage7(tmp_path, rail=rail, **kw)
    assert e.value.code.split(":")[0] == code
    assert isinstance(rail.transport, B5.defi.DisarmedNoopTransport)                         # nothing bound, nothing can send
    with pytest.raises(WR.WiringRefused, match="STAGE7_APPROVAL_CAP_REQUIRED"):
        WR.stage7_signer_kwargs(rail7_(tmp_path / "k"), tokens=[TOKEN7], max_approval_amount=None)
    with pytest.raises(WR.WiringRefused, match="REDUCTION_TARGETS_FROM_RAIL_ONLY"):
        WR.build_stage7_relay(rail7_(tmp_path / "r"), tokens=[TOKEN7], env=LIVE, reduction_targets=TARGETS, **relay_kw())


def test_chain_probe_reads_one_block_only_read_methods_and_echoes_the_node(tmp_path):
    rpc = ChainRpc(chain_id=1, head=20_000_005, nonce=12, found=["0x" + "11" * 32])
    probe = WR.EvmChainProbe(f"https://{B5.RPC_HOST}/v1", [B5.RPC_HOST], allow_network=True, poster=rpc)
    ans = probe({"chain_id": 1, "address": B5.SENDER.upper().replace("0X", "0x"), "tx_hashes": ["0x" + "11" * 32, "0x" + "22" * 32]})
    assert ans == {"chain_id": 1, "address": B5.SENDER.lower(), "head_block": 20_000_005, "read_block": 20_000_005,
                   "head_timestamp": B5.NOW // 1000, "nonce": 12, "receipts": {"0x" + "11" * 32: True, "0x" + "22" * 32: False}}
    assert ("eth_getTransactionCount", [B5.SENDER.lower(), hex(20_000_005)]) in rpc.calls          # nonce AT the reported head
    assert {m for m, _ in rpc.calls} <= WR.PROBE_METHODS
    assert WR.EvmChainProbe(f"https://{B5.RPC_HOST}/v1", [B5.RPC_HOST], allow_network=True, poster=ChainRpc(chain_id=8453))(
        {"address": B5.SENDER, "tx_hashes": []})["chain_id"] == 8453                              # the node's chain, not the request's
    off = ChainRpc()
    with pytest.raises(relay_mod.TransportBlocked, match="NETWORK_NOT_ALLOWED"):
        WR.EvmChainProbe(f"https://{B5.RPC_HOST}/v1", [B5.RPC_HOST], poster=off)({"address": B5.SENDER, "tx_hashes": []})
    assert off.calls == []
    with pytest.raises(relay_mod.TransportBlocked, match="METHOD_FORBIDDEN"):
        probe._rpc("eth_sendRawTransaction", ["0x00"])
    with pytest.raises(ValueError):
        probe({"address": "nope", "tx_hashes": []})
    with pytest.raises(relay_mod.TransportBlocked):
        WR.EvmChainProbe("https://evil.example/v1", [B5.RPC_HOST], allow_network=True, poster=rpc)


def test_stage7_deleverage_uses_one_stable_key_and_the_probe_expires_an_unlanded_attempt(tmp_path, pub):
    rpc = ChainRpc(head=B5.WINDOW.target_block, nonce=10)
    ex, rail, relay = _stage7(tmp_path, rpc=rpc, env=LIVE, relay_env=LIVE)                   # executor + relay disarmed: a PROVEN
    assert not ex.armed() and not relay.armed                                               # reduction still goes (relay I9)
    tele = X.HealthTelemetry("aave_v3", POOL, D("1.21"), B5.NOW)
    r1 = WR.stage7_deleverage(ex, tele, B5.deleverage_plan(intent_key="per-block-20000000"))
    key = WR.deleverage_intent_key(1, B5.SENDER, "aave_v3", POOL, 10)
    assert r1.status == relay_mod.STATE_SENT and r1.decision.intent["intent_key"] == key and key.startswith("hfd.")
    assert r1.transport_result["nonces"] == [10, 11]
    rpc.head = B5.WINDOW.target_block + X.EXPIRY_CONFIRMATIONS                              # confirmed past, nonce unspent, no receipt
    r2 = WR.stage7_deleverage(ex, tele, B5.deleverage_plan(intent_key="per-block-20000002", window=B5._blk(2)))
    assert r2.status == relay_mod.STATE_SENT and r2.decision.intent["intent_key"] == key + ".r1"   # the same key, never a new one
    # the derivation: position, signer, chain and nonce move the key; the caller's key, window and amount never do
    assert len({key, WR.deleverage_intent_key(1, B5.SENDER, "aave_v3", NPM, 10), WR.deleverage_intent_key(1, USER, "aave_v3", POOL, 10),
                WR.deleverage_intent_key(8453, B5.SENDER, "aave_v3", POOL, 10), WR.deleverage_intent_key(1, B5.SENDER, "aave_v3", POOL, 12)}) == 5
    assert WR.deleverage_intent_key(1, B5.SENDER.upper().replace("0X", "0x"), "aave_v3", POOL.upper().replace("0X", "0x"), 10) == key


@pytest.mark.parametrize("mode", ["wrong_chain", "nonce_spent", "receipt_found"])
def test_stage7_deleverage_stays_lookup_first_when_the_chain_does_not_prove_expiry(tmp_path, pub, mode):
    rpc = ChainRpc(head=B5.WINDOW.target_block, nonce=10)
    ex, rail, relay = _stage7(tmp_path, rpc=rpc, env=LIVE)
    tele = X.HealthTelemetry("aave_v3", POOL, D("1.21"), B5.NOW)
    r1 = WR.stage7_deleverage(ex, tele, B5.deleverage_plan())
    assert r1.status == relay_mod.STATE_SENT
    rpc.head = B5.WINDOW.target_block + 5
    if mode == "wrong_chain":
        rpc.chain_id = 8453
    elif mode == "nonce_spent":
        rpc.nonce = 12
    else:
        rpc.found = set(r1.transport_result["tx_hashes"])
    wire = list(relay._poster.calls)
    r2 = WR.stage7_deleverage(ex, tele, B5.deleverage_plan(window=B5._blk(2)))
    assert r2.status != relay_mod.STATE_SENT
    expect = {"wrong_chain": "CHAIN_PROBE_NONCE_UNAVAILABLE",          # no confirmed nonce for THIS chain: refused, lookup first
              "nonce_spent": "PLAN_NONCE_NOT_CONFIRMED",               # attempt 0 landed (nonce moved): a stale plan is never sent
              "receipt_found": "DUPLICATE"}[mode]                      # same key: the executor's own lookup-first
    assert expect in (r2.status + "".join(r2.reasons)) and ex.halted()
    assert relay._poster.calls == wire                                 # nothing new left the process


def test_a_caller_key_alone_is_what_the_executor_refuses(tmp_path, pub):
    ex, _, _ = _stage7(tmp_path, env=LIVE)
    tele = X.HealthTelemetry("aave_v3", POOL, D("1.21"), B5.NOW)
    assert ex.check_and_deleverage(tele, B5.deleverage_plan(intent_key="")).status == "DELEVERAGE_INTENT_KEY_REQUIRED"
    assert WR.stage7_deleverage(ex, tele, B5.deleverage_plan(intent_key="")).status == relay_mod.STATE_SENT


# ----------------------------------------------------------------------------------------------- #548 review P1-1: confirmed nonce
def test_p1_1_a_plan_past_an_in_flight_attempt_is_refused_under_the_same_key_and_the_expired_retry_reuses_it(tmp_path, pub):
    """The runner counts in-flight txs: attempt 0 holds nonces 10, 11 (pending), the next tick's plan arrives at 12, 13. Keyed by the
    plan's own nonces that would be a NEW key with no journal history and both bundles could land. Keyed by the chain's confirmed
    nonce (still 10) it is the same key, and the plan is refused before anything is signed."""
    rpc = ChainRpc(head=B5.WINDOW.target_block, nonce=10)
    ex, rail, relay = _stage7(tmp_path, rpc=rpc, env=LIVE, relay_env=LIVE)
    tele = X.HealthTelemetry("aave_v3", POOL, D("1.21"), B5.NOW)
    key = WR.deleverage_intent_key(1, B5.SENDER, "aave_v3", POOL, 10)
    r0 = WR.stage7_deleverage(ex, tele, B5.deleverage_plan())
    assert r0.status == relay_mod.STATE_SENT and r0.decision.intent["intent_key"] == key and r0.transport_result["nonces"] == [10, 11]
    wire = list(relay._poster.calls)
    ahead = (B5.approve(2500 * 10 ** 6, nonce=12), B5.tx(data=B5.repay_data(), nonce=13))
    r1 = WR.stage7_deleverage(ex, tele, B5.deleverage_plan(txs=ahead, window=B5._blk(1)))
    assert r1.status == "PLAN_NONCE_NOT_CONFIRMED" and "LOOKUP_FIRST" in r1.reasons
    assert r1.transport_result["intent_key"] == key and r1.transport_result["confirmed_nonce"] == 10   # the same key, not a new one
    assert r1.transport_result["plan_nonce"] == 12 and relay._poster.calls == wire and ex.halted()
    # the same nonces again while attempt 0 is unexpired: the same key, the executor answers lookup-first
    r2 = WR.stage7_deleverage(ex, tele, B5.deleverage_plan(window=B5._blk(1)))
    assert r2.status != relay_mod.STATE_SENT and "DUPLICATE" in (r2.status + "".join(r2.reasons)) and relay._poster.calls == wire
    # attempt 0 expires per #568 (head past target + confirmations, nonce unspent, no receipt): the plan at 12, 13 is still refused,
    # and the retry at 10, 11 goes under the same key (attempt 1), pinned to attempt 0's slots
    rpc.head = B5.WINDOW.target_block + X.EXPIRY_CONFIRMATIONS
    assert WR.stage7_deleverage(ex, tele, B5.deleverage_plan(txs=ahead, window=B5._blk(2))).status == "PLAN_NONCE_NOT_CONFIRMED"
    r3 = WR.stage7_deleverage(ex, tele, B5.deleverage_plan(window=B5._blk(2)))
    assert r3.status == relay_mod.STATE_SENT and r3.decision.intent["intent_key"] == key + ".r1"
    assert r3.transport_result["nonces"] == [10, 11]


@pytest.mark.parametrize("probe_case", ["raises", "malformed", "other_address", "not_at_head", "no_probe_on_executor"])
def test_p1_1_no_confirmed_nonce_is_refused_never_a_fallback_to_the_plan_nonces(tmp_path, pub, probe_case):
    rpc = ChainRpc(head=B5.WINDOW.target_block, nonce=10)
    ex, rail, relay = _stage7(tmp_path, rpc=rpc, env=LIVE)
    good = ex._chain_probe

    def probe(req):
        ans = dict(good(req))
        if probe_case == "raises":
            raise ConnectionError("rpc down")
        if probe_case == "malformed":
            ans["nonce"] = "10"
        elif probe_case == "other_address":
            ans["address"] = USER
        elif probe_case == "not_at_head":
            ans["read_block"] = ans["head_block"] - 1
        return ans
    ex._chain_probe = None if probe_case == "no_probe_on_executor" else probe
    wire = list(relay._poster.calls)
    r = WR.stage7_deleverage(ex, X.HealthTelemetry("aave_v3", POOL, D("1.21"), B5.NOW), B5.deleverage_plan())
    assert r.status == "CHAIN_PROBE_NONCE_UNAVAILABLE" and r.transport_result["intent_key"] is None
    assert relay._poster.calls == wire and ex.halted() and "HF_BELOW_EMERGENCY_FLOOR" in r.triggered_by
    # healthy telemetry never reads the chain: the executor's own NO_ACTION
    assert WR.stage7_deleverage(ex, X.HealthTelemetry("aave_v3", POOL, D("1.90"), B5.NOW), B5.deleverage_plan()).status == "NO_ACTION"


# ----------------------------------------------------------------------------------------------- #548 review P1-2: per-protocol shapes
MORPHO, HLEND, PENDLE, HLP = "0x" + "a7" * 20, "0x" + "a8" * 20, "0x" + "a9" * 20, "0x" + "aa" * 20


def rail7p(tmp_path, pins):
    tmp_path.mkdir(parents=True, exist_ok=True)
    return B5.defi.DefiYieldClmmRail(tmp_path / "defi.json", env={"APEX_DEFI_CLMM_LIVE_ARMED": "1"}, halt_path=tmp_path / "GLOBAL_HALT",
                                     max_action_notional_usd=D("100000"), clock_ms=B5.Clock(), contract_allowlist=pins)


def morpho_repay_data(pool_token=TOKEN7, assets=2500 * 10 ** 6, on_behalf=None):
    w = B5._word
    params = w(pool_token) + w(pool_token) + w("0x" + "0d" * 20) + w("0x" + "0e" * 20) + w(86 * 10 ** 16)
    return relay_mod.SEL_MORPHO_REPAY + params + w(assets) + w(0) + w(on_behalf or B5.SENDER) + w(9 * 32) + w(0)


def test_p1_2_morpho_blue_gets_morpho_calls_and_its_deleverage_signs_and_sends(tmp_path, pub):
    rail = rail7p(tmp_path, {"morpho_blue": [MORPHO]})
    kw = WR.stage7_signer_kwargs(rail, tokens=[TOKEN7], max_approval_amount=CAP)
    assert kw["allowed_calls"] == {MORPHO: sorted([relay_mod.SEL_MORPHO_REPAY, relay_mod.SEL_MORPHO_WITHDRAW_COLLATERAL]), TOKEN7: [X.SEL_APPROVE]}
    assert WR.SEL_REPAY not in kw["allowed_calls"][MORPHO] and kw["approval_spenders"] == [MORPHO]
    rpc = ChainRpc(head=B5.WINDOW.target_block, nonce=10)
    ex, _, relay = _stage7(tmp_path, rail=rail, rpc=rpc, env=LIVE,
                           signer=WR.Stage7TxSigner(LS.EvmEip1559Signer(B5.SENDER_KEY, 1, **kw)))
    approve = B5.tx(data=X.SEL_APPROVE + "00" * 12 + MORPHO[2:] + format(2500 * 10 ** 6, "064x"), to=TOKEN7, nonce=10)
    plan = B5.deleverage_plan(txs=(approve, B5.tx(data=morpho_repay_data(), to=MORPHO, nonce=11)))
    r = WR.stage7_deleverage(ex, X.HealthTelemetry("morpho_blue", MORPHO, D("1.21"), B5.NOW), plan)
    assert r.status == relay_mod.STATE_SENT, r                       # signed (Morpho calls allowed) and proven by the relay
    # a signer bound to the old Aave-shaped calls for a Morpho pool is refused at BUILD, never at signing in an emergency
    aave_shaped = _policy(rail, allowed_calls={TOKEN7: [X.SEL_APPROVE], MORPHO: [WR.SEL_REPAY, WR.SEL_WITHDRAW]})
    with pytest.raises(WR.WiringRefused, match="STAGE7_SIGNER_DELEVERAGE_CALLS_MISSING"):
        _stage7(tmp_path / "old", rail=rail7p(tmp_path / "old", {"morpho_blue": [MORPHO]}), signer=signer7(rail, **aave_shaped))


def test_p1_2_hyperlend_gets_aave_calls_and_a_mixed_book_gets_each_protocols_own(tmp_path, pub):
    rail = rail7p(tmp_path, {"hyperlend": [HLEND], "morpho_blue": [MORPHO], "aave_v3": [POOL], "hyperswap_v3": [NPM]})
    kw = WR.stage7_signer_kwargs(rail, tokens=[TOKEN7], max_approval_amount=CAP)
    assert kw["allowed_calls"] == {HLEND: [WR.SEL_REPAY, WR.SEL_WITHDRAW], POOL: [WR.SEL_REPAY, WR.SEL_WITHDRAW],
                                   MORPHO: sorted([relay_mod.SEL_MORPHO_REPAY, relay_mod.SEL_MORPHO_WITHDRAW_COLLATERAL]),
                                   NPM: sorted([X.SEL_DECREASE_LIQUIDITY, X.SEL_COLLECT]), TOKEN7: [X.SEL_APPROVE]}
    assert kw["approval_spenders"] == sorted([HLEND, MORPHO, POOL, NPM])
    assert WR.stage7_reduction_targets(rail, [TOKEN7]) == {"pools": tuple(sorted([HLEND, MORPHO, POOL])), "position_managers": (NPM,),
                                                           "tokens": (TOKEN7,)}
    ex, _, _ = _stage7(tmp_path, rail=rail, signer=WR.Stage7TxSigner(LS.EvmEip1559Signer(B5.SENDER_KEY, 1, **kw)))
    assert ex.signer_address == B5.SENDER.lower()


@pytest.mark.parametrize("proto, addr", [("pendle", PENDLE), ("hlp_vault", HLP)])
def test_p1_2_pendle_and_hlp_vault_are_not_reduction_targets_and_refuse_the_build_without_an_owner_shape(tmp_path, pub, proto, addr):
    rail = rail7p(tmp_path, {"aave_v3": [POOL], proto: [addr]})
    for build in (lambda: WR.stage7_reduction_targets(rail, [TOKEN7]),
                  lambda: WR.stage7_signer_kwargs(rail, tokens=[TOKEN7], max_approval_amount=CAP),
                  lambda: WR.build_stage7_relay(rail, tokens=[TOKEN7], env=LIVE, **relay_kw()),
                  lambda: WR.build_evm_fanout(rail, tokens=[TOKEN7], env=LIVE, root=tmp_path, **fanout_kw())):
        with pytest.raises(WR.WiringRefused) as e:
            build()
        assert e.value.code == "STAGE7_PROTOCOL_NOT_REDUCIBLE" and proto in str(e.value)
    with pytest.raises(WR.WiringRefused, match="STAGE7_PROTOCOL_NOT_REDUCIBLE"):
        _stage7(tmp_path, rail=rail, relay=B5.make_relay(B5.FakeRelay()), signer=B5.Signer())
    assert isinstance(rail.transport, B5.defi.DisarmedNoopTransport)
    # the owner's explicit proven shape: on the signer (and a spender), on the relay's reduction_allowlist, never a relay "pool"
    sel = "0x12345678"
    shapes = {proto: [sel]}
    t = WR.stage7_reduction_targets(rail, [TOKEN7], reduction_shapes=shapes)
    assert t["pools"] == (POOL,) and addr not in t["pools"] + t["position_managers"]
    kw = WR.stage7_signer_kwargs(rail, tokens=[TOKEN7], max_approval_amount=CAP, reduction_shapes=shapes)
    assert kw["allowed_calls"][addr] == [sel] and addr in kw["approval_spenders"]
    relay = WR.build_stage7_relay(rail, tokens=[TOKEN7], env=RELAY_ARMED, reduction_shapes=shapes, **relay_kw())
    assert (addr, sel) in relay.reduction_allowlist and addr not in relay.reduction_targets["pools"]
    signer = WR.Stage7TxSigner(LS.EvmEip1559Signer(B5.SENDER_KEY, 1, **kw))
    with pytest.raises(WR.WiringRefused, match="RELAY_OWNER_REDUCTION_SHAPE_MISSING"):        # a relay that cannot prove it
        _stage7(tmp_path / "m", rail=rail, signer=signer, reduction_shapes=shapes,
                relay=relay_mod.EvmPrivateRelayTransport(env=RELAY_ARMED, reduction_targets=t, **relay_kw()))
    for bad, code in [({"aave_v3": [sel]}, "STAGE7_REDUCTION_SHAPE_BUILT_IN"), ({proto: [WR.SEL_REPAY]}, "STAGE7_REDUCTION_SHAPES_INVALID"),
                      ({proto: sel}, "STAGE7_REDUCTION_SHAPES_INVALID"), ({proto: []}, "STAGE7_REDUCTION_SHAPES_INVALID"),
                      ({"meteora_dlmm": [sel]}, "STAGE7_REDUCTION_SHAPES_INVALID")]:
        with pytest.raises(WR.WiringRefused) as e:
            WR.stage7_reduction_targets(rail, [TOKEN7], reduction_shapes=bad)
        assert e.value.code == code


# ----------------------------------------------------------------------------------------------- #548 review owner notes
def test_fleet_state_dir_override_must_be_absolute(tmp_path):
    assert WR.fleet_state_dir(tmp_path, {F.FLEET_DIR_ENV: str(tmp_path / "x")}) == tmp_path / "x"
    for rel in ("state/mainnet_fleet", "fleet", "./x"):
        with pytest.raises(WR.WiringRefused, match="FLEET_STATE_DIR_NOT_ABSOLUTE"):
            WR.build_fleet_reconciler([], root=tmp_path, env={F.FLEET_DIR_ENV: rel})
    assert WR.status_paths(tmp_path, env={})["fleet_reconcile"] == tmp_path / "state" / "mainnet_fleet"


def test_signed_arm_gate_refuses_every_send_capable_builder_unless_reductions_only(tmp_path, pub, signed_arm):
    signed_arm["armed"] = False
    rail = rail7_(tmp_path)
    builds = {
        "relay": lambda env=RELAY_ARMED, **k: WR.build_stage7_relay(rail, tokens=[TOKEN7], env=env, **k, **relay_kw()),
        "fanout": lambda env=LIVE, **k: WR.build_evm_fanout(rail, tokens=[TOKEN7], env=env, root=tmp_path, **k, **fanout_kw()),
        "deribit": lambda env=LIVE, **k: WR.build_deribit_vol_executor(None, None, None, hl_transport=None, env=env, root=tmp_path, **k),
        "prediction": lambda env=LIVE, **k: WR.build_prediction_arb_executor(None, None, None, env=env, root=tmp_path, **k),
        "stage7": lambda env=LIVE, **k: WR.build_defi_clmm_executor(rail, None, tx_signer=None, eth_call_simulator=None,
                                                                    chain_probe=None, tokens=[TOKEN7], max_approval_amount=CAP,
                                                                    env=env, **k),
    }
    for name, build in builds.items():
        with pytest.raises(WR.WiringRefused, match="MAINNET_SIGNED_ARM_REQUIRED"):
            build()
        assert build(env={}) is None                                                           # not a live mode: nothing built
        with pytest.raises(WR.WiringRefused, match="REQUIRE_SIGNED_ARM_NOT_BOOL"):
            build(require_signed_arm="no")
        with pytest.raises(WR.WiringRefused, match="REDUCTIONS_ONLY_NOT_BOOL"):
            build(reductions_only=1)
    assert WR.build_stage7_relay(rail, tokens=[TOKEN7], env=RELAY_ARMED, require_signed_arm=False, **relay_kw()).armed
    # reductions_only: built without the signed ARMED, every opening flag hidden (executor and relay disarmed), the deleverage still goes
    full = {**RELAY_ARMED, X.STAGE7_ARM_ENV: "1"}
    relay = WR.build_stage7_relay(rail, tokens=[TOKEN7], env=full, reductions_only=True, **relay_kw())
    assert not relay.armed and isinstance(relay._env, WR.ReductionsOnlyEnv) and relay._env.get("APEX_MAINNET_MODE") == LIVE["APEX_MAINNET_MODE"]
    assert set(WR.OPENING_ARM_ENVS).isdisjoint(relay._env) and relay._env.get(X.STAGE7_ARM_ENV) is None
    ex, _, _ = _stage7(tmp_path, rail=rail, relay=relay, env=full, reductions_only=True)
    assert not ex.armed()
    r = ex.execute_open(B5.supply_req(), [B5.tx()], B5.WINDOW)
    assert r.status == "REFUSED" and any(x.startswith("EXECUTOR_DISARMED") for x in r.reasons)
    assert WR.stage7_deleverage(ex, X.HealthTelemetry("aave_v3", POOL, D("1.21"), B5.NOW), B5.deleverage_plan()).status == relay_mod.STATE_SENT


def test_signed_arm_present_reads_the_signed_record_on_this_host(monkeypatch):
    import apex.live.mainnet as MN
    for rec, elsewhere, want in [(None, None, False), ({"host": "other-box"}, "other-box", False), ({"host": HOST}, None, True),
                                 ("not-a-dict", None, False)]:
        monkeypatch.setattr(MN, "armed", lambda rec=rec: rec)
        monkeypatch.setattr(MN, "armed_elsewhere", lambda r=None, elsewhere=elsewhere: elsewhere)
        assert _REAL_SIGNED_ARM() is want

    def boom():
        raise OSError("unreadable")
    monkeypatch.setattr(MN, "armed", boom)
    assert _REAL_SIGNED_ARM() is False
    assert WR.live_mode({}) is False and _REAL_SIGNED_ARM is not WR.signed_arm_present      # the autouse stand-in is in place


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


def test_recoverable_hold_lands_where_the_rail_handler_reads_it_and_openings_are_sized_by_the_clip(tmp_path):
    exp, live = B9._book()

    def dead():
        raise ConnectionError("venue down")
    adapters = [WR.rail_adapter(r, read_positions=(lambda r=r: [p for p in live if p.rail == r]),
                                read_open_orders=(dead if r == HL else list), known_ids=list, env=LIVE) for r in fr.STAGE_RAILS]
    rec = WR.build_fleet_reconciler(adapters, root=tmp_path, env={})
    WR.reconcile_boot(rec, exp, now_ms=B9.NOW, stops_state_dir=None, env={})
    hold = MFW.DurableRailState(WR.status_paths(tmp_path, {})["fleet_reconcile"], HL).hold_path
    assert hold.is_file() and hold.name == f"RAIL_HOLD_{HL}"                                   # recoverable: RAIL_HOLD, not RAIL_HALT
    assert not MFW.DurableRailState(WR.status_paths(tmp_path, {})["fleet_reconcile"], HL).halt_path.exists()
    assert WR.opening_size(rec, HL, D("100"), now_ms=B9.NOW)[0] == 0
    assert WR.opening_size(rec, CEX, D("100"), now_ms=B9.NOW) == (D("100"), WR.fr.FleetReconciler.opening_clip(rec, CEX, now_ms=B9.NOW)[1])
    rec.opening_clip = lambda rail, now_ms: (fr.BREAKER_HALF_OPEN_CLIP, fr.SLIPPAGE_BREAKER_HALF_OPEN)
    assert WR.opening_size(rec, CEX, D("100"), now_ms=B9.NOW) == (D("25.00"), fr.SLIPPAGE_BREAKER_HALF_OPEN)
    for bad in (100.0, True, D("NaN"), D("-1"), "100"):
        assert WR.opening_size(rec, CEX, bad, now_ms=B9.NOW) == (D(0), "SIZE_INVALID")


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
    ex = WR.build_deribit_vol_executor(rail, B5.FakeDeribit(), B5.FakeHedgeRouter(), hl_transport=HLT(ch()), env=LIVE, root=root,
                                       mainnet_cfg=CFG)
    pub.flush()
    out = json.loads(_req(server, "/api/live/stage5_7", headers={"X-APEX-Token": TOKEN})[1])
    assert out["status"] == "OK" and out["rails"][0]["state"] == "DISARMED" and ex.armed() is False


def spot(total):
    return {"balances": [{"coin": "USDC", "total": "5"}] + ([{"coin": "HYPE", "total": total}] if total is not None else [])}


def _inp(**kw):
    base = dict(positions={}, quotes={"HYPE": br.Quote(D("29"), D("31"), 0)}, equity_usd=D("1000"),
                capital_usd={br.CARRY_STRATEGY_ID: D("1000")}, spot_held_frac=D("0.9"))
    base.update(kw)
    return br.BridgeInputs(**base)


def test_carry_spot_held_frac_is_read_every_cycle_and_unknown_holds_hype():
    answers = [spot("10"), spot("4"), RuntimeError("down")]
    hl = HLT(lambda body: answers.pop(0))
    reader = P.HypeSpotHeldFracReader.from_transport(hl)
    inp = _inp()
    assert WR.with_spot_held_frac(inp, reader).spot_held_frac == D("0.3")
    assert WR.with_spot_held_frac(inp, reader).spot_held_frac == D("0.12")                   # re-read, not cached
    assert WR.with_spot_held_frac(inp, reader).spot_held_frac is None                         # unreadable: None, never last value
    assert WR.with_spot_held_frac(_inp(quotes={}, capital_usd={}), reader).spot_held_frac is None
    snap = br.TargetSnapshot(strategy_id=br.CARRY_STRATEGY_ID, state="FRESH", weights={"BTC": D("0.1")}, hedge_frac=D("0.5"))
    w, why = br.hedge_weights(snap, None)
    assert w is None and "unread" in why


class Bridge:
    def __init__(self):
        self.seen = []

    def plan(self, i, flags, now_ms):
        self.seen.append(i)
        return "PLAN"


def test_carry_planner_passes_venue_reconciled_positions_and_their_read_time_every_cycle():
    hl = HLT(lambda body: spot("10"))
    reads = [({br.CARRY_STRATEGY_ID: {"BTC": D("0.5")}}, 1_000), ({br.CARRY_STRATEGY_ID: {"BTC": D("0.4")}}, 2_000),
             RuntimeError("venue down"), ({}, 3_000.0)]

    def positions():
        r = reads.pop(0)
        if isinstance(r, Exception):
            raise r
        return r
    b = Bridge()
    planner = WR.build_carry_planner(b, spot_reader=P.HypeSpotHeldFracReader.from_transport(hl), positions_reader=positions)
    stale = {br.CARRY_STRATEGY_ID: {"BTC": D("9")}}
    for _ in range(4):
        assert planner.plan(_inp(positions=stale), br.BridgeFlags(), 5_000) == "PLAN"
    assert [(s.positions, s.positions_ms) for s in b.seen[:2]] == [({br.CARRY_STRATEGY_ID: {"BTC": D("0.5")}}, 1_000),
                                                                  ({br.CARRY_STRATEGY_ID: {"BTC": D("0.4")}}, 2_000)]
    assert [(s.positions, s.positions_ms) for s in b.seen[2:]] == [(stale, None), (stale, None)]   # unread / float ms: B8 never escalates
    assert all(s.spot_held_frac == D("0.3") for s in b.seen)


@pytest.mark.parametrize("kw, code", [
    (dict(positions_reader=None), "BRIDGE_POSITIONS_READER_REQUIRED"),
    (dict(positions_reader={"BTC": 1}), "BRIDGE_POSITIONS_READER_REQUIRED"),
    (dict(spot_reader=lambda mid, cap: D("0.1")), "HYPE_SPOT_READER_REQUIRED"),
    (dict(bridge=object()), "BRIDGE_REQUIRED"),
])
def test_carry_planner_without_its_readers_is_refused_at_build(kw, code):
    base = dict(bridge=Bridge(), spot_reader=P.HypeSpotHeldFracReader.from_transport(HLT(spot("1"))), positions_reader=lambda: ({}, 1))
    base.update(kw)
    with pytest.raises(WR.WiringRefused) as e:
        WR.build_carry_planner(base.pop("bridge"), **base)
    assert e.value.code == code

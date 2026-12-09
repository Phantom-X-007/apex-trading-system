"""Wave 60 PR-B2 (Lane B): MultiBuilderRelayFanout over the Wave 52 private-relay transports, plus CLI smoke checks of the
additive V3 / RedStone Atom deploy and seal kit (mev_bot/v3/deploy_v3_and_atom.mjs, mev_bot/v3/verify_v3_seal.mjs).

Every network call goes to an injected fake poster keyed by relay host; nothing touches a real relay, RPC or key.
"""
from __future__ import annotations

import ast
import base64
import json
import os
import shutil
import subprocess
import threading
import time
import urllib.parse
from decimal import Decimal
from pathlib import Path

import pytest
from eth_account import Account

from apex.live import onchain_relay_transports as T

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "apex" / "live" / "onchain_relay_transports.py"
NODE = shutil.which("node")

EVM_RPC_HOST = "rpc.evm-provider.example"
EVM_RPC = f"https://{EVM_RPC_HOST}/v1"
SENDER_KEY = "0x" + "12" * 32                                        # test-only key: I11 classes legs by the recovered signer
SENDER = Account.from_key(SENDER_KEY).address.lower()


def signed_evm_tx(nonce: int = 0, *, legacy: bool = False, key: str = SENDER_KEY) -> str:
    tx = {"nonce": nonce, "gas": 200_000, "to": "0xaAaAaAaaAaAaAaaAaAAAAAAAAaaaAaAaAaaAaaAa", "value": 0, "data": b"", "chainId": 1}
    tx.update(gasPrice=20 * 10 ** 9) if legacy else tx.update(type=2, maxFeePerGas=30 * 10 ** 9, maxPriorityFeePerGas=10 ** 9)
    return "0x" + Account.sign_transaction(tx, key).raw_transaction.hex().removeprefix("0x")


TX_1559 = signed_evm_tx(0)
FB_SIG = "0x" + "34" * 20 + ":0x" + "56" * 65
GAS_FEES_WEI = "1000000000000000"
BUILDERS = ("flashbots", "titan", "beaverbuild", "buildernet")
HOST = {n: urllib.parse.urlsplit(u).hostname for n, u in T.ETHEREUM_BUILDER_RELAYS.items()}

SOL_RPC_HOST = "jito-rpc.solana-provider.example"
SOL_RPC = f"https://{SOL_RPC_HOST}/"
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"

SUI_SENDER = "0x" + "ab" * 32
SUI_SHIO = "sui-shio.provider.example"
SUI_FULLNODE = "sui-mainnet.provider.example"


def b58encode(data: bytes) -> str:
    n = int.from_bytes(data, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    return "1" * (len(data) - len(data.lstrip(b"\x00"))) + out


FEE_PAYER = b58encode(bytes(range(1, 33)))


def sol_b64(tag: int = 1) -> str:
    sig = bytes((tag + i) % 255 + 1 for i in range(64))
    return base64.b64encode(b"\x01" + sig + b"\x01\x00\x01\x02" + bytes(range(1, 33)) + bytes([tag]) * 72).decode()


class HostRelay:
    """Fake poster: answers JSON-RPC by (host, method). An answer may be a value, a callable(req), an Exception or (status, raw).
    `delays` (host -> seconds) and `barrier_method` (all legs must arrive concurrently) exercise the race."""

    def __init__(self, answers=None, delays=None, barrier_method=None, barrier_parties=0):
        self.answers = {}
        for key, ans in (answers or {}).items():
            self.answers[key] = ans
        self.delays = dict(delays or {})
        self.calls = []
        self._lock = threading.Lock()
        self._barrier = threading.Barrier(barrier_parties, timeout=10) if barrier_method else None
        self._barrier_method = barrier_method

    def __call__(self, url, body, headers):
        host = urllib.parse.urlsplit(url).hostname
        req = json.loads(body.decode())
        with self._lock:
            self.calls.append((host, req, dict(headers)))
        if self._barrier is not None and req["method"] == self._barrier_method:
            self._barrier.wait()                          # BrokenBarrierError unless every leg is in flight at once
        if host in self.delays and req["method"] in ("eth_sendBundle", "sendBundle", "sui_executeTransactionBlock"):
            time.sleep(self.delays[host])
        ans = self.answers.get((host, req["method"]), self.answers.get(req["method"]))
        if callable(ans) and not isinstance(ans, type):
            ans = ans(req)
        if isinstance(ans, Exception):
            raise ans
        if isinstance(ans, tuple):
            return ans
        return 200, json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": ans}).encode()

    def methods(self, method=None):
        with self._lock:
            return [(h, r["method"]) for h, r, _ in self.calls if method is None or r["method"] == method]


def evm_answers():
    return {
        "eth_callBundle": {"results": [{"txHash": "0x" + "01" * 32, "gasUsed": 21000}], "totalGasUsed": 21000, "gasFees": GAS_FEES_WEI},
        "eth_getBalance": hex(10 ** 18),
        "eth_sendBundle": lambda req: {"bundleHash": "0x" + "ef" * 32} if req["params"][0]["txs"] else None,
        "eth_cancelBundle": None,
    }


def evm_fanout(relay, tmp_path, env=None, **kw):
    params = dict(balance_rpc_url=EVM_RPC, balance_rpc_allowed_hosts=[EVM_RPC_HOST], sender_address=SENDER,
                  min_gas_balance_wei=10 ** 17, auth_signer=lambda body: FB_SIG,
                  env={"APEX_EVM_PRIVATE_RELAY_LIVE_ARMED": "1"} if env is None else env, allow_network=True, poster=relay,
                  global_halt_path=str(tmp_path / "GLOBAL_HALT"))
    params.update(kw)
    return T.MultiBuilderRelayFanout.for_ethereum_builders(**params)


def evm_build(fan):
    return fan.build_bundle([TX_1559], target_block=20_000_000, min_timestamp=0, max_timestamp=60)


# ===================================================================================================== posture
def test_module_stays_not_live_capable_and_float_free_with_bounded_pool():
    assert T.LIVE_ORDER_CAPABLE is False
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    assert [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, float)] == []
    assert T.MAX_FANOUT_BUILDERS == 8
    for name in ("MultiBuilderRelayFanout", "FanoutResult", "BuilderOutcome", "global_halt_present"):
        assert name in T.__all__
    # the pool is always bounded: every ThreadPoolExecutor(...) call passes max_workers
    pools = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "ThreadPoolExecutor"]
    assert pools and all(any(k.arg == "max_workers" for k in p.keywords) for p in pools)


def test_existing_transports_unchanged_defaults():
    assert T.JITO_BLOCK_ENGINE_HOSTS == frozenset({"frankfurt.mainnet.block-engine.jito.wtf", "amsterdam.mainnet.block-engine.jito.wtf",
                                                   "ny.mainnet.block-engine.jito.wtf"})
    assert T.EVM_CHAINS["ethereum"]["default_relay_hosts"] == ("relay.flashbots.net",)
    assert "tokyo.mainnet.block-engine.jito.wtf" in T.JITO_NON_OPTIMAL_HOSTS


# ===================================================================================================== construction
def test_constructor_rejects_bad_builder_sets(tmp_path):
    relay = HostRelay(evm_answers())
    fan = evm_fanout(relay, tmp_path)
    assert fan.builder_names == BUILDERS and fan.primary == "flashbots" and fan.max_workers == 4
    legs = [(n, fan.transport(n)) for n in BUILDERS]
    with pytest.raises(T.TransportBlocked) as e:
        T.MultiBuilderRelayFanout([])
    assert e.value.code == "FANOUT_BUILDERS_INVALID"
    with pytest.raises(T.TransportBlocked) as e:
        T.MultiBuilderRelayFanout([("a", legs[0][1]), ("b", legs[0][1])])
    assert e.value.code == "FANOUT_TRANSPORT_INVALID"
    with pytest.raises(T.TransportBlocked) as e:
        T.MultiBuilderRelayFanout([("Bad Name", legs[0][1])])
    assert e.value.code == "FANOUT_BUILDER_NAME_INVALID"
    with pytest.raises(T.TransportBlocked) as e:
        T.MultiBuilderRelayFanout(legs, max_workers=9)
    assert e.value.code == "FANOUT_MAX_WORKERS_INVALID"
    with pytest.raises(T.TransportBlocked) as e:
        T.MultiBuilderRelayFanout(legs, simulation_mode="none")
    assert e.value.code == "FANOUT_SIMULATION_MODE_INVALID"
    jito = T.MultiBuilderRelayFanout.for_jito_regions(simulation_rpc_url=SOL_RPC, simulation_allowed_hosts=[SOL_RPC_HOST],
                                                      fee_payer=FEE_PAYER, max_tip_lamports=10 ** 6, min_balance_lamports=0)
    with pytest.raises(T.TransportBlocked) as e:
        T.MultiBuilderRelayFanout([legs[0], ("fra", jito.transport("frankfurt"))])
    assert e.value.code == "FANOUT_MIXED_VENUES"
    hyper = T.EvmPrivateRelayTransport(chain="hyperevm", relay_url="https://relay.hyper.example", relay_allowed_hosts=["relay.hyper.example"],
                                       balance_rpc_url=EVM_RPC, balance_rpc_allowed_hosts=[EVM_RPC_HOST], sender_address=SENDER,
                                       min_gas_balance_wei=0)
    with pytest.raises(T.TransportBlocked) as e:
        T.MultiBuilderRelayFanout([legs[0], ("hyper", hyper)])
    assert e.value.code == "FANOUT_MIXED_CHAINS"
    twin = T.EvmPrivateRelayTransport(chain="ethereum", relay_url="https://rpc.titanbuilder.xyz/", relay_allowed_hosts=[HOST["titan"]],
                                      balance_rpc_url=EVM_RPC, balance_rpc_allowed_hosts=[EVM_RPC_HOST], sender_address=SENDER,
                                      min_gas_balance_wei=0)
    with pytest.raises(T.TransportBlocked) as e:
        T.MultiBuilderRelayFanout([("titan", legs[1][1]), ("titan2", twin)])
    assert e.value.code == "FANOUT_DUPLICATE_HOST"
    with pytest.raises(T.TransportBlocked) as e:
        T.MultiBuilderRelayFanout(legs * 3)
    assert e.value.code == "FANOUT_BUILDERS_INVALID"


def test_factory_allowlist_is_explicit_and_ssrf_guard_still_applies(tmp_path):
    relay = HostRelay(evm_answers())
    with pytest.raises(T.TransportBlocked) as e:
        evm_fanout(relay, tmp_path, builders={"rogue": "https://builder.rogue.example"})
    assert e.value.code == "RELAY_HOST_NOT_ALLOWLISTED"
    fan = evm_fanout(relay, tmp_path, builders={"titan": T.ETHEREUM_BUILDER_RELAYS["titan"], "custom": "https://builder.custom.example"},
                     extra_allowed_hosts=["builder.custom.example"])
    assert fan.builder_names == ("titan", "custom")
    for bad in ("http://builder.custom.example", "https://127.0.0.1", "https://builder.custom.example:8443"):
        with pytest.raises(T.TransportBlocked):
            evm_fanout(relay, tmp_path, builders={"custom": bad}, extra_allowed_hosts=["builder.custom.example", "127.0.0.1"])
    assert relay.calls == []
    assert fan.transport("titan")._cancel_style == "eth_cancelBundle"
    assert evm_fanout(relay, tmp_path).transport("buildernet")._cancel_style == "empty_replacement"


# ===================================================================================================== race and first win
def test_deterministic_bundle_id_shared_by_every_builder(tmp_path):
    fan = evm_fanout(HostRelay(evm_answers()), tmp_path)
    b = evm_build(fan)
    assert all(fan.transport(n).bundle_state(b.bundle_id) == "BUILT" for n in BUILDERS)
    assert fan.fanout_state(b.bundle_id) == "BUILT"
    assert evm_build(fan).bundle_id == b.bundle_id                       # rebuild is idempotent (lookup first)


def test_concurrent_race_first_win_and_latency_capture(tmp_path):
    delays = {HOST["titan"]: 0.0, HOST["buildernet"]: 0.15, HOST["beaverbuild"]: 0.3, HOST["flashbots"]: 0.45}
    relay = HostRelay(evm_answers(), delays=delays, barrier_method="eth_sendBundle", barrier_parties=4)
    fan = evm_fanout(relay, tmp_path)
    b = evm_build(fan)
    sim = fan.simulate(b.bundle_id)
    assert sim.status == "SIMULATED_OK" and sim.accepted_builders == BUILDERS
    assert relay.methods("eth_callBundle") == [(HOST["flashbots"], "eth_callBundle")]   # primary simulates once
    for n in BUILDERS[1:]:
        assert sim.outcome(n).code == "SIMULATION_ADOPTED"
        assert fan.transport(n)._get(b.bundle_id).detail["simulation"]["adopted_from"] == "flashbots"
    res = fan.send(b.bundle_id)
    assert res.status == "SENT" and res.code == "FANOUT_ACCEPTED" and not res.partial_failure
    assert res.first_accepted_builder == "titan"
    assert set(res.accepted_builders) == set(BUILDERS) and res.accepted_builders[0] == "titan"
    lat = {n: res.outcome(n).latency_ms for n in BUILDERS}
    assert all(isinstance(v, Decimal) and v > 0 for v in lat.values())
    assert lat["titan"] < lat["buildernet"] < lat["beaverbuild"] < lat["flashbots"]
    assert res.first_accepted_latency_ms == lat["titan"]
    assert sorted(res.outcome(n).completion_rank for n in BUILDERS) == [1, 2, 3, 4]
    assert res.outcome("titan").completion_rank == 1
    # No wall-clock bound here (it flaked on a loaded runner): HostRelay's 4-party barrier on eth_sendBundle only releases once all
    # four legs are in flight at the same time, so a sequential fan-out would deadlock the barrier and fail above, not run slowly.
    sends = [r for h, r, _ in relay.calls if r["method"] == "eth_sendBundle"]
    assert {h for h, m in relay.methods("eth_sendBundle")} == {HOST[n] for n in BUILDERS}
    assert len({json.dumps(r["params"], sort_keys=True) for r in sends}) == 1    # byte-identical bundle to every builder
    assert all(r["params"][0]["revertingTxHashes"] == [] for r in sends)
    assert all(fan.transport(n).bundle_state(b.bundle_id) == "SENT" for n in BUILDERS)
    d = res.to_dict()
    assert d["first_accepted_builder"] == "titan" and isinstance(d["builders"][0]["latency_ms"], str)


def test_second_send_is_refused_without_network(tmp_path):
    relay = HostRelay(evm_answers())
    fan = evm_fanout(relay, tmp_path)
    b = evm_build(fan)
    fan.simulate(b.bundle_id)
    assert fan.send(b.bundle_id).status == "SENT"
    n_calls = len(relay.calls)
    again = fan.send(b.bundle_id)
    assert (again.status, again.code) == ("BLOCKED", "DUPLICATE_FANOUT_REFUSED")
    assert len(relay.calls) == n_calls and not again.network_called


def test_partial_builder_failure_is_tolerated_and_audited(tmp_path):
    answers = evm_answers()
    answers[(HOST["titan"], "eth_sendBundle")] = (200, json.dumps({"jsonrpc": "2.0", "id": 1,
                                                                    "error": {"code": -32000, "message": "bundle rejected"}}).encode())
    answers[(HOST["beaverbuild"], "eth_sendBundle")] = ConnectionResetError("reset after write")
    relay = HostRelay(answers)
    fan = evm_fanout(relay, tmp_path)
    b = evm_build(fan)
    fan.simulate(b.bundle_id)
    res = fan.send(b.bundle_id)
    assert res.status == "SENT" and res.code == "FANOUT_ACCEPTED_PARTIAL" and res.partial_failure
    assert set(res.accepted_builders) == {"flashbots", "buildernet"}
    assert res.failed_builders == ("titan",) and res.unconfirmed_builders == ("beaverbuild",)
    assert res.outcome("titan").status == "SEND_FAILED" and res.outcome("beaverbuild").status == "SEND_UNCONFIRMED"
    assert res.first_accepted_builder in {"flashbots", "buildernet"}
    assert fan.fanout_state(b.bundle_id) == "SENT"


def test_all_builders_failing_is_terminal(tmp_path):
    answers = evm_answers()
    answers["eth_sendBundle"] = (200, json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "no"}}).encode())
    relay = HostRelay(answers)
    fan = evm_fanout(relay, tmp_path)
    b = evm_build(fan)
    fan.simulate(b.bundle_id)
    res = fan.send(b.bundle_id)
    assert (res.status, res.code) == ("SEND_FAILED", "FANOUT_ALL_FAILED") and res.first_accepted_builder is None
    assert fan.send(b.bundle_id).code == "DUPLICATE_FANOUT_REFUSED"


def test_leg_that_never_reached_the_wire_releases_the_claim(tmp_path):
    env = {"APEX_EVM_PRIVATE_RELAY_LIVE_ARMED": "1"}
    relay = HostRelay(evm_answers())
    fan = evm_fanout(relay, tmp_path, env=env)
    b = evm_build(fan)
    assert fan.simulate(b.bundle_id).status == "SIMULATED_OK"
    env["APEX_EVM_PRIVATE_RELAY_LIVE_ARMED"] = "0"                      # disarmed after the simulation
    blocked = fan.send(b.bundle_id)
    assert (blocked.status, blocked.code) == ("BLOCKED", "NOT_ARMED") and relay.methods("eth_sendBundle") == []
    assert fan.fanout_state(b.bundle_id) == "SIMULATED_OK"
    env["APEX_EVM_PRIVATE_RELAY_LIVE_ARMED"] = "1"
    assert fan.send(b.bundle_id).status == "SENT"


# ===================================================================================================== simulation gate
def test_send_requires_a_passing_simulation(tmp_path):
    answers = evm_answers()
    answers["eth_callBundle"] = {"results": [{"txHash": "0x" + "01" * 32, "gasUsed": 21000, "revert": "0x"}], "gasFees": "1"}
    relay = HostRelay(answers)
    fan = evm_fanout(relay, tmp_path)
    b = evm_build(fan)
    unsimulated = fan.send(b.bundle_id)
    assert unsimulated.code == "SIMULATION_REQUIRED" and relay.calls == []
    sim = fan.simulate(b.bundle_id)
    assert sim.status == "SIMULATION_FAILED" and sim.code == "SIMULATION_REVERTED"
    assert all(sim.outcome(n).code == "PRIMARY_SIMULATION_NOT_OK" for n in BUILDERS[1:])
    # W62 A-7 review (F2): a definite verdict on the identical bytes latches every leg and the fanout
    assert all(fan.transport(n).bundle_state(b.bundle_id) == "SIMULATION_FAILED" for n in BUILDERS[1:])
    res = fan.send(b.bundle_id)
    assert (res.status, res.code) == ("BLOCKED", "STATE_SIMULATION_FAILED")
    assert relay.methods("eth_sendBundle") == [] and relay.methods("eth_getBalance") == []


def test_all_mode_sends_only_to_builders_that_passed_and_never_revives_a_failure(tmp_path):
    answers = evm_answers()
    answers[(HOST["beaverbuild"], "eth_callBundle")] = (200, json.dumps({"jsonrpc": "2.0", "id": 1,
                                                                          "error": {"code": -32601, "message": "method not found"}}).encode())
    relay = HostRelay(answers)
    fan = evm_fanout(relay, tmp_path, simulation_mode="all")
    b = evm_build(fan)
    sim = fan.simulate(b.bundle_id)
    assert sim.status == "SIMULATED_OK" and set(sim.accepted_builders) == {"flashbots", "titan", "buildernet"}
    assert len(relay.methods("eth_callBundle")) == 4
    res = fan.send(b.bundle_id)
    assert res.status == "SENT"
    assert {h for h, _ in relay.methods("eth_sendBundle")} == {HOST["flashbots"], HOST["titan"], HOST["buildernet"]}
    assert res.outcome("beaverbuild").code == "SIMULATION_REQUIRED" and res.outcome("beaverbuild").latency_ms is None
    assert fan.transport("beaverbuild").bundle_state(b.bundle_id) == "BUILT"
    # W62 A-7 review (F2): a definite failing verdict from ANY builder is terminal for the identical bytes (never sent)
    answers2 = evm_answers()
    answers2[(HOST["flashbots"], "eth_callBundle")] = {"error": "execution reverted"}
    relay2 = HostRelay(answers2)
    fan2 = evm_fanout(relay2, tmp_path, simulation_mode="all")
    b2 = evm_build(fan2)
    assert fan2.simulate(b2.bundle_id).status == "SIMULATION_FAILED"
    assert fan2.send(b2.bundle_id).code == "STATE_SIMULATION_FAILED" and relay2.methods("eth_sendBundle") == []
    assert {fan2.transport(n).bundle_state(b2.bundle_id) for n in BUILDERS} == {"SIMULATION_FAILED"}


# ===================================================================================================== halts
def test_global_halt_refuses_simulate_and_send_without_network(tmp_path):
    relay = HostRelay(evm_answers())
    fan = evm_fanout(relay, tmp_path)
    b = evm_build(fan)
    assert fan.simulate(b.bundle_id).status == "SIMULATED_OK"
    calls = len(relay.calls)
    (tmp_path / "GLOBAL_HALT").write_text("{}", encoding="utf-8")
    res = fan.send(b.bundle_id)
    assert (res.status, res.code) == ("BLOCKED", "GLOBAL_HALT") and len(relay.calls) == calls
    assert fan.simulate(b.bundle_id).code == "GLOBAL_HALT"
    assert fan.posture()["global_halt_present"] is True
    assert fan.fanout_state(b.bundle_id) == "SIMULATED_OK"


def test_global_halt_probe_fails_closed(tmp_path, monkeypatch):
    assert T.global_halt_present(str(tmp_path / "absent")) is False
    (tmp_path / "dir").mkdir()
    assert T.global_halt_present(str(tmp_path / "dir")) is True

    def denied(_path, *a, **k):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(T.os, "stat", denied)
    assert T.global_halt_present(str(tmp_path / "absent")) is True


def test_transport_halt_and_fanout_halt_block_openings(tmp_path):
    relay = HostRelay(evm_answers())
    fan = evm_fanout(relay, tmp_path)
    b = evm_build(fan)
    fan.simulate(b.bundle_id)
    calls = len(relay.calls)
    fan.transport("beaverbuild").halt("builder incident")
    res = fan.send(b.bundle_id)
    assert (res.status, res.code) == ("BLOCKED", "TRANSPORT_HALTED")
    assert res.builders[0].detail["halted_builders"] == ["beaverbuild"] and len(relay.calls) == calls
    fan2 = evm_fanout(HostRelay(evm_answers()), tmp_path)
    b2 = evm_build(fan2)
    fan2.simulate(b2.bundle_id)
    h = fan2.halt("operator")
    assert h.status == "HALTED" and all(fan2.transport(n).halted for n in BUILDERS) and fan2.halted
    assert fan2.send(b2.bundle_id).code == "HALTED"


def test_halt_during_flight_stops_legs_not_yet_on_the_wire(tmp_path):
    gate = threading.Event()
    answers = evm_answers()

    def slow_balance(req):
        gate.wait(5)
        return hex(10 ** 18)

    answers[(EVM_RPC_HOST, "eth_getBalance")] = slow_balance
    relay = HostRelay(answers)
    fan = evm_fanout(relay, tmp_path)
    b = evm_build(fan)
    fan.simulate(b.bundle_id)
    out = {}
    th = threading.Thread(target=lambda: out.setdefault("r", fan.send(b.bundle_id)))
    th.start()
    time.sleep(0.2)
    fan.halt("mid-flight")
    gate.set()
    th.join(10)
    res = out["r"]
    assert relay.methods("eth_sendBundle") == [] and res.accepted_builders == ()
    assert all(res.outcome(n).code in ("HALTED", "HALTED_BEFORE_WIRE") for n in BUILDERS)


def test_risk_reducing_send_follows_i9_under_global_halt(tmp_path):
    to, sel = "0xaAaAaAaaAaAaAaaAaAAAAAAAAaaaAaAaAaaAaaAa", "0x573ade81"             # W62 C1: a PROVEN reduction (I9)
    raw = "0x" + Account.sign_transaction({"type": 2, "chainId": 1, "nonce": 0, "gas": 200_000, "to": to, "value": 0,
                                           "data": bytes.fromhex(sel[2:]) + bytes(12) + bytes.fromhex("c3" * 20) + (1).to_bytes(32, "big")
                                           + (2).to_bytes(32, "big") + bytes(12) + bytes.fromhex(SENDER[2:]), "maxFeePerGas": 30 * 10 ** 9,
                                           "maxPriorityFeePerGas": 10 ** 9}, SENDER_KEY).raw_transaction.hex().removeprefix("0x")
    relay = HostRelay(evm_answers())
    fan = evm_fanout(relay, tmp_path, reduction_targets={"pools": [to]})
    b = fan.build_bundle([raw], target_block=20_000_000, min_timestamp=0, max_timestamp=60)
    fan.simulate(b.bundle_id)
    (tmp_path / "GLOBAL_HALT").write_text("{}", encoding="utf-8")
    fan.halt("flatten")
    assert fan.send(b.bundle_id).code == "HALTED"
    res = fan.send(b.bundle_id, risk_reducing=True)                    # an unwind is never blocked by a halt latch
    assert res.status == "SENT"
    with pytest.raises(T.TransportBlocked):
        fan.send(b.bundle_id, risk_reducing="yes")


# ===================================================================================================== cancel
def test_cancel_fans_out_to_every_builder_even_while_halted(tmp_path):
    relay = HostRelay(evm_answers())
    fan = evm_fanout(relay, tmp_path)
    b = evm_build(fan)
    fan.simulate(b.bundle_id)
    assert fan.send(b.bundle_id).status == "SENT"
    (tmp_path / "GLOBAL_HALT").write_text("{}", encoding="utf-8")
    fan.halt("kill switch")
    res = fan.cancel(b.bundle_id, "kill switch")
    assert (res.status, res.code) == ("CANCELLED", "CANCELLED_ALL_BUILDERS")
    assert all(res.outcome(n).code == "CANCELLED_LOCAL_AND_REMOTE" for n in BUILDERS)
    cancels = relay.methods("eth_cancelBundle")
    assert {h for h, _ in cancels} == {HOST["flashbots"], HOST["titan"], HOST["beaverbuild"]}
    empty = [r for h, r, _ in relay.calls if h == HOST["buildernet"] and r["method"] == "eth_sendBundle" and r["params"][0]["txs"] == []]
    assert len(empty) == 1                                             # BuilderNet: empty replacement
    assert all(fan.transport(n).bundle_state(b.bundle_id) == "CANCELLED" for n in BUILDERS)
    assert fan.send(b.bundle_id, risk_reducing=True).code == "CANCELLED"


def test_cancel_partial_remote_failure_still_latches_everywhere(tmp_path):
    answers = evm_answers()
    answers[(HOST["titan"], "eth_cancelBundle")] = OSError("connect failed")
    relay = HostRelay(answers)
    fan = evm_fanout(relay, tmp_path)
    b = evm_build(fan)
    fan.simulate(b.bundle_id)
    fan.send(b.bundle_id)
    res = fan.cancel(b.bundle_id)
    assert res.code == "CANCELLED_REMOTE_PENDING" and res.unconfirmed_builders == ("titan",)
    assert res.outcome("titan").code == "CANCELLED_LOCAL_REMOTE_PENDING"
    assert all(fan.transport(n).bundle_state(b.bundle_id) == "CANCELLED" for n in BUILDERS)
    relay.answers[(HOST["titan"], "eth_cancelBundle")] = None          # retried on the next cancel
    assert fan.cancel(b.bundle_id).code == "CANCELLED_ALL_BUILDERS"


def test_cancel_latches_every_builder_locally_before_any_remote_cancel(tmp_path):
    relay = HostRelay(evm_answers())
    fan = evm_fanout(relay, tmp_path, max_workers=1)                   # one worker: remote cancels run strictly one by one
    b = evm_build(fan)
    fan.simulate(b.bundle_id)
    assert fan.send(b.bundle_id).status == "SENT"
    seen = []

    def on_cancel(req):
        seen.append(tuple(fan.transport(n).bundle_state(b.bundle_id) for n in BUILDERS))
        return None

    relay.answers["eth_cancelBundle"] = on_cancel
    res = fan.cancel(b.bundle_id)
    assert res.code == "CANCELLED_ALL_BUILDERS"
    assert seen and all(s == ("CANCELLED",) * len(BUILDERS) for s in seen)


def test_hung_leg_hits_the_fanout_deadline_and_is_never_resent(tmp_path):
    relay = HostRelay(evm_answers(), delays={HOST["beaverbuild"]: 1.5})
    fan = evm_fanout(relay, tmp_path, fanout_timeout_s=Decimal("0.3"))
    assert fan.fanout_timeout_s == Decimal("0.3")
    b = evm_build(fan)
    fan.simulate(b.bundle_id)
    t0 = time.monotonic()
    res = fan.send(b.bundle_id)
    assert time.monotonic() - t0 < 1.45                                 # returned at the deadline, not after the 1.5 s hung leg
    assert res.status == "SENT" and res.code == "FANOUT_ACCEPTED_PARTIAL"
    hung = res.outcome("beaverbuild")
    assert (hung.status, hung.code) == ("SEND_UNCONFIRMED", "FANOUT_SEND_TIMEOUT")   # may have reached the wire: never resend
    assert "beaverbuild" in res.unconfirmed_builders
    assert fan.send(b.bundle_id).code == "DUPLICATE_FANOUT_REFUSED"


def test_fanout_timeout_validation_and_default(tmp_path):
    relay = HostRelay(evm_answers())
    assert evm_fanout(relay, tmp_path).fanout_timeout_s == Decimal(2 * T.DEFAULT_TIMEOUT_S + 5)
    for bad in (0.5, True, Decimal("0"), Decimal("300.01"), Decimal("NaN"), "10"):
        with pytest.raises(T.TransportBlocked) as e:
            evm_fanout(relay, tmp_path, fanout_timeout_s=bad)
        assert e.value.code == "FANOUT_TIMEOUT_INVALID", bad


def test_fanout_refuses_builders_with_different_senders(tmp_path):
    relay = HostRelay(evm_answers())
    fan = evm_fanout(relay, tmp_path)
    other = T.EvmPrivateRelayTransport(chain="ethereum", relay_url="https://rpc.titanbuilder.xyz/", relay_allowed_hosts=[HOST["titan"]],
                                       balance_rpc_url=EVM_RPC, balance_rpc_allowed_hosts=[EVM_RPC_HOST],
                                       sender_address="0x" + "99" * 20, min_gas_balance_wei=0)
    with pytest.raises(T.TransportBlocked) as e:
        T.MultiBuilderRelayFanout([("flashbots", fan.transport("flashbots")), ("titan", other)])
    assert e.value.code == "FANOUT_MIXED_SENDERS"


def test_wire_rejection_after_a_concurrent_cancel_is_not_reported_as_blocked(tmp_path):
    relay = HostRelay(evm_answers())
    fan = evm_fanout(relay, tmp_path)
    b = evm_build(fan)
    fan.simulate(b.bundle_id)
    rejected = (200, json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "no"}}).encode())

    def cancel_then_reject(req):
        for n in BUILDERS:                                              # a cancel lands while the bundle is on the wire
            fan.transport(n)._latch_local_cancel(b.bundle_id)
        return rejected

    relay.answers["eth_sendBundle"] = cancel_then_reject
    res = fan.send(b.bundle_id)
    assert relay.methods("eth_sendBundle")                             # the bundle did leave the process
    assert res.status != "BLOCKED"
    assert fan.send(b.bundle_id).status == "BLOCKED" and fan.send(b.bundle_id).code != "SIMULATION_REQUIRED"


def test_cancel_before_send_and_unknown_bundle_never_raise(tmp_path):
    relay = HostRelay(evm_answers())
    fan = evm_fanout(relay, tmp_path, env={})                          # not armed, no network: cancel still works
    b = evm_build(fan)
    res = fan.cancel(b.bundle_id)
    assert res.status == "CANCELLED" and all(res.outcome(n).code == "CANCELLED_LOCAL" for n in BUILDERS) and relay.calls == []
    unknown = fan.cancel("f" * 64)
    assert unknown.status == "CANCELLED" and all(o.code == "UNKNOWN_BUNDLE_NOOP" for o in unknown.builders)
    assert fan.fanout_state("f" * 64) is None
    assert fan.cancel(None).status == "CANCELLED"


# ===================================================================================================== Jito and Sui families
def test_jito_multi_region_fanout_keeps_tokyo_refusal(tmp_path):
    kw = dict(simulation_rpc_url=SOL_RPC, simulation_allowed_hosts=[SOL_RPC_HOST], fee_payer=FEE_PAYER, max_tip_lamports=10 ** 6,
              min_balance_lamports=10 ** 6, global_halt_path=str(tmp_path / "GLOBAL_HALT"))
    with pytest.raises(T.TransportBlocked) as e:
        T.MultiBuilderRelayFanout.for_jito_regions(regions=("frankfurt", "tokyo"), **kw)
    assert e.value.code == "JITO_REGION_NON_OPTIMAL"
    with pytest.raises(T.TransportBlocked) as e:
        T.MultiBuilderRelayFanout.for_jito_regions(regions=("mars",), **kw)
    assert e.value.code == "JITO_REGION_UNKNOWN"
    opted = T.MultiBuilderRelayFanout.for_jito_regions(regions=("frankfurt", "tokyo"), allow_non_optimal_region=True, **kw)
    assert any("TOKYO_NON_OPTIMAL" in w for w in opted.posture()["builder_postures"]["tokyo"]["warnings"])
    relay = HostRelay({
        "simulateBundle": {"value": {"summary": "succeeded", "transactionResults": [{"err": None}]}},
        "getBalance": {"value": 10 ** 9},
        "sendBundle": "ab" * 32,
    })
    fan = T.MultiBuilderRelayFanout.for_jito_regions(env={"APEX_SOLANA_JITO_LIVE_ARMED": "1"}, allow_network=True, poster=relay, **kw)
    assert fan.builder_names == ("frankfurt", "amsterdam", "ny")
    b = fan.build_bundle([sol_b64(3)], tip_lamports=5000)
    assert fan.simulate(b.bundle_id).status == "SIMULATED_OK"
    assert len(relay.methods("simulateBundle")) == 1
    res = fan.send(b.bundle_id)
    assert res.status == "SENT" and len(res.accepted_builders) == 3
    assert {h for h, _ in relay.methods("sendBundle")} == {f"{r}.mainnet.block-engine.jito.wtf" for r in ("frankfurt", "amsterdam", "ny")}


def test_sui_shio_and_fullnode_fanout_same_digest(tmp_path):
    tx_b64 = base64.b64encode(b"\x00" * 200).decode()
    sig_b64 = base64.b64encode(b"\x00" + b"\x11" * 96).decode()
    relay = HostRelay({
        "sui_dryRunTransactionBlock": {"effects": {"status": {"status": "success"},
                                                   "gasUsed": {"computationCost": "1000", "storageCost": "2000", "storageRebate": "500"}},
                                       "input": {"sender": SUI_SENDER, "gasData": {"budget": "5000000", "owner": SUI_SENDER}}},
        "suix_getBalance": {"totalBalance": "900000000"},
        (SUI_SHIO, "sui_executeTransactionBlock"): {"digest": "D1g3st", "effects": {"status": {"status": "success"}}},
        (SUI_FULLNODE, "sui_executeTransactionBlock"): (503, b"busy"),
    })
    fan = T.MultiBuilderRelayFanout.for_sui(endpoints={"shio": f"https://{SUI_SHIO}/", "mainnet_rpc": f"https://{SUI_FULLNODE}/"},
                                            allowed_hosts=[SUI_SHIO, SUI_FULLNODE], sender=SUI_SENDER, max_gas_budget_mist=10 ** 8,
                                            gas_floor_mist=10 ** 7, env={"APEX_SUI_PTB_LIVE_ARMED": "1"}, allow_network=True,
                                            poster=relay, global_halt_path=str(tmp_path / "GLOBAL_HALT"))
    p = fan.build_bundle(tx_b64, [sig_b64], gas_budget_mist=5_000_000)
    assert fan.simulate(p.bundle_id).status == "SIMULATED_OK"
    res = fan.send(p.bundle_id)
    assert res.status == "SENT" and res.first_accepted_builder == "shio" and res.unconfirmed_builders == ("mainnet_rpc",)
    assert res.partial_failure
    bodies = {json.dumps(r["params"][:2]) for _h, r, _ in relay.calls if r["method"] == "sui_executeTransactionBlock"}
    assert len(bodies) == 1


# ===================================================================================================== V3 / Atom kit CLI smoke
def _node_env():
    keep = {k: v for k, v in os.environ.items() if k.upper() in ("PATH", "SYSTEMROOT", "PATHEXT", "TEMP", "TMP", "HOME", "USERPROFILE")}
    return keep


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_verify_v3_seal_cli_json_passes_on_the_repository():
    p = subprocess.run([NODE, "mev_bot/v3/verify_v3_seal.mjs", "--json"], cwd=ROOT, capture_output=True, text=True, timeout=120,
                       env=_node_env())
    assert p.returncode == 0, p.stderr + p.stdout
    report = json.loads(p.stdout)
    assert report["ok"] is True and report["coveredFiles"] == 9
    assert report["armedDefaultFindings"] == [] and report["secretFindings"] == []
    assert report["v2LaunchLock"]["checked"] is True and report["v2LaunchLock"]["ok"] is True
    assert report["v2LaunchLock"]["checkedFiles"] == 18


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_verify_v3_seal_cli_refuses_a_tampered_tree(tmp_path):
    from_report = json.loads(subprocess.run([NODE, "mev_bot/v3/verify_v3_seal.mjs", "--json"], cwd=ROOT, capture_output=True,
                                            text=True, timeout=120, env=_node_env()).stdout)
    for f in from_report["files"]:
        dst = tmp_path / f["path"]
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / f["path"], dst)
    target = tmp_path / "mev_bot" / "v3" / "atom_oev_solver.mjs"
    target.write_text(target.read_text(encoding="utf-8") + '\nconst armed = process.env.APEX_ATOM_OEV_LIVE_ARMED ?? "1";\n',
                      encoding="utf-8")
    p = subprocess.run([NODE, str(ROOT / "mev_bot" / "v3" / "verify_v3_seal.mjs"), "--json", "--root", str(tmp_path)],
                       capture_output=True, text=True, timeout=120, env=_node_env())
    assert p.returncode == 1
    report = json.loads(p.stdout)
    assert report["ok"] is False
    assert any(f["code"].startswith("STANDING_LIVE_ARMED_DEFAULT") and f["file"].endswith("atom_oev_solver.mjs")
               for f in report["armedDefaultFindings"])


@pytest.mark.skipif(NODE is None or not (ROOT / "mev_bot" / "node_modules" / "ethers").exists(),
                    reason="node or mev_bot/node_modules (npm ci) missing")
def test_deploy_script_refuses_unarmed_broadcast_and_defaults_to_dry_run(tmp_path):
    env = _node_env()
    p = subprocess.run([NODE, "mev_bot/v3/deploy_v3_and_atom.mjs", "--broadcast", "--target", "v3",
                        "--artifacts-dir", str(tmp_path), "--out-dir", str(tmp_path / "out")],
                       cwd=ROOT, capture_output=True, text=True, timeout=120, env=env)
    assert p.returncode == 1
    assert "DEPLOY_NOT_ARMED" in p.stderr and "DEPLOYER_KEY_MISSING" in p.stderr
    assert not (tmp_path / "out").exists()
    d = subprocess.run([NODE, "mev_bot/v3/deploy_v3_and_atom.mjs", "--json", "--target", "v3", "--artifacts-dir", str(tmp_path)],
                       cwd=ROOT, capture_output=True, text=True, timeout=120, env=env)
    report = json.loads(d.stdout)
    assert report["mode"] == "DEPLOY_DRY_RUN" and report["liveBroadcast"] is False
    assert any(e.startswith("ARTIFACT_MISSING") for e in report["errors"])

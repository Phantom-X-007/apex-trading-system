"""Wave 52-3 (Lane B): private-relay on-chain transports and the unified 7-venue fleet launcher.

Every network call here goes to an injected fake poster; nothing touches a real relay, RPC or key.
"""
from __future__ import annotations

import ast
import base64
import errno
import io
import json
import os
import socket
import ssl
import stat
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from eth_account import Account

from apex.live import onchain_relay_transports as T
from apex.live import universal_fleet_launcher as F
from tests.test_live_reachability import compute_live_reachable

ROOT = Path(__file__).resolve().parents[1]
NEW_MODULES = ("apex/live/onchain_relay_transports.py", "apex/live/universal_fleet_launcher.py")

FLASHBOTS = "https://relay.flashbots.net"
EVM_RPC_HOST = "rpc.evm-provider.example"
EVM_RPC = f"https://{EVM_RPC_HOST}/v1"
SENDER_KEY = "0x" + "12" * 32                                        # test-only key: I11 classes legs by the recovered signer
SENDER = Account.from_key(SENDER_KEY).address.lower()


def signed_evm_tx(nonce: int = 0, *, legacy: bool = False, key: str = SENDER_KEY) -> str:
    tx = {"nonce": nonce, "gas": 200_000, "to": "0xaAaAaAaaAaAaAaaAaAAAAAAAAaaaAaAaAaaAaaAa", "value": 0, "data": b"", "chainId": 1}
    tx.update(gasPrice=20 * 10 ** 9) if legacy else tx.update(type=2, maxFeePerGas=30 * 10 ** 9, maxPriorityFeePerGas=10 ** 9)
    return "0x" + Account.sign_transaction(tx, key).raw_transaction.hex().removeprefix("0x")


TX_1559 = signed_evm_tx(0)
TX_LEGACY = signed_evm_tx(1, legacy=True)
FB_SIG = "0x" + "34" * 20 + ":0x" + "56" * 65
EVM_ARMED = {"APEX_EVM_PRIVATE_RELAY_LIVE_ARMED": "1"}
GAS_FEES_WEI = "1000000000000000"                                      # 0.001 ETH of simulated gas

JITO_FRA = "https://frankfurt.mainnet.block-engine.jito.wtf/api/v1/bundles"
SOL_RPC_HOST = "jito-rpc.solana-provider.example"
SOL_RPC = f"https://{SOL_RPC_HOST}/"
JITO_ARMED = {"APEX_SOLANA_JITO_LIVE_ARMED": "1"}

SUI_HOST = "sui-jsonrpc.provider.example"
SUI_RPC = f"https://{SUI_HOST}/"
SUI_SENDER = "0x" + "ab" * 32
SUI_ARMED = {"APEX_SUI_PTB_LIVE_ARMED": "1"}

_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58encode(data: bytes) -> str:
    n = int.from_bytes(data, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    return "1" * (len(data) - len(data.lstrip(b"\x00"))) + out


def sol_tx(tag: int = 1, signed: bool = True) -> bytes:
    sig = bytes((tag + i) % 255 + 1 for i in range(64)) if signed else bytes(64)
    # header 1 signer / 0 / 1 readonly unsigned; keys [fee payer, program]; then blockhash + instructions (I11 reads the signer)
    return b"\x01" + sig + b"\x01\x00\x01\x02" + bytes(range(1, 33)) + bytes([tag]) * 72


def sol_b64(tag: int = 1, signed: bool = True) -> str:
    return base64.b64encode(sol_tx(tag, signed)).decode()


FEE_PAYER = b58encode(bytes(range(1, 33)))


class FakeRelay:
    """Answers JSON-RPC by method; records every call (url, parsed body, headers)."""

    def __init__(self, answers=None):
        self.answers = dict(answers or {})
        self.calls = []

    def __call__(self, url, body, headers):
        req = json.loads(body.decode())
        self.calls.append((url, req, dict(headers)))
        ans = self.answers[req["method"]]
        if callable(ans):
            ans = ans(req)
        if isinstance(ans, Exception):
            raise ans
        if isinstance(ans, tuple):
            return ans
        return 200, json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": ans}).encode()

    def methods(self):
        return [c[1]["method"] for c in self.calls]


def evm_ok_answers(balance_wei=10 ** 18):
    return {
        "eth_callBundle": {"results": [{"txHash": "0x" + "01" * 32, "gasUsed": 21000}], "totalGasUsed": 21000,
                           "gasFees": GAS_FEES_WEI},
        "eth_getBalance": hex(balance_wei),
        "eth_sendBundle": {"bundleHash": "0x" + "ef" * 32},
        "eth_cancelBundle": None,
    }


def evm(env=None, poster=None, allow_network=False, **kw):
    params = dict(chain="ethereum", relay_url=FLASHBOTS, balance_rpc_url=EVM_RPC, sender_address=SENDER,
                  min_gas_balance_wei=10 ** 17, balance_rpc_allowed_hosts=[EVM_RPC_HOST], auth_signer=lambda body: FB_SIG,
                  env={} if env is None else env, allow_network=allow_network, poster=poster)
    params.update(kw)
    return T.EvmPrivateRelayTransport(**params)


def code_of(excinfo):
    return excinfo.value.code


# ===================================================================================================== module posture
def test_new_modules_are_not_live_reachable_and_declare_not_capable():
    reachable = compute_live_reachable(ROOT)
    for rel in NEW_MODULES:
        assert rel not in reachable, f"{rel} must stay outside the live import graph until an armed entry point wires it"
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        flags = [s for s in tree.body if isinstance(s, ast.Assign)
                 and any(isinstance(t, ast.Name) and t.id == "LIVE_ORDER_CAPABLE" for t in s.targets)]
        assert len(flags) == 1 and isinstance(flags[0].value, ast.Constant) and flags[0].value.value is False
    assert T.LIVE_ORDER_CAPABLE is False and F.LIVE_ORDER_CAPABLE is False


def test_new_modules_have_no_float_literals_and_no_private_key_parameters():
    for rel in NEW_MODULES:
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        floats = [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, float)]
        assert floats == [], f"{rel} float literals at {floats}"
        args = {a.arg for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                for a in n.args.args + n.args.kwonlyargs}
        assert not any("private_key" in a or "secret" in a or "mnemonic" in a for a in args), args


# ===================================================================================================== EVM relay
def test_evm_public_mempool_and_public_methods_hard_blocked():
    with pytest.raises(T.TransportBlocked) as e:
        evm(broadcast_mode="public_mempool")
    assert code_of(e) == "PUBLIC_MEMPOOL_FORBIDDEN"
    with pytest.raises(T.TransportBlocked) as e:
        evm(relay_url="public_mempool")
    assert code_of(e) == "PUBLIC_MEMPOOL_FORBIDDEN"
    for method in ("eth_sendRawTransaction", "eth_sendTransaction", "sendTransaction"):
        with pytest.raises(T.TransportBlocked) as e:
            T.rpc_payload(method, [])
        assert code_of(e) == "PUBLIC_MEMPOOL_FORBIDDEN"
    with pytest.raises(T.TransportBlocked) as e:                       # a public RPC is not an allowlisted private relay
        evm(relay_url="https://eth.public-rpc.example")
    assert code_of(e) == "RELAY_HOST_NOT_ALLOWLISTED"


@pytest.mark.parametrize("url,code", [
    ("http://relay.flashbots.net", "RELAY_URL_NOT_HTTPS"),
    ("ftp://relay.flashbots.net", "RELAY_URL_NOT_HTTPS"),
    ("file:///etc/passwd", "RELAY_URL_NOT_HTTPS"),
    ("https://127.0.0.1/", "SSRF_PRIVATE_ADDRESS"),
    ("https://10.1.2.3/", "SSRF_PRIVATE_ADDRESS"),
    ("https://192.168.1.10/", "SSRF_PRIVATE_ADDRESS"),
    ("https://172.16.0.9/", "SSRF_PRIVATE_ADDRESS"),
    ("https://169.254.169.254/latest/meta-data", "SSRF_PRIVATE_ADDRESS"),
    ("https://[::1]/", "SSRF_PRIVATE_ADDRESS"),
    ("https://[fe80::1]/", "SSRF_PRIVATE_ADDRESS"),
    ("https://[::ffff:127.0.0.1]/", "SSRF_PRIVATE_ADDRESS"),
    ("https://0.0.0.0/", "SSRF_PRIVATE_ADDRESS"),
    ("https://localhost/", "SSRF_PRIVATE_HOSTNAME"),
    ("https://relay.internal/", "SSRF_PRIVATE_HOSTNAME"),
    ("https://metadata/", "SSRF_PRIVATE_HOSTNAME"),
    ("https://user:pw@relay.flashbots.net", "RELAY_URL_USERINFO_FORBIDDEN"),
    ("https://relay.flashbots.net:8443", "RELAY_PORT_FORBIDDEN"),
    ("https://relay.flashbots.net/#frag", "RELAY_URL_FRAGMENT_FORBIDDEN"),
    ("https://relay.flashbots.net/ x", "RELAY_URL_INVALID"),
])
def test_ssrf_guard_blocks_private_local_and_non_https_targets(url, code):
    hosts = frozenset({"relay.flashbots.net", "127.0.0.1", "10.1.2.3", "192.168.1.10", "172.16.0.9", "169.254.169.254", "::1",
                       "fe80::1", "::ffff:127.0.0.1", "0.0.0.0", "localhost", "relay.internal", "metadata"})
    with pytest.raises(T.TransportBlocked) as e:
        T.validate_relay_url(url, hosts)
    assert code_of(e) == code


def test_private_hosts_only_with_an_explicit_test_mock_poster():
    with pytest.raises(T.TransportBlocked) as e:
        evm(relay_url="https://127.0.0.1/", relay_allowed_hosts=["127.0.0.1"], test_allow_private_hosts=True)
    assert code_of(e) == "TEST_PRIVATE_HOSTS_REQUIRE_MOCK_POSTER"
    t = evm(relay_url="https://127.0.0.1/", relay_allowed_hosts=["127.0.0.1"], test_allow_private_hosts=True,
            poster=FakeRelay())
    assert t.relay.host == "127.0.0.1"


def test_default_poster_refuses_private_dns_answers_before_connecting(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.7", 443))])

    def no_connect(*a, **k):
        raise AssertionError("must not connect")

    monkeypatch.setattr(socket, "create_connection", no_connect)
    with pytest.raises(T.TransportBlocked) as e:
        T.https_post_pinned(FLASHBOTS, b"{}", {})
    assert code_of(e) == "SSRF_DNS_PRIVATE_ADDRESS"


@pytest.mark.parametrize("raw,code", [
    ("02" + "ab" * 100, "EVM_RAW_TX_INVALID"),
    ("0x02" + "ab" * 100 + "a", "EVM_RAW_TX_INVALID"),
    ("0x02zz" + "ab" * 100, "EVM_RAW_TX_INVALID"),
    ("0x", "EVM_RAW_TX_INVALID"),
    ("0x" + "11" * 32, "LOOKS_LIKE_PRIVATE_KEY"),
    ("0x02" + "ab" * 20, "EVM_RAW_TX_TOO_SHORT"),
    ("0x03" + "ab" * 100, "EVM_RAW_TX_TYPE_UNSUPPORTED"),
    ("0x7f" + "ab" * 100, "EVM_RAW_TX_TYPE_UNSUPPORTED"),
])
def test_evm_raw_tx_validation_never_accepts_keys_or_bad_hex(raw, code):
    with pytest.raises(T.TransportBlocked) as e:
        T.validate_evm_raw_tx(raw)
    assert code_of(e) == code
    assert T.validate_evm_raw_tx(TX_LEGACY) == TX_LEGACY


def test_evm_exact_payloads_and_zero_reverting_txs():
    t = evm()
    b = t.build_bundle([TX_1559, TX_LEGACY], target_block=20_000_001, min_timestamp=1_765_000_000, max_timestamp=1_765_000_120)
    assert t.build_simulation_payload(b.bundle_id) == {
        "jsonrpc": "2.0", "id": 1, "method": "eth_callBundle",
        "params": [{"txs": [TX_1559, TX_LEGACY], "blockNumber": "0x1312d01", "stateBlockNumber": "latest"}]}
    send = t.build_send_payload(b.bundle_id)
    assert send["method"] == "eth_sendBundle"
    p = send["params"][0]
    assert p["txs"] == [TX_1559, TX_LEGACY] and p["blockNumber"] == "0x1312d01"
    assert p["minTimestamp"] == 1_765_000_000 and p["maxTimestamp"] == 1_765_000_120
    assert p["revertingTxHashes"] == []
    assert p["replacementUuid"] == b.replacement_uuid
    again = t.build_bundle([TX_1559, TX_LEGACY], target_block=20_000_001, min_timestamp=1_765_000_000, max_timestamp=1_765_000_120)
    assert again.bundle_id == b.bundle_id and len(b.bundle_id) == 64
    other = t.build_bundle([TX_1559, TX_LEGACY], target_block=20_000_002, min_timestamp=1_765_000_000, max_timestamp=1_765_000_120)
    assert other.bundle_id != b.bundle_id
    with pytest.raises(T.TransportBlocked) as e:
        t.build_bundle([TX_1559, TX_1559], target_block=1, min_timestamp=0, max_timestamp=1)
    assert code_of(e) == "EVM_BUNDLE_DUPLICATE_TX"
    with pytest.raises(T.TransportBlocked) as e:
        t.build_bundle([TX_1559], target_block=True, min_timestamp=0, max_timestamp=1)
    assert code_of(e) == "INT_OUT_OF_RANGE"


@pytest.mark.parametrize("env,allow,code", [
    ({}, True, "NOT_ARMED"),
    ({"APEX_EVM_PRIVATE_RELAY_LIVE_ARMED": "true"}, True, "NOT_ARMED"),
    ({"APEX_EVM_PRIVATE_RELAY_LIVE_ARMED": "1 "}, True, "NOT_ARMED"),
    ({"APEX_EVM_PRIVATE_RELAY_LIVE_ARMED": "yes"}, True, "NOT_ARMED"),
    (EVM_ARMED, False, "NETWORK_NOT_ALLOWED"),
])
def test_evm_disarmed_or_network_off_is_dry_run_with_zero_calls(env, allow, code):
    relay = FakeRelay(evm_ok_answers())
    t = evm(env=env, poster=relay, allow_network=allow)
    b = t.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60)
    r = t.simulate(b.bundle_id)
    assert (r.status, r.code, r.network_called) == ("DRY_RUN", code, False)
    assert r.payload["method"] == "eth_callBundle"
    s = t.send(b.bundle_id)
    assert (s.status, s.code) == ("BLOCKED", "SIMULATION_REQUIRED")
    assert relay.calls == []


def test_evm_allow_network_must_be_a_real_bool():
    with pytest.raises(T.TransportBlocked):
        evm(allow_network=1)


def test_evm_full_flow_simulate_floor_send_then_duplicate_refused():
    relay = FakeRelay(evm_ok_answers())
    t = evm(env=EVM_ARMED, poster=relay, allow_network=True)
    b = t.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60)
    assert t.send(b.bundle_id).code == "SIMULATION_REQUIRED"            # mandatory pre-broadcast simulation gate
    assert relay.calls == []
    sim = t.simulate(b.bundle_id)
    assert (sim.status, sim.code) == ("SIMULATED_OK", "SIMULATION_OK")
    sent = t.send(b.bundle_id)
    assert (sent.status, sent.code) == ("SENT", "RELAY_ACCEPTED")
    assert sent.detail["relay_bundle_hash"] == "0x" + "ef" * 32
    assert sent.detail["gas_floor"]["balance_eth"] == "1" and sent.detail["gas_floor"]["floor_eth"] == "0.1"
    assert relay.methods() == ["eth_callBundle", "eth_getBalance", "eth_sendBundle"]
    urls = [c[0] for c in relay.calls]
    assert urls == [FLASHBOTS, EVM_RPC, FLASHBOTS]
    assert relay.calls[0][2]["X-Flashbots-Signature"] == FB_SIG and "X-Flashbots-Signature" not in relay.calls[1][2]
    assert relay.calls[2][1]["params"][0]["revertingTxHashes"] == []
    dup = t.send(b.bundle_id)
    assert (dup.status, dup.code) == ("BLOCKED", "DUPLICATE_SEND_REFUSED")
    assert t.simulate(b.bundle_id).code == "STATE_SENT"
    assert len(relay.calls) == 3


def test_evm_reverting_simulation_blocks_send():
    answers = evm_ok_answers()
    answers["eth_callBundle"] = {"results": [{"txHash": "0x" + "01" * 32, "revert": "execution reverted"}]}
    relay = FakeRelay(answers)
    t = evm(env=EVM_ARMED, poster=relay, allow_network=True)
    b = t.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60)
    r = t.simulate(b.bundle_id)
    assert (r.status, r.code) == ("SIMULATION_FAILED", "SIMULATION_REVERTED")
    assert t.send(b.bundle_id).code == "SIMULATION_REQUIRED"
    assert t.simulate(b.bundle_id).code == "STATE_SIMULATION_FAILED"
    assert relay.methods() == ["eth_callBundle"]


def test_evm_simulation_row_count_mismatch_and_rpc_error_fail_closed():
    answers = evm_ok_answers()
    answers["eth_callBundle"] = {"results": []}
    t = evm(env=EVM_ARMED, poster=FakeRelay(answers), allow_network=True)
    b = t.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60)
    assert t.simulate(b.bundle_id).code == "MALFORMED_SIMULATION"
    err = FakeRelay({"eth_callBundle": lambda req: (200, b'{"jsonrpc":"2.0","id":1,"error":{"code":-32000,"message":"bad"}}')})
    t2 = evm(env=EVM_ARMED, poster=err, allow_network=True)
    b2 = t2.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60)
    assert t2.simulate(b2.bundle_id).code == "RPC_ERROR"
    nan = FakeRelay({"eth_callBundle": lambda req: (200, b'{"jsonrpc":"2.0","id":1,"result":{"x":NaN}}')})
    t3 = evm(env=EVM_ARMED, poster=nan, allow_network=True)
    b3 = t3.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60)
    assert t3.simulate(b3.bundle_id).code == "NON_FINITE_JSON"
    http = FakeRelay({"eth_callBundle": lambda req: (503, b"")})
    t4 = evm(env=EVM_ARMED, poster=http, allow_network=True)
    b4 = t4.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60)
    assert t4.simulate(b4.bundle_id).code == "HTTP_STATUS"


def test_evm_gas_floor_breach_blocks_send_in_exact_wei():
    relay = FakeRelay(evm_ok_answers(balance_wei=10 ** 17 - 1))
    t = evm(env=EVM_ARMED, poster=relay, allow_network=True)
    b = t.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60)
    assert t.simulate(b.bundle_id).status == "SIMULATED_OK"
    r = t.send(b.bundle_id)
    assert (r.status, r.code) == ("BLOCKED", "GAS_FLOOR_BREACH")
    assert r.detail["gas_floor"]["balance_wei"] == str(10 ** 17 - 1)
    assert r.detail["gas_floor"]["balance_eth"] == "0.099999999999999999"
    assert "eth_sendBundle" not in relay.methods()
    assert t.bundle_state(b.bundle_id) == "SIMULATED_OK"


def test_evm_flashbots_needs_an_injected_auth_signer():
    relay = FakeRelay(evm_ok_answers())
    t = evm(env=EVM_ARMED, poster=relay, allow_network=True, auth_signer=None)
    b = t.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60)
    r = t.simulate(b.bundle_id)
    assert (r.status, r.code) == ("BLOCKED", "AUTH_SIGNER_REQUIRED")
    bad = evm(env=EVM_ARMED, poster=relay, allow_network=True, auth_signer=lambda body: "not-a-signature")
    b2 = bad.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60)
    assert bad.simulate(b2.bundle_id).code == "AUTH_SIGNATURE_MALFORMED"
    assert relay.calls == []


def test_evm_halt_is_unblocked_and_stops_everything_but_cancel():
    relay = FakeRelay(evm_ok_answers())
    t = evm(env=EVM_ARMED, poster=relay, allow_network=True)
    b = t.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60)
    assert t.simulate(b.bundle_id).status == "SIMULATED_OK"
    assert t.send(b.bundle_id).status == "SENT"
    h = t.halt("drawdown")
    assert (h.status, h.code) == ("HALTED", "HALT_LATCHED") and t.halted and not t.network_enabled
    b2 = t.build_bundle([TX_LEGACY], target_block=101, min_timestamp=0, max_timestamp=60)
    assert t.simulate(b2.bundle_id).code == "HALTED"
    assert t.send(b2.bundle_id).code == "HALTED"
    calls_before = len(relay.calls)
    c = t.cancel(b.bundle_id, "halt")                                     # cancel is a reduction: allowed while halted
    assert c.status == "CANCELLED" and c.code == "CANCELLED_LOCAL_AND_REMOTE"
    assert relay.calls[calls_before][1] == {"jsonrpc": "2.0", "id": 1, "method": "eth_cancelBundle",
                                            "params": [{"replacementUuid": b.replacement_uuid}]}
    assert t.bundle_state(b.bundle_id) == "CANCELLED"
    disarmed = evm()
    assert disarmed.halt("x").status == "HALTED" and disarmed.halted   # halt needs no arming


def test_evm_buildernet_style_cancel_is_empty_replacement():
    t = evm(cancel_style="empty_replacement")
    b = t.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60)
    p = t.build_cancel_payload(b.bundle_id)
    assert p["method"] == "eth_sendBundle" and p["params"][0]["txs"] == [] and p["params"][0]["revertingTxHashes"] == []
    assert p["params"][0]["replacementUuid"] == b.replacement_uuid


def test_evm_network_error_during_send_is_unconfirmed_and_never_resent():
    answers = evm_ok_answers()
    answers["eth_sendBundle"] = TimeoutError("read timed out")
    relay = FakeRelay(answers)
    t = evm(env=EVM_ARMED, poster=relay, allow_network=True)
    b = t.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60)
    t.simulate(b.bundle_id)
    r = t.send(b.bundle_id)
    assert (r.status, r.code) == ("SEND_UNCONFIRMED", "NETWORK_ERROR")
    assert t.send(b.bundle_id).code == "DUPLICATE_SEND_REFUSED"
    assert relay.methods().count("eth_sendBundle") == 1


@pytest.mark.parametrize("bad,code", [
    (0.1, "NON_DECIMAL_NUMERIC"), (True, "NON_DECIMAL_NUMERIC"), ("NaN", "NON_FINITE_DECIMAL"),
    ("Infinity", "NON_FINITE_DECIMAL"), ("1E+999", "DECIMAL_EXPONENT_OUT_OF_BOUNDS"), ("1.5", "NOT_INTEGRAL"),
    (-1, "BELOW_MINIMUM"), ("", "DECIMAL_PARSE_ERROR"), (None, "NON_DECIMAL_NUMERIC"),
])
def test_exact_decimal_inputs_refuse_float_bool_nan_and_huge_exponents(bad, code):
    with pytest.raises(T.TransportBlocked) as e:
        evm(min_gas_balance_wei=bad)
    assert code_of(e) == code


def test_replies_parse_floats_as_decimal_and_reject_nan():
    assert T.parse_reply(b'{"a":0.1}') == {"a": Decimal("0.1")}
    with pytest.raises(T.TransportBlocked):
        T.parse_reply(b'{"a":Infinity}')
    with pytest.raises(T.TransportBlocked):
        T.canonical_json({"a": 0.5})


def test_evm_l2_chains_have_no_default_relay_and_need_an_owner_allowlisted_host():
    for chain, cid in (("arbitrum", 42161), ("base", 8453), ("optimism", 10), ("hyperevm", 999)):
        with pytest.raises(T.TransportBlocked) as e:
            evm(chain=chain, relay_url="https://relay.flashbots.net")
        assert code_of(e) == "RELAY_HOST_NOT_ALLOWLISTED"
        t = evm(chain=chain, relay_url="https://bundles.l2-relay.example/rpc", relay_allowed_hosts=["bundles.l2-relay.example"])
        assert t.chain_id == cid and t._preflight() is None              # non-Flashbots host: no X-Flashbots-Signature needed
    with pytest.raises(T.TransportBlocked) as e:
        evm(chain="solana")
    assert code_of(e) == "EVM_CHAIN_UNKNOWN"


# ===================================================================================================== Solana / Jito
def jito(env=None, poster=None, allow_network=False, **kw):
    params = dict(block_engine_url=JITO_FRA, simulation_rpc_url=SOL_RPC, simulation_allowed_hosts=[SOL_RPC_HOST],
                  fee_payer=FEE_PAYER, max_tip_lamports=100_000, min_balance_lamports=5_000_000,
                  env={} if env is None else env, allow_network=allow_network, poster=poster)
    params.update(kw)
    return T.SolanaJitoBundleTransport(**params)


def jito_ok_answers(balance=10 ** 9, summary="succeeded"):
    return {
        "simulateBundle": {"context": {"slot": 1}, "value": {"summary": summary, "transactionResults": [{}]}},
        "getBalance": {"context": {"slot": 1}, "value": balance},
        "sendBundle": "ab" * 32,
    }


def test_jito_bundle_holds_at_most_five_transactions():
    t = jito()
    with pytest.raises(T.TransportBlocked) as e:
        t.build_bundle([sol_b64(i) for i in range(1, 7)], tip_lamports=10_000)
    assert code_of(e) == "JITO_MAX_5_TXS"
    with pytest.raises(T.TransportBlocked) as e:
        t.build_bundle([], tip_lamports=10_000)
    assert code_of(e) == "JITO_MAX_5_TXS"
    b = t.build_bundle([sol_b64(i) for i in range(1, 6)], tip_lamports=10_000)
    assert len(b.txs_base64) == T.JITO_MAX_TXS_PER_BUNDLE == 5


@pytest.mark.parametrize("tip,code", [
    (100_001, "JITO_TIP_ABOVE_CAP"), (999, "BELOW_MINIMUM"), (5000.0, "NON_DECIMAL_NUMERIC"), (True, "NON_DECIMAL_NUMERIC"),
    ("1e3.5", "DECIMAL_PARSE_ERROR"), ("2500.5", "NOT_INTEGRAL"),
])
def test_jito_tip_is_exact_lamports_under_the_cap(tip, code):
    with pytest.raises(T.TransportBlocked) as e:
        jito().build_bundle([sol_b64()], tip_lamports=tip)
    assert code_of(e) == code
    assert jito().build_bundle([sol_b64()], tip_lamports="100000").tip_lamports == Decimal(100_000)


def test_jito_transaction_encoding_and_signature_validation():
    t = jito()
    with pytest.raises(T.TransportBlocked) as e:
        t.build_bundle(["not base64!!"], tip_lamports=10_000)
    assert code_of(e) == "BASE64_INVALID"
    with pytest.raises(T.TransportBlocked) as e:
        t.build_bundle([sol_b64(signed=False)], tip_lamports=10_000)
    assert code_of(e) == "SOLANA_TX_UNSIGNED"
    with pytest.raises(T.TransportBlocked) as e:
        t.build_bundle([base64.b64encode(b"\x01" + b"\x07" * 1300).decode()], tip_lamports=10_000)
    assert code_of(e) == "BASE64_INVALID"                               # decoded size above the 1232-byte packet
    with pytest.raises(T.TransportBlocked) as e:
        t.build_bundle(["0OIl"], tip_lamports=10_000, encoding="base58")
    assert code_of(e) == "BASE58_INVALID"
    with pytest.raises(T.TransportBlocked) as e:
        t.build_bundle([sol_b64()], tip_lamports=10_000, encoding="hex")
    assert code_of(e) == "SOLANA_ENCODING_INVALID"
    b64 = t.build_bundle([sol_b64(3)], tip_lamports=10_000)
    b58 = t.build_bundle([b58encode(sol_tx(3))], tip_lamports=10_000, encoding="base58")
    assert b58.bundle_id == b64.bundle_id and b58.txs_base64 == b64.txs_base64


def test_jito_endpoints_allowlist_and_tokyo_is_non_optimal():
    for region in ("frankfurt", "amsterdam", "ny"):
        assert jito(block_engine_url=f"https://{region}.mainnet.block-engine.jito.wtf/api/v1/bundles").warnings == []
    tokyo = "https://tokyo.mainnet.block-engine.jito.wtf/api/v1/bundles"
    with pytest.raises(T.TransportBlocked) as e:
        jito(block_engine_url=tokyo)
    assert code_of(e) == "JITO_REGION_NON_OPTIMAL" and "TOKYO_NON_OPTIMAL_FOR_SOLANA_JITO" in e.value.detail
    t = jito(block_engine_url=tokyo, allow_non_optimal_region=True)
    assert any(w.startswith("TOKYO_NON_OPTIMAL_FOR_SOLANA_JITO") for w in t.warnings)
    for url, code in (("http://frankfurt.mainnet.block-engine.jito.wtf/api/v1/bundles", "RELAY_URL_NOT_HTTPS"),
                      ("https://frankfurt.mainnet.block-engine.jito.wtf/api/v1/transactions", "RELAY_PATH_FORBIDDEN"),
                      ("https://frankfurt.mainnet.block-engine.jito.wtf/api/v1/bundles?uuid=x", "RELAY_PATH_FORBIDDEN"),
                      ("https://jito.lookalike.example/api/v1/bundles", "RELAY_HOST_NOT_ALLOWLISTED")):
        with pytest.raises(T.TransportBlocked) as e:
            jito(block_engine_url=url)
        assert code_of(e) == code
    with pytest.raises(T.TransportBlocked) as e:
        jito(simulation_allowed_hosts=None)                              # simulation RPC host must be owner-allowlisted
    assert code_of(e) == "RELAY_HOST_NOT_ALLOWLISTED"
    with pytest.raises(T.TransportBlocked) as e:
        jito(fee_payer=b58encode(bytes(range(1, 20))))
    assert code_of(e) == "SOLANA_PUBKEY_INVALID"


def test_jito_exact_payloads():
    t = jito()
    b = t.build_bundle([sol_b64(1), sol_b64(2)], tip_lamports=10_000)
    assert t.build_simulation_payload(b.bundle_id) == {
        "jsonrpc": "2.0", "id": 1, "method": "simulateBundle",
        "params": [{"encodedTransactions": [sol_b64(1), sol_b64(2)]},
                   {"preExecutionAccountsConfigs": [None, None], "postExecutionAccountsConfigs": [None, None]}]}
    assert t.build_send_payload(b.bundle_id) == {
        "jsonrpc": "2.0", "id": 1, "method": "sendBundle", "params": [[sol_b64(1), sol_b64(2)], {"encoding": "base64"}]}


def test_jito_full_flow_and_failed_simulation_blocks_send():
    relay = FakeRelay(jito_ok_answers())
    t = jito(env=JITO_ARMED, poster=relay, allow_network=True)
    b = t.build_bundle([sol_b64(1)], tip_lamports=10_000)
    assert t.send(b.bundle_id).code == "SIMULATION_REQUIRED"
    assert t.simulate(b.bundle_id).status == "SIMULATED_OK"
    s = t.send(b.bundle_id)
    assert (s.status, s.code) == ("SENT", "BLOCK_ENGINE_ACCEPTED")
    assert s.detail["gas_floor"]["required_lamports"] == "5010000" and s.detail["gas_floor"]["balance_sol"] == "1"
    assert relay.methods() == ["simulateBundle", "getBalance", "sendBundle"]
    assert [c[0] for c in relay.calls] == [SOL_RPC, SOL_RPC, JITO_FRA]
    assert t.send(b.bundle_id).code == "DUPLICATE_SEND_REFUSED"

    failing = FakeRelay(jito_ok_answers(summary={"failed": {"error": {"TransactionFailure": [[1], "boom"]}}}))
    t2 = jito(env=JITO_ARMED, poster=failing, allow_network=True)
    b2 = t2.build_bundle([sol_b64(1)], tip_lamports=10_000)
    r = t2.simulate(b2.bundle_id)
    assert (r.status, r.code) == ("SIMULATION_FAILED", "SIMULATION_FAILED")
    assert t2.send(b2.bundle_id).code == "SIMULATION_REQUIRED"
    assert failing.methods() == ["simulateBundle"]


def test_jito_gas_floor_counts_the_tip():
    relay = FakeRelay(jito_ok_answers(balance=5_009_999))
    t = jito(env=JITO_ARMED, poster=relay, allow_network=True)
    b = t.build_bundle([sol_b64(1)], tip_lamports=10_000)
    t.simulate(b.bundle_id)
    r = t.send(b.bundle_id)
    assert (r.status, r.code) == ("BLOCKED", "GAS_FLOOR_BREACH")
    assert "sendBundle" not in relay.methods()


def test_jito_halt_and_cancel_are_unblocked_locally():
    relay = FakeRelay(jito_ok_answers())
    t = jito(env=JITO_ARMED, poster=relay, allow_network=True)
    b = t.build_bundle([sol_b64(1)], tip_lamports=10_000)
    t.simulate(b.bundle_id)
    assert t.cancel(b.bundle_id).code == "CANCELLED_LOCAL"
    assert t.send(b.bundle_id).code == "CANCELLED"
    t.halt("kill")
    b2 = t.build_bundle([sol_b64(2)], tip_lamports=10_000)
    assert t.simulate(b2.bundle_id).code == "HALTED"
    assert relay.methods() == ["simulateBundle"]


# ===================================================================================================== Sui PTB
def sui(env=None, poster=None, allow_network=False, **kw):
    params = dict(rpc_url=SUI_RPC, allowed_hosts=[SUI_HOST], sender=SUI_SENDER, max_gas_budget_mist=50_000_000,
                  gas_floor_mist=100_000_000, env={} if env is None else env, allow_network=allow_network, poster=poster)
    params.update(kw)
    return T.SuiPtbTransport(**params)


SUI_TX = base64.b64encode(b"\x00\x01" + b"\x42" * 120).decode()
SUI_SIG = base64.b64encode(b"\x00" + b"\x11" * 96).decode()


def sui_dry_run(status="success", budget="10000000", comp="1000000", storage="2000000", rebate="500000", owner=SUI_SENDER,
                sender=SUI_SENDER):
    return {"effects": {"status": {"status": status, **({"error": "MoveAbort(...)"} if status != "success" else {})},
                        "gasUsed": {"computationCost": comp, "storageCost": storage, "storageRebate": rebate,
                                    "nonRefundableStorageFee": "0"}},
            "input": {"sender": sender, "gasData": {"budget": budget, "owner": owner, "price": "750"}}}


def sui_answers(**kw):
    return {"sui_dryRunTransactionBlock": sui_dry_run(**kw),
            "suix_getBalance": {"coinType": "0x2::sui::SUI", "coinObjectCount": 1, "totalBalance": "1000000000"},
            "sui_executeTransactionBlock": {"digest": "9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin",
                                            "effects": {"status": {"status": "success"}}}}


def test_sui_has_no_default_host_and_requires_signatures():
    with pytest.raises(T.TransportBlocked) as e:
        sui(allowed_hosts=None)
    assert code_of(e) == "RELAY_HOST_NOT_ALLOWLISTED"
    t = sui()
    assert any(w.startswith("SUI_JSON_RPC_DEPRECATED") for w in t.posture()["warnings"])
    with pytest.raises(T.TransportBlocked) as e:
        t.build_transaction(SUI_TX, [], gas_budget_mist=10_000_000)
    assert code_of(e) == "SUI_SIGNATURES_INVALID"
    with pytest.raises(T.TransportBlocked) as e:
        t.build_transaction(SUI_TX, [base64.b64encode(b"\x09" + b"\x11" * 96).decode()], gas_budget_mist=10_000_000)
    assert code_of(e) == "SUI_SIGNATURE_INVALID"
    with pytest.raises(T.TransportBlocked) as e:
        t.build_transaction(SUI_TX, [SUI_SIG], gas_budget_mist=50_000_001)
    assert code_of(e) == "SUI_GAS_BUDGET_ABOVE_CAP"
    with pytest.raises(T.TransportBlocked) as e:
        sui(sender="0x" + "AB" * 32)
    assert code_of(e) == "SUI_ADDRESS_INVALID"


def test_sui_exact_payloads():
    t = sui()
    p = t.build_transaction(SUI_TX, [SUI_SIG], gas_budget_mist=10_000_000)
    assert t.build_simulation_payload(p.bundle_id) == {"jsonrpc": "2.0", "id": 1, "method": "sui_dryRunTransactionBlock",
                                                       "params": [SUI_TX]}
    assert t.build_send_payload(p.bundle_id) == {
        "jsonrpc": "2.0", "id": 1, "method": "sui_executeTransactionBlock",
        "params": [SUI_TX, [SUI_SIG], {"showEffects": True}, "WaitForLocalExecution"]}
    t2 = sui(request_type="WaitForEffectsCert")
    p2 = t2.build_transaction(SUI_TX, [SUI_SIG], gas_budget_mist=10_000_000)
    assert t2.build_send_payload(p2.bundle_id)["params"][3] == "WaitForEffectsCert"


@pytest.mark.parametrize("kw,code", [
    ({"status": "failure"}, "DRY_RUN_FAILED"),
    ({"budget": "9999999"}, "GAS_BUDGET_MISMATCH"),
    ({"comp": "9000000", "storage": "1000001"}, "GAS_BUDGET_EXCEEDED"),
    ({"owner": "0x" + "cd" * 32}, "GAS_OWNER_MISMATCH"),
])
def test_sui_failed_or_mismatched_dry_run_blocks_execute(kw, code):
    relay = FakeRelay(sui_answers(**kw))
    t = sui(env=SUI_ARMED, poster=relay, allow_network=True)
    p = t.build_transaction(SUI_TX, [SUI_SIG], gas_budget_mist=10_000_000)
    r = t.simulate(p.bundle_id)
    assert (r.status, r.code) == ("SIMULATION_FAILED", code)
    assert t.send(p.bundle_id).code == "SIMULATION_REQUIRED"
    assert relay.methods() == ["sui_dryRunTransactionBlock"]


def test_sui_full_flow_with_exact_mist_floor():
    relay = FakeRelay(sui_answers())
    t = sui(env=SUI_ARMED, poster=relay, allow_network=True)
    p = t.build_transaction(SUI_TX, [SUI_SIG], gas_budget_mist=10_000_000)
    sim = t.simulate(p.bundle_id)
    assert sim.status == "SIMULATED_OK" and sim.detail == {"gross_gas_mist": "3000000", "net_gas_mist": "2500000",
                                                           "budget_mist": "10000000"}
    r = t.send(p.bundle_id)
    assert (r.status, r.code) == ("SENT", "EXECUTED_SUCCESS")
    assert r.detail["gas_floor"]["balance_sui"] == "1" and r.detail["gas_floor"]["required_mist"] == "110000000"
    assert relay.methods() == ["sui_dryRunTransactionBlock", "suix_getBalance", "sui_executeTransactionBlock"]
    assert relay.calls[2][1]["params"][3] == "WaitForLocalExecution"

    poor = FakeRelay(sui_answers())
    poor.answers["suix_getBalance"] = {"totalBalance": "109999999"}
    t2 = sui(env=SUI_ARMED, poster=poor, allow_network=True)
    p2 = t2.build_transaction(SUI_TX, [SUI_SIG], gas_budget_mist=10_000_000)
    t2.simulate(p2.bundle_id)
    assert t2.send(p2.bundle_id).code == "GAS_FLOOR_BREACH"
    assert "sui_executeTransactionBlock" not in poor.methods()


def test_sui_disarmed_is_dry_run():
    relay = FakeRelay(sui_answers())
    t = sui(env={"APEX_SUI_PTB_LIVE_ARMED": "0"}, poster=relay, allow_network=True)
    p = t.build_transaction(SUI_TX, [SUI_SIG], gas_budget_mist=10_000_000)
    assert t.simulate(p.bundle_id).status == "DRY_RUN" and relay.calls == []


# ===================================================================================================== fleet launcher
class Rail:
    def __init__(self, fail_on=()):
        self.submitted, self.halts, self.flattens = [], [], []
        self.fail_on = set(fail_on)

    def submit(self, order):
        if "submit" in self.fail_on:
            raise TimeoutError("venue timeout")
        self.submitted.append(order)
        return {"ack": True}

    def halt(self, reason):
        if "halt" in self.fail_on:
            raise RuntimeError("rail halt failed")
        self.halts.append(reason)

    def flatten(self, reason):
        if "flatten" in self.fail_on:
            raise RuntimeError("rail flatten failed")
        self.flattens.append(reason)


ALL_CAPS = {r: 1_000_000 for r in F.VENUE_RAILS}
CLOCK = lambda: datetime(2026, 12, 2, 3, 4, 5, tzinfo=timezone.utc)   # noqa: E731


def armed_env(*rails, master=True):
    env = {F.MASTER_ARM_ENV: "1"} if master else {}
    env.update({F.venue_arm_env(r): "1" for r in rails})
    return env


def intent(i, rail, *, symbol="BTC", side="BUY", notional="1000", proof=True, reduce_only=False, slip="5", max_slip="50"):
    return F.StrategyIntent(intent_id=f"i{i:03d}", rail_id=rail, strategy_id=f"s{i}", symbol=symbol, side=side,
                            notional_usd=notional, proof_gate_passed=proof, reduce_only=reduce_only,
                            expected_slippage_bps=slip, max_slippage_bps=max_slip)


def one_per_rail():
    return [intent(k, r, symbol=f"SYM{k}") for k, r in enumerate(F.VENUE_RAILS)]


def launcher(tmp_path, *, mode=F.MODE_SHADOW_DRY_RUN, env=None, caps=None, rails=None):
    fl = F.UniversalFleetLauncher(tmp_path, mode=mode, venue_caps_usd=ALL_CAPS if caps is None else caps,
                                  env={} if env is None else env, clock=CLOCK)
    handlers = {}
    for r in (F.VENUE_RAILS if rails is None else rails):
        handlers[r] = Rail()
        fl.register_rail(r, handlers[r])
    return fl, handlers


def test_launcher_defaults_to_shadow_dry_run_with_zero_live_capital(tmp_path):
    fl = F.UniversalFleetLauncher(tmp_path, env=armed_env(*F.VENUE_RAILS), venue_caps_usd=ALL_CAPS, clock=CLOCK)
    assert fl.mode == F.MODE_SHADOW_DRY_RUN == "SHADOW_DRY_RUN"
    handlers = {r: Rail() for r in F.VENUE_RAILS}
    for r, h in handlers.items():
        fl.register_rail(r, h)
    rep = fl.run_cycle(one_per_rail())
    assert len(F.VENUE_RAILS) == 7 and set(rep["rails"]) == set(F.VENUE_RAILS)
    assert all(d["status"] == "SHADOW_EVALUATED" for d in rep["decisions"]) and len(rep["decisions"]) == 7
    assert rep["live_capital_at_risk_usd"] == "0"
    assert all(h.submitted == [] for h in handlers.values())
    would = {d["rail_id"] for d in rep["decisions"] if d["would_dispatch_live"]}
    assert would == set(F.VENUE_RAILS)            # shadow shows what live would do (MT5 unlocked 2026-12-02, still owner-armed)
    assert rep["journal"]["ok"] and F.verify_fleet_journal(tmp_path / F.JOURNAL_NAME)["ok"]


def test_live_mode_arms_only_the_selected_venue(tmp_path):
    fl, handlers = launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env("HL_UNIVERSAL_PERP_HIP3"))
    rep = fl.run_cycle(one_per_rail())
    by_rail = {d["rail_id"]: d for d in rep["decisions"]}
    assert by_rail["HL_UNIVERSAL_PERP_HIP3"]["status"] == "DISPATCHED"
    blocked = [r for r in F.VENUE_RAILS if r != "HL_UNIVERSAL_PERP_HIP3"]
    assert len(blocked) == 6
    for r in blocked:
        assert by_rail[r]["status"] == "BLOCKED" and "VENUE_NOT_ARMED" in by_rail[r]["live_block_reasons"]
        assert handlers[r].submitted == []
    order = handlers["HL_UNIVERSAL_PERP_HIP3"].submitted[0]
    assert order["notional_usd"] == Decimal("1000") and order["client_id"] == by_rail["HL_UNIVERSAL_PERP_HIP3"]["client_id"]
    assert order["client_id"].startswith("0x") and len(order["client_id"]) == 34
    assert rep["live_capital_at_risk_usd"] == "1000" and rep["armed_rails"] == ["HL_UNIVERSAL_PERP_HIP3"]


def test_live_mode_three_venues_and_mt5_dispatches_only_when_owner_armed(tmp_path):
    three = ("HL_UNIVERSAL_PERP_HIP3", "CEX_MULTI_VENUE_PERP_SPOT", "DEFI_YIELD_ACTIVE_CLMM_LP")
    fl, h1 = launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(*three))
    assert {d["rail_id"] for d in fl.run_cycle(one_per_rail())["decisions"] if d["status"] == "DISPATCHED"} == set(three)
    assert h1["MT5_GOLD_FX_BRIDGE"].submitted == []                   # MT5 not armed: nothing goes
    fl2, h2 = launcher(tmp_path / "all", mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(*F.VENUE_RAILS))
    rep = fl2.run_cycle(one_per_rail())
    dispatched = {d["rail_id"] for d in rep["decisions"] if d["status"] == "DISPATCHED"}
    assert dispatched == set(F.VENUE_RAILS)                           # owner directive 2026-12-02: MT5 unlocked for real money
    mt5 = next(d for d in rep["decisions"] if d["rail_id"] == "MT5_GOLD_FX_BRIDGE")
    assert mt5["live_block_reasons"] == [] and F.LIVE_LOCKED_RAILS == {}
    assert len(h2["MT5_GOLD_FX_BRIDGE"].submitted) == 1


@pytest.mark.parametrize("master_value", [None, "true", "1 ", "yes", "0"])
def test_live_mode_needs_exact_master_arm(tmp_path, master_value):
    env = armed_env(*F.VENUE_RAILS, master=False)
    if master_value is not None:
        env[F.MASTER_ARM_ENV] = master_value
    fl, handlers = launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=env)
    rep = fl.run_cycle(one_per_rail())
    assert all(d["status"] == "BLOCKED" and "MASTER_NOT_ARMED" in d["live_block_reasons"] for d in rep["decisions"])
    assert all(h.submitted == [] for h in handlers.values())


def test_proof_gate_must_be_the_bool_true(tmp_path):
    for bad in (1, "yes", None, "True"):
        with pytest.raises(ValueError):
            intent(1, "HL_UNIVERSAL_PERP_HIP3", proof=bad)
    fl, handlers = launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env("HL_UNIVERSAL_PERP_HIP3"))
    rep = fl.run_cycle([intent(1, "HL_UNIVERSAL_PERP_HIP3", proof=False)])
    assert rep["decisions"][0]["live_block_reasons"] == ["PROOF_GATE_NOT_PASSED"]
    assert handlers["HL_UNIVERSAL_PERP_HIP3"].submitted == []


def test_per_venue_cap_must_be_set_and_is_enforced(tmp_path):
    rail = "CEX_MULTI_VENUE_PERP_SPOT"
    for caps in ({}, {rail: 0}):
        fl, _ = launcher(tmp_path / f"c{len(caps)}", mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(rail), caps=caps)
        assert "VENUE_CAP_NOT_SET" in fl.run_cycle([intent(1, rail)])["decisions"][0]["live_block_reasons"]
    fl, handlers = launcher(tmp_path / "cap", mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(rail), caps={rail: "1500"})
    rep = fl.run_cycle([intent(1, rail, notional="1000"), intent(2, rail, symbol="ETH", notional="500.00"),
                        intent(3, rail, symbol="SOL", notional="0.01")])
    st = {d["intent_id"]: (d["status"], d["live_block_reasons"]) for d in rep["decisions"]}
    assert st["i001"][0] == "DISPATCHED" and st["i002"][0] == "DISPATCHED"
    assert st["i003"] == ("BLOCKED", ["VENUE_CAP_EXCEEDED"])
    assert rep["rails"][rail]["admitted_notional_usd"] == "1500.00"
    with pytest.raises(ValueError):
        F.UniversalFleetLauncher(tmp_path / "bad", venue_caps_usd={rail: 1.5})
    with pytest.raises(ValueError):
        F.UniversalFleetLauncher(tmp_path / "bad2", venue_caps_usd={"NOT_A_RAIL": 1})


def test_reduce_only_skips_proof_gate_cap_arming_and_halts(tmp_path):
    rail = "HL_UNIVERSAL_PERP_HIP3"
    fl, handlers = launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(rail), caps={rail: "1"})
    rep = fl.run_cycle([intent(1, rail, notional="5000", proof=False, reduce_only=True, slip="900")])
    assert rep["decisions"][0]["status"] == "DISPATCHED" and handlers[rail].submitted[0]["reduce_only"] is True
    assert rep["live_capital_at_risk_usd"] == "0"
    fl2, h2 = launcher(tmp_path / "off", mode=F.MODE_LIVE_OWNER_ARMED, env={}, caps={})
    fl2.emergency_global_halt("drill")
    rep2 = fl2.run_cycle([intent(1, rail, reduce_only=True)])
    assert rep2["decisions"][0]["status"] == "DISPATCHED" and rep2["decisions"][0]["live_block_reasons"] == []
    assert len(h2[rail].submitted) == 1 and h2[rail].submitted[0]["reduce_only"] is True


def test_center_book_netting_and_same_rail_cross_block(tmp_path):
    hl, cex = "HL_UNIVERSAL_PERP_HIP3", "CEX_MULTI_VENUE_PERP_SPOT"
    fl, handlers = launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(hl, cex))
    rep = fl.run_cycle([intent(1, hl, side="BUY", notional="1000"), intent(2, hl, side="SELL", notional="400"),
                        intent(3, cex, symbol="ETH", side="BUY", notional="250.5"),
                        intent(4, hl, symbol="ETH", side="SELL", notional="100")])
    book = rep["center_book"]
    assert book["symbols"]["BTC"] == {"gross_buy_usd": "1000", "gross_sell_usd": "400", "net_usd": "600",
                                      "internalizable_usd": "800"}
    assert book["symbols"]["ETH"]["net_usd"] == "150.5" and book["crossed_same_rail"] == [[hl, "BTC"]]
    st = {d["intent_id"]: d for d in rep["decisions"]}
    assert "CENTER_BOOK_CROSS_SAME_RAIL" in st["i001"]["live_block_reasons"]
    assert "CENTER_BOOK_CROSS_SAME_RAIL" in st["i002"]["live_block_reasons"]
    assert st["i003"]["status"] == "DISPATCHED" and st["i004"]["status"] == "DISPATCHED"   # cross-venue basis is fine


def test_slippage_limit_and_exact_telemetry(tmp_path):
    rail = "DERIBIT_OPTIONS_VOL_SURFACE"
    fl, _ = launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(rail))
    rep = fl.run_cycle([intent(1, rail, notional="1000", slip="10"), intent(2, rail, symbol="ETH", notional="3000", slip="30"),
                        intent(3, rail, symbol="SOL", notional="1000", slip="60", max_slip="50")])
    st = {d["intent_id"]: d for d in rep["decisions"]}
    assert st["i003"]["live_block_reasons"] == ["SLIPPAGE_ABOVE_LIMIT"]
    slip = rep["rails"][rail]["slippage"]
    # (1000*10 + 3000*30 + 1000*60) / 5000 = 32 bp, notional weighted over every intent on the rail
    assert slip == {"max_expected_bps": "60", "notional_weighted_expected_bps": "32.0000", "above_limit": 1}


@pytest.mark.parametrize("bad", [1000.0, True, "NaN", "Infinity", "-5", "0", "1E+999", "0.000000001", None])
def test_intent_notional_is_exact_decimal(bad):
    with pytest.raises(ValueError):
        intent(1, "HL_UNIVERSAL_PERP_HIP3", notional=bad)


def test_intent_shape_validation():
    for kw in ({"side": "LONG"}, {"symbol": "BTC USD"}):
        with pytest.raises(ValueError):
            F.StrategyIntent(intent_id="i1", rail_id="HL_UNIVERSAL_PERP_HIP3", strategy_id="s", symbol=kw.get("symbol", "BTC"),
                             side=kw.get("side", "BUY"), notional_usd="1", proof_gate_passed=True)
    with pytest.raises(ValueError):
        F.StrategyIntent(intent_id="i1", rail_id="NOT_A_RAIL", strategy_id="s", symbol="BTC", side="BUY", notional_usd="1",
                         proof_gate_passed=True)
    with pytest.raises(ValueError):
        F.UniversalFleetLauncher("unused", mode="LIVE")


def test_register_rail_requires_halt_and_flatten(tmp_path):
    fl = F.UniversalFleetLauncher(tmp_path)

    class SubmitOnly:
        def submit(self, order):
            return None

    with pytest.raises(ValueError):
        fl.register_rail("HL_UNIVERSAL_PERP_HIP3", SubmitOnly())
    with pytest.raises(ValueError):
        fl.register_rail("NOT_A_RAIL", Rail())


def test_global_halt_file_blocks_live(tmp_path):
    fl, handlers = launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(*F.VENUE_RAILS))
    (tmp_path / F.GLOBAL_HALT_NAME).write_text("{}", encoding="utf-8")
    rep = fl.run_cycle(one_per_rail())
    assert all(d["status"] == "BLOCKED" and "GLOBAL_HALT_ACTIVE" in d["live_block_reasons"] for d in rep["decisions"])
    assert all(h.submitted == [] for h in handlers.values())


_REAL_LSTAT = os.lstat
_LINK_STAT = os.stat_result((stat.S_IFLNK | 0o777, 0, 0, 1, 0, 0, 0, 0, 0, 0))


def fake_link_lstat(monkeypatch, *links: Path) -> None:
    """Makes the launcher's lstat seam report `links` as symlinks (for hosts where creating one needs OS privileges)."""
    targets = {os.path.abspath(p) for p in links}
    monkeypatch.setattr(F, "_os_lstat", lambda p: _LINK_STAT if os.path.abspath(p) in targets else _REAL_LSTAT(p))


def raising_lstat(monkeypatch, path: Path, exc: BaseException) -> None:
    target = os.path.abspath(path)

    def fake(p):
        if os.path.abspath(p) == target:
            raise exc
        return _REAL_LSTAT(p)

    monkeypatch.setattr(F, "_os_lstat", fake)


def _make_symlink_or_fake(monkeypatch, link: Path, target: Path) -> bool:
    """Real symlink where the OS allows it; otherwise a regular file that the module's symlink seam reports as a link."""
    try:
        os.symlink(target, link)
        return True
    except (OSError, NotImplementedError):
        link.write_text("placeholder", encoding="utf-8")
        fake_link_lstat(monkeypatch, link)
        return False


def test_global_halt_symlink_fails_closed_and_is_never_written_through(tmp_path, monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    target = elsewhere / "victim.txt"
    target.write_text("untouched", encoding="utf-8")
    state = tmp_path / "state"
    state.mkdir()
    fl, handlers = launcher(state, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(*F.VENUE_RAILS))
    _make_symlink_or_fake(monkeypatch, state / F.GLOBAL_HALT_NAME, target)
    rep = fl.run_cycle(one_per_rail())
    assert all("GLOBAL_HALT_UNKNOWN_FAIL_CLOSED:SYMLINK_FORBIDDEN" in d["live_block_reasons"] for d in rep["decisions"])
    assert all(h.submitted == [] for h in handlers.values())
    halt = fl.emergency_global_halt("symlink drill")
    assert halt["global_halt_file"] == {"written": False, "code": "GLOBAL_HALT_TARGET_SYMLINK_REFUSED"}
    assert target.read_text(encoding="utf-8") == "untouched"
    assert all(h.halts == ["symlink drill"] and h.flattens == ["symlink drill"] for h in handlers.values())
    assert fl.halted


def test_emergency_halt_is_unblocked_across_all_seven_rails(tmp_path):
    # Disarmed, shadow mode, one rail whose halt raises, and a tampered journal: none of it stops the halt.
    fl, handlers = launcher(tmp_path, env={})
    fl.run_cycle(one_per_rail())
    jpath = tmp_path / F.JOURNAL_NAME
    jpath.write_bytes(jpath.read_bytes().replace(b"SHADOW_DRY_RUN", b"SHADOW_DRY_RUX"))
    fl2 = F.UniversalFleetLauncher(tmp_path, env={}, venue_caps_usd=ALL_CAPS, clock=CLOCK)
    assert fl2.journal.broken
    handlers2 = {r: Rail(fail_on={"halt"} if r == "DERIBIT_OPTIONS_VOL_SURFACE" else ()) for r in F.VENUE_RAILS}
    for r, h in handlers2.items():
        fl2.register_rail(r, h)
    rep = fl2.emergency_global_halt("operator kill\x00switch")
    assert rep["halt_latched"] and fl2.halted and rep["reason"] == "operator kill?switch"
    assert rep["global_halt_file"]["written"] is True
    doc = json.loads((tmp_path / F.GLOBAL_HALT_NAME).read_text(encoding="utf-8"))
    assert doc == {"triggered_at_utc": "2026-12-02T03:04:05.000000", "source": "universal_fleet_launcher",
                   "reason": "operator kill?switch"}
    assert set(rep["rails"]) == set(F.VENUE_RAILS)
    for r, h in handlers2.items():
        assert h.flattens == ["operator kill?switch"], r                 # FLATTEN reaches every rail, even after a halt error
    assert rep["rails"]["DERIBIT_OPTIONS_VOL_SURFACE"]["halt"] == "HANDLER_ERROR:RuntimeError"
    assert rep["journal"] == {"ok": False, "error": "JOURNAL_CHAIN_BROKEN"}
    assert not (tmp_path / (F.GLOBAL_HALT_NAME + ".bak")).exists()


def test_after_halt_live_dispatch_is_blocked_even_when_fully_armed(tmp_path):
    fl, handlers = launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(*F.VENUE_RAILS))
    fl.emergency_global_halt("risk")
    rep = fl.run_cycle(one_per_rail())
    for d in rep["decisions"]:
        assert d["status"] == "BLOCKED"
        assert "HALT_LATCHED" in d["live_block_reasons"] and "GLOBAL_HALT_ACTIVE" in d["live_block_reasons"]
    assert all(h.submitted == [] for h in handlers.values())
    assert all(len(h.halts) == 1 and len(h.flattens) == 1 for h in handlers.values())


def test_emergency_halt_with_unregistered_rails_still_reports_all_seven(tmp_path):
    fl, handlers = launcher(tmp_path, rails=("HL_UNIVERSAL_PERP_HIP3",))
    rep = fl.emergency_global_halt("partial fleet")
    assert rep["rails"]["HL_UNIVERSAL_PERP_HIP3"] == {"halt": "DISPATCHED", "flatten": "DISPATCHED"}
    assert sum(1 for v in rep["rails"].values() if v["halt"] == "NO_HANDLER_REGISTERED") == 6


def test_journal_hash_chain_verifies_and_detects_tampering(tmp_path):
    fl, _ = launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env("HL_UNIVERSAL_PERP_HIP3"))
    fl.run_cycle(one_per_rail())
    fl.emergency_global_halt("drill")
    jpath = tmp_path / F.JOURNAL_NAME
    ok = F.verify_fleet_journal(jpath)
    assert ok["ok"] and ok["entries"] == 4                              # intent, result, cycle, halt
    raw = jpath.read_bytes()
    lines = raw.splitlines(keepends=True)
    for line in lines:
        json.loads(line, parse_float=lambda s: (_ for _ in ()).throw(AssertionError("float in journal")))

    cases = {
        "edit": raw.replace(b'"notional_usd":"1000"', b'"notional_usd":"9000"'),
        "drop": b"".join(lines[:1] + lines[2:]),
        "reorder": b"".join([lines[1], lines[0]] + lines[2:]),
        "truncate": raw[:-5],
        "whitespace": raw.replace(b'","', b'", "', 1),
    }
    expected = {"edit": "HASH_MISMATCH", "drop": "SEQ_GAP", "reorder": "SEQ_GAP", "truncate": "TORN_OR_TRUNCATED_TAIL",
                "whitespace": "NON_CANONICAL_LINE"}                   # same parsed body, different bytes
    for name, data in cases.items():
        bad = tmp_path / f"bad_{name}.jsonl"
        bad.write_bytes(data)
        res = F.verify_fleet_journal(bad)
        assert not res["ok"] and res["reason"] == expected[name], (name, res)

    jpath.write_bytes(cases["edit"])
    fl2, handlers2 = launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env("HL_UNIVERSAL_PERP_HIP3"))
    (tmp_path / F.GLOBAL_HALT_NAME).unlink()
    rep = fl2.run_cycle([intent(99, "HL_UNIVERSAL_PERP_HIP3")])
    assert rep["decisions"][0]["live_block_reasons"] == ["JOURNAL_CHAIN_BROKEN"]
    assert handlers2["HL_UNIVERSAL_PERP_HIP3"].submitted == []


def test_journal_refuses_floats_and_redacts_secrets(tmp_path):
    j = F.FleetJournal(tmp_path / "j.jsonl")
    with pytest.raises(F.FleetJournalError) as e:
        j.append("X", {"px": 1.5}, "t")
    assert e.value.code == "JOURNAL_FLOAT_REFUSED"
    j.append("X", {"api_key": "do-not-store", "nested": {"privateKey": "nope", "ok": Decimal("1.25")}}, "t")
    text = (tmp_path / "j.jsonl").read_text(encoding="ascii")
    assert "do-not-store" not in text and "nope" not in text and '"ok":"1.25"' in text
    assert F.verify_fleet_journal(tmp_path / "j.jsonl")["ok"]


def test_intent_is_never_dispatched_twice_across_restart(tmp_path):
    rail = "HL_UNIVERSAL_PERP_HIP3"
    fl, h = launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(rail))
    assert fl.run_cycle([intent(1, rail)])["decisions"][0]["status"] == "DISPATCHED"
    rep_same = fl.run_cycle([intent(1, rail)])
    assert rep_same["decisions"][0]["live_block_reasons"] == ["DUPLICATE_INTENT_ID_ALREADY_DISPATCHED"]
    fl2, h2 = launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(rail))
    rep = fl2.run_cycle([intent(1, rail), intent(2, rail, symbol="ETH"), intent(2, rail, symbol="SOL")])
    st = [(d["intent_id"], d["status"], d["live_block_reasons"]) for d in rep["decisions"]]
    assert st[0] == ("i001", "BLOCKED", ["DUPLICATE_INTENT_ID_ALREADY_DISPATCHED"])
    assert [s[1] for s in st[1:]].count("DISPATCHED") == 1
    assert "DUPLICATE_INTENT_ID_IN_BATCH" in st[2][2]
    assert len(h["HL_UNIVERSAL_PERP_HIP3"].submitted) == 1 and len(h2["HL_UNIVERSAL_PERP_HIP3"].submitted) == 1


def test_journal_write_failure_blocks_dispatch(tmp_path, monkeypatch):
    rail = "HL_UNIVERSAL_PERP_HIP3"
    fl, handlers = launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(rail))

    def disk_full(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(F, "write_durable", disk_full)
    rep = fl.run_cycle([intent(1, rail), intent(2, rail, symbol="ETH")])
    assert all(d["status"] == "BLOCKED" and d["live_block_reasons"][0].startswith("JOURNAL_WRITE_FAILED")
               for d in rep["decisions"])
    assert handlers[rail].submitted == [] and not rep["journal"]["ok"]
    halt = fl.emergency_global_halt("disk full")                        # the halt still reaches the rails
    assert halt["global_halt_file"]["written"] is False and handlers[rail].flattens == ["disk full"]


def test_submit_error_is_unconfirmed_and_not_resent(tmp_path):
    rail = "PREDICTION_MARKETS_WEATHER"
    fl = F.UniversalFleetLauncher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(rail), venue_caps_usd=ALL_CAPS,
                                  clock=CLOCK)
    flaky = Rail(fail_on={"submit"})
    fl.register_rail(rail, flaky)
    rep = fl.run_cycle([intent(1, rail)])
    # P2-6: an unconfirmed dispatch may be live at the venue, so it counts as capital at risk and as admitted notional
    assert rep["decisions"][0]["status"] == "DISPATCH_ERROR_UNCONFIRMED" and rep["live_capital_at_risk_usd"] == "1000"
    assert rep["rails"][rail]["admitted_notional_usd"] == "1000" and rep["rails"][rail]["unconfirmed"] == 1
    again = fl.run_cycle([intent(1, rail)])
    assert again["decisions"][0]["live_block_reasons"] == ["DUPLICATE_INTENT_ID_ALREADY_DISPATCHED"]


def test_no_handler_blocks_live_but_shadow_still_evaluates(tmp_path):
    fl, _ = launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(*F.VENUE_RAILS), rails=())
    rep = fl.run_cycle(one_per_rail())
    assert all("NO_RAIL_HANDLER" in d["live_block_reasons"] for d in rep["decisions"])
    st = fl.status()
    assert st["mode"] == "LIVE_OWNER_ARMED" and st["live_locked_rails"] == {}
    assert st["live_order_capable"] is False


def test_client_id_is_deterministic():
    a = intent(7, "HL_UNIVERSAL_PERP_HIP3")
    b = intent(7, "HL_UNIVERSAL_PERP_HIP3", notional="5")
    c = intent(7, "CEX_MULTI_VENUE_PERP_SPOT")
    assert a.client_id == b.client_id != c.client_id


# ===================================================================================================== review regressions (3795827a)
# One or more tests per finding of the external review of PR #457; each name carries the finding id.

def _journal_kinds(path: Path):
    return [json.loads(line)["kind"] for line in path.read_text(encoding="ascii").splitlines()]


def _journal_payloads(path: Path, kind: str):
    return [json.loads(line)["payload"] for line in path.read_text(encoding="ascii").splitlines()
            if json.loads(line)["kind"] == kind]


# ---- P0-1: only ENOENT is "absent"; every other lstat error fails closed
@pytest.mark.parametrize("exc", [
    PermissionError(errno.EACCES, "denied"),
    OSError(getattr(errno, "ELOOP", 40), "too many levels of symbolic links"),
    NotADirectoryError(errno.ENOTDIR, "not a directory"),
    OSError(errno.EIO, "I/O error"),
])
def test_p0_1_flag_probe_fails_closed_on_any_non_enoent_error(tmp_path, monkeypatch, exc):
    fl, handlers = launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(*F.VENUE_RAILS))
    raising_lstat(monkeypatch, tmp_path / F.GLOBAL_HALT_NAME, exc)
    assert F.probe_flag(tmp_path / F.GLOBAL_HALT_NAME) == ("unknown", "FLAG_PROBE_ERROR")
    assert F._symlink_refusal(tmp_path / F.GLOBAL_HALT_NAME) == "PROBE_ERROR"
    rep = fl.run_cycle(one_per_rail())
    assert all("GLOBAL_HALT_UNKNOWN_FAIL_CLOSED:FLAG_PROBE_ERROR" in d["live_block_reasons"] for d in rep["decisions"])
    assert all(h.submitted == [] for h in handlers.values())
    halt = fl.emergency_global_halt("probe error")                       # file not written through an unknown entry, rails flattened
    assert halt["global_halt_file"] == {"written": False, "code": "GLOBAL_HALT_PROBE_ERROR_REFUSED"}
    assert all(h.flattens == ["probe error"] for h in handlers.values())


def test_p0_1_enoent_alone_is_absent_and_ancestor_errors_fail_closed(tmp_path, monkeypatch):
    assert F.probe_flag(tmp_path / "missing" / F.GLOBAL_HALT_NAME) == ("absent", None)
    raising_lstat(monkeypatch, tmp_path, PermissionError(errno.EACCES, "denied"))
    assert F.probe_flag(tmp_path / F.GLOBAL_HALT_NAME) == ("unknown", "FLAG_PROBE_ERROR")
    assert F.verify_fleet_journal(tmp_path / F.JOURNAL_NAME)["reason"] == "JOURNAL_UNREADABLE"


def test_p0_1_journal_read_error_is_unreadable_not_empty(tmp_path, monkeypatch):
    rail = "HL_UNIVERSAL_PERP_HIP3"
    launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(rail))[0].run_cycle([intent(1, rail)])
    raising_lstat(monkeypatch, tmp_path / F.JOURNAL_NAME, PermissionError(errno.EACCES, "denied"))
    res = F.verify_fleet_journal(tmp_path / F.JOURNAL_NAME)
    assert not res["ok"] and res["reason"] == "JOURNAL_UNREADABLE"
    fl2, h2 = launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(rail))
    rep = fl2.run_cycle([intent(1, rail)])                               # an unreadable journal must not look like "never dispatched"
    assert "JOURNAL_CHAIN_BROKEN" in rep["decisions"][0]["live_block_reasons"] and h2[rail].submitted == []


# ---- P0-2: a wiped journal or a missing main beside a .bak fails closed
def test_p0_2_empty_journal_fails_closed(tmp_path):
    rail = "HL_UNIVERSAL_PERP_HIP3"
    fl, _ = launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(rail))
    assert fl.run_cycle([intent(1, rail)])["decisions"][0]["status"] == "DISPATCHED"
    (tmp_path / F.JOURNAL_NAME).write_bytes(b"")
    assert F.verify_fleet_journal(tmp_path / F.JOURNAL_NAME)["reason"] == "EMPTY_OR_WIPED_JOURNAL"
    fl2, h2 = launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(rail))
    assert fl2.journal.broken.startswith("EMPTY_OR_WIPED_JOURNAL")
    rep = fl2.run_cycle([intent(1, rail)])
    assert "JOURNAL_CHAIN_BROKEN" in rep["decisions"][0]["live_block_reasons"] and h2[rail].submitted == []
    assert fl2.emergency_global_halt("wiped")["rails"][rail]["flatten"] == "DISPATCHED"


def test_p0_2_missing_main_with_surviving_backup_fails_closed(tmp_path):
    rail = "HL_UNIVERSAL_PERP_HIP3"
    fl, _ = launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(rail))
    fl.run_cycle([intent(1, rail)])
    assert (tmp_path / (F.JOURNAL_NAME + ".bak")).exists()
    (tmp_path / F.JOURNAL_NAME).unlink()
    assert F.verify_fleet_journal(tmp_path / F.JOURNAL_NAME)["reason"] == "MISSING_MAIN_WITH_BACKUP"
    fl2, h2 = launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(rail))
    rep = fl2.run_cycle([intent(1, rail)])
    assert "JOURNAL_CHAIN_BROKEN" in rep["decisions"][0]["live_block_reasons"] and h2[rail].submitted == []


# ---- P0-3: the halt latch and GLOBAL_HALT are re-checked before the write-ahead record and again before submit()
@pytest.mark.parametrize("how,code", [("latch", "HALT_LATCHED"), ("file", "GLOBAL_HALT_ACTIVE")])
def test_p0_3_halt_after_write_ahead_skips_submit(tmp_path, how, code):
    rail = "HL_UNIVERSAL_PERP_HIP3"
    fl, handlers = launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(rail))
    real_append = fl.journal.append

    def append_then_halt(kind, payload, ts, **kw):
        out = real_append(kind, payload, ts, **kw)
        if kind == "LIVE_DISPATCH_INTENT":
            if how == "latch":
                fl._halt_latch.set()
            else:                                                        # another process raises GLOBAL_HALT
                (tmp_path / F.GLOBAL_HALT_NAME).write_text("{}", encoding="utf-8")
        return out

    fl.journal.append = append_then_halt
    rep = fl.run_cycle([intent(1, rail)])
    d = rep["decisions"][0]
    assert d["status"] == "BLOCKED" and d["live_block_reasons"] == ["HALT_LATCHED_BEFORE_SUBMIT", code]
    assert handlers[rail].submitted == []
    results = _journal_payloads(tmp_path / F.JOURNAL_NAME, "LIVE_DISPATCH_RESULT")
    assert results == [{"intent_id": "i001", "client_id": d["client_id"], "status": "BLOCKED_HALT_BEFORE_SUBMIT"}]
    assert rep["live_capital_at_risk_usd"] == "0" and rep["rails"][rail]["admitted_notional_usd"] == "0"
    assert fl.journal.was_dispatched("i001")                             # write-ahead stands: never re-sent under this id


def test_p0_3_global_halt_raised_mid_cycle_blocks_before_write_ahead(tmp_path):
    hl, cex = "HL_UNIVERSAL_PERP_HIP3", "CEX_MULTI_VENUE_PERP_SPOT"
    fl = F.UniversalFleetLauncher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(hl, cex), venue_caps_usd=ALL_CAPS,
                                  clock=CLOCK)

    class HaltingRail(Rail):
        def submit(self, order):
            (tmp_path / F.GLOBAL_HALT_NAME).write_text("{}", encoding="utf-8")   # another process halts the fleet
            return super().submit(order)

    first, second = HaltingRail(), Rail()
    fl.register_rail(hl, first)
    fl.register_rail(cex, second)
    rep = fl.run_cycle([intent(1, hl), intent(2, cex, symbol="ETH")])
    st = {d["intent_id"]: d for d in rep["decisions"]}
    assert st["i001"]["status"] == "DISPATCHED"
    assert st["i002"]["live_block_reasons"] == ["HALTED_BEFORE_WRITE_AHEAD", "GLOBAL_HALT_ACTIVE"]
    assert second.submitted == []
    intents = [p["intent_id"] for p in _journal_payloads(tmp_path / F.JOURNAL_NAME, "LIVE_DISPATCH_INTENT")]
    assert intents == ["i001"]


# ---- P0-4: simulations must prove execution of every transaction
def test_p0_4_solana_simulation_requires_one_clean_row_per_transaction():
    for value, code in (
        ({"summary": "succeeded", "transactionResults": []}, "MALFORMED_SIMULATION"),
        ({"summary": "succeeded"}, "MALFORMED_SIMULATION"),
        ({"summary": "succeeded", "transactionResults": [{"err": None}]}, "MALFORMED_SIMULATION"),   # 2 txs, 1 row
        ({"summary": "succeeded", "transactionResults": [{"err": None}, "x"]}, "MALFORMED_SIMULATION"),
        ({"summary": "succeeded", "transactionResults": [{"err": None}, {"err": {"InstructionError": [0, "Custom"]}}]},
         "SIMULATION_TX_ERROR"),
    ):
        relay = FakeRelay({**jito_ok_answers(), "simulateBundle": {"context": {"slot": 1}, "value": value}})
        t = jito(env=JITO_ARMED, poster=relay, allow_network=True)
        b = t.build_bundle([sol_b64(1), sol_b64(2)], tip_lamports=10_000)
        r = t.simulate(b.bundle_id)
        # W62 A-7 (I12): a malformed reply is no verdict (retryable, record stays BUILT); a tx error is a definite verdict
        want = "SIMULATION_FAILED" if code == "SIMULATION_TX_ERROR" else "SIMULATION_UNAVAILABLE"
        assert (r.status, r.code) == (want, code), value
        assert t.bundle_state(b.bundle_id) == ("SIMULATION_FAILED" if want == "SIMULATION_FAILED" else "BUILT")
        assert t.send(b.bundle_id).code == "SIMULATION_REQUIRED"
    ok = FakeRelay({**jito_ok_answers(), "simulateBundle": {"value": {"summary": "succeeded",
                                                                      "transactionResults": [{"err": None}, {"err": None}]}}})
    t = jito(env=JITO_ARMED, poster=ok, allow_network=True)
    b = t.build_bundle([sol_b64(1), sol_b64(2)], tip_lamports=10_000)
    assert t.simulate(b.bundle_id).status == "SIMULATED_OK"


@pytest.mark.parametrize("sim,code", [
    ({"results": [{"txHash": "0x" + "01" * 32, "gasUsed": 21000, "revert": ""}], "gasFees": "1"}, "SIMULATION_REVERTED"),
    ({"results": [{"txHash": "0x" + "01" * 32, "gasUsed": 21000, "error": ""}], "gasFees": "1"}, "SIMULATION_REVERTED"),
    ({"results": [{"txHash": "0x" + "01" * 32, "gasUsed": 21000, "error": False}], "gasFees": "1"}, "SIMULATION_REVERTED"),
    ({"error": "", "results": [{"txHash": "0x" + "01" * 32, "gasUsed": 21000}], "gasFees": "1"}, "SIMULATION_ERROR"),
    ({"results": [{}], "gasFees": "1"}, "MALFORMED_SIMULATION"),
    ({"results": [{"value": "0x0"}], "gasFees": "1"}, "MALFORMED_SIMULATION"),
])
def test_p0_4_evm_simulation_catches_empty_reverts_and_rows_without_execution_markers(sim, code):
    relay = FakeRelay({**evm_ok_answers(), "eth_callBundle": sim})
    t = evm(env=EVM_ARMED, poster=relay, allow_network=True)
    b = t.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60)
    assert t.simulate(b.bundle_id).code == code
    assert t.send(b.bundle_id).code == "SIMULATION_REQUIRED" and "eth_sendBundle" not in relay.methods()


# ---- P1-1: a journal that is not a regular file, is too large, or nests too deep never crashes init or blocks the halt
def test_p1_1_journal_must_be_a_bounded_regular_file(tmp_path, monkeypatch):
    (tmp_path / F.JOURNAL_NAME).mkdir()
    assert F.verify_fleet_journal(tmp_path / F.JOURNAL_NAME)["reason"] == "JOURNAL_NOT_REGULAR"
    fl, h = launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env("HL_UNIVERSAL_PERP_HIP3"))
    assert fl.journal.broken and fl.emergency_global_halt("dir")["rails"]["HL_UNIVERSAL_PERP_HIP3"]["flatten"] == "DISPATCHED"

    other = tmp_path / "big"
    big, _ = launcher(other, env={})
    big.run_cycle(one_per_rail())
    monkeypatch.setattr(F, "MAX_JOURNAL_BYTES", 64)
    assert F.verify_fleet_journal(other / F.JOURNAL_NAME)["reason"] == "JOURNAL_TOO_LARGE"
    assert F.UniversalFleetLauncher(other).journal.broken.startswith("JOURNAL_TOO_LARGE")


def test_p1_1_deeply_nested_journal_line_does_not_crash(tmp_path):
    depth = 100_000
    (tmp_path / F.JOURNAL_NAME).write_bytes(b"[" * depth + b"]" * depth + b"\n")
    res = F.verify_fleet_journal(tmp_path / F.JOURNAL_NAME)
    assert not res["ok"] and res["reason"] == "UNPARSEABLE_ENTRY"
    fl, handlers = launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(*F.VENUE_RAILS))   # no crash
    assert fl.journal.broken
    rep = fl.emergency_global_halt("deep")
    assert rep["global_halt_file"]["written"] and all(h.flattens == ["deep"] for h in handlers.values())


# ---- P1-2: one OS lock + disk re-read around check-and-append: no double dispatch, no lost entries across instances
def test_p1_2_second_instance_cannot_double_dispatch_or_overwrite(tmp_path):
    rail = "HL_UNIVERSAL_PERP_HIP3"
    fa, ha = launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(rail))
    fb, hb = launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(rail))     # same state dir, loaded before A acts
    fb.journal.refresh = lambda *a, **k: None                           # B evaluates from its stale view (worst-case race)
    assert fa.run_cycle([intent(1, rail)])["decisions"][0]["status"] == "DISPATCHED"
    rep = fb.run_cycle([intent(1, rail), intent(2, rail, symbol="ETH")])
    st = {d["intent_id"]: d for d in rep["decisions"]}
    assert st["i001"]["live_block_reasons"] == ["DUPLICATE_INTENT_ID_ALREADY_DISPATCHED"]
    assert st["i002"]["status"] == "DISPATCHED"
    assert [o["intent_id"] for o in ha[rail].submitted] == ["i001"] and [o["intent_id"] for o in hb[rail].submitted] == ["i002"]
    res = F.verify_fleet_journal(tmp_path / F.JOURNAL_NAME)
    assert res["ok"] and res["entries"] == 6                            # A: intent, result, cycle; B: intent, result, cycle
    assert [p["intent_id"] for p in _journal_payloads(tmp_path / F.JOURNAL_NAME, "LIVE_DISPATCH_INTENT")] == ["i001", "i002"]


def test_p1_2_journal_lock_held_elsewhere_blocks_dispatch_but_not_the_halt(tmp_path, monkeypatch):
    from apex.compact import _try_lock, _unlock

    rail = "HL_UNIVERSAL_PERP_HIP3"
    fl, handlers = launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(rail))
    monkeypatch.setattr(F, "JOURNAL_LOCK_WAIT_S", 1)
    monkeypatch.setattr(F, "JOURNAL_LOCK_TIMEOUT_S", 1)
    fd = os.open(fl.journal.lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0))
    try:
        _try_lock(fd)                                                    # another process holds the journal lock
        rep = fl.run_cycle([intent(1, rail)])
        assert rep["decisions"][0]["live_block_reasons"] == ["JOURNAL_WRITE_FAILED:JOURNAL_LOCK_BUSY"]
        assert handlers[rail].submitted == []
        started = time.monotonic()
        halt = fl.emergency_global_halt("lock held")
        assert time.monotonic() - started < 10
        assert halt["rails"][rail] == {"halt": "DISPATCHED", "flatten": "DISPATCHED"}
        assert halt["journal"] == {"ok": False, "error": "JOURNAL_LOCK_BUSY"}
    finally:
        _unlock(fd)
        os.close(fd)


def test_p1_2_rolled_back_journal_is_detected(tmp_path):
    rail = "HL_UNIVERSAL_PERP_HIP3"
    fl, _ = launcher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(rail))
    fl.run_cycle([intent(1, rail)])
    jpath = tmp_path / F.JOURNAL_NAME
    first = jpath.read_bytes().splitlines(keepends=True)[0]
    jpath.write_bytes(first)                                            # an older (valid) copy put back behind the launcher's back
    assert F.verify_fleet_journal(jpath)["ok"]
    rep = fl.run_cycle([intent(2, rail, symbol="ETH")])
    assert "JOURNAL_CHAIN_BROKEN" in rep["decisions"][0]["live_block_reasons"]
    assert fl.journal.broken == "JOURNAL_ROLLED_BACK"


# ---- P1-3: the Solana bundle id is the signed bytes, never the declared tip
def test_p1_3_jito_bundle_id_ignores_declared_tip():
    t = jito()
    a = t.build_bundle([sol_b64(4)], tip_lamports=10_000)
    expected = T._bundle_id("jito_bundle", {"txs_sha256": [T._sha256_hex(sol_tx(4))]})
    assert a.bundle_id == expected
    assert t.build_bundle([sol_b64(4)], tip_lamports="10000") is a
    with pytest.raises(T.TransportBlocked) as e:
        t.build_bundle([sol_b64(4)], tip_lamports=20_000)
    assert code_of(e) == "JITO_TIP_DECLARATION_CONFLICT"
    assert jito().build_bundle([sol_b64(4)], tip_lamports=50_000).bundle_id == a.bundle_id   # same bytes, same id anywhere


def test_p1_3_sui_id_is_the_signed_bytes_and_conflicts_are_refused():
    t = sui()
    p = t.build_transaction(SUI_TX, [SUI_SIG], gas_budget_mist=10_000_000)
    assert p.bundle_id == T._bundle_id("sui_ptb", {"tx_sha256": T._sha256_hex(base64.b64decode(SUI_TX))})
    with pytest.raises(T.TransportBlocked) as e:
        t.build_transaction(SUI_TX, [SUI_SIG], gas_budget_mist=9_000_000)
    assert code_of(e) == "SUI_GAS_BUDGET_DECLARATION_CONFLICT"
    with pytest.raises(T.TransportBlocked) as e:
        t.build_transaction(SUI_TX, [base64.b64encode(b"\x00" + b"\x22" * 96).decode()], gas_budget_mist=10_000_000)
    assert code_of(e) == "SUI_SIGNATURE_CONFLICT"


# ---- P1-4: post-wire 5xx is unconfirmed; remote cancel is retried until acknowledged
@pytest.mark.parametrize("status,expected", [(500, "SEND_UNCONFIRMED"), (502, "SEND_UNCONFIRMED"), (503, "SEND_UNCONFIRMED"),
                                             (504, "SEND_UNCONFIRMED"), (400, "SEND_FAILED"), (429, "SEND_FAILED")])
def test_p1_4_http_status_after_the_wire_is_classified(status, expected):
    relay = FakeRelay({**evm_ok_answers(), "eth_sendBundle": lambda req: (status, b"")})
    t = evm(env=EVM_ARMED, poster=relay, allow_network=True)
    b = t.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60)
    t.simulate(b.bundle_id)
    r = t.send(b.bundle_id)
    assert (r.status, r.code) == (expected, "HTTP_STATUS") and r.detail["remote_submitted"] is True
    assert t.send(b.bundle_id).code == "DUPLICATE_SEND_REFUSED"


def test_p1_4_pre_wire_failure_is_failed_and_not_submitted():
    relay = FakeRelay({**evm_ok_answers(), "eth_sendBundle": T.TransportBlocked("CONNECT_FAILED", "ConnectionRefusedError")})
    t = evm(env=EVM_ARMED, poster=relay, allow_network=True)
    b = t.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60)
    t.simulate(b.bundle_id)
    r = t.send(b.bundle_id)
    assert (r.status, r.code, r.detail["remote_submitted"]) == ("SEND_FAILED", "CONNECT_FAILED", False)
    assert t.cancel(b.bundle_id).code == "CANCELLED_LOCAL"             # nothing reached the relay: no remote cancel needed
    assert "eth_cancelBundle" not in relay.methods()


def test_p1_4_remote_cancel_retries_until_acknowledged():
    calls = {"n": 0}

    def flaky_cancel(req):
        calls["n"] += 1
        return (500, b"") if calls["n"] == 1 else (200, b'{"jsonrpc":"2.0","id":1,"result":null}')

    relay = FakeRelay({**evm_ok_answers(), "eth_sendBundle": lambda req: (503, b""), "eth_cancelBundle": flaky_cancel})
    t = evm(env=EVM_ARMED, poster=relay, allow_network=True)
    b = t.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60)
    t.simulate(b.bundle_id)
    assert t.send(b.bundle_id).status == "SEND_UNCONFIRMED"
    first = t.cancel(b.bundle_id, "risk")
    assert first.code == "CANCELLED_LOCAL_REMOTE_PENDING" and first.detail["remote_cancel"]["code"] == "HTTP_STATUS"
    second = t.cancel(b.bundle_id, "retry")                             # state is already CANCELLED: the remote cancel is retried
    assert second.code == "CANCELLED_LOCAL_AND_REMOTE" and second.detail["remote_cancel_acked"] is True
    third = t.cancel(b.bundle_id, "again")
    assert third.code == "CANCELLED_LOCAL" and relay.methods().count("eth_cancelBundle") == 2


# ---- P1-5: Sui dry run must be paid and sent by our own address
@pytest.mark.parametrize("kw,code", [({"owner": None}, "GAS_OWNER_MISMATCH"), ({"sender": None}, "SENDER_MISMATCH"),
                                     ({"sender": "0x" + "cd" * 32}, "SENDER_MISMATCH")])
def test_p1_5_sui_owner_and_sender_must_be_ours(kw, code):
    relay = FakeRelay(sui_answers(**kw))
    t = sui(env=SUI_ARMED, poster=relay, allow_network=True)
    p = t.build_transaction(SUI_TX, [SUI_SIG], gas_budget_mist=10_000_000)
    assert t.simulate(p.bundle_id).code == code
    no_gas_owner = FakeRelay(sui_answers())
    del no_gas_owner.answers["sui_dryRunTransactionBlock"]["input"]["gasData"]["owner"]
    t2 = sui(env=SUI_ARMED, poster=no_gas_owner, allow_network=True)
    p2 = t2.build_transaction(SUI_TX, [SUI_SIG], gas_budget_mist=10_000_000)
    assert t2.simulate(p2.bundle_id).code == "GAS_OWNER_MISMATCH"


# ---- P1-6 / P2-3: the pinned poster checks every answer, keeps order (IPv4 first), retries only before writing, closes sockets
class _FakeSock:
    def __init__(self, addr, response=b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}", fail_send=False):
        self.addr, self.response, self.fail_send = addr, response, fail_send
        self.sent, self.closed = b"", False

    def sendall(self, data):
        if self.fail_send:
            raise ConnectionResetError("reset after the request started")
        self.sent += bytes(data)

    def makefile(self, mode, *a, **k):
        return io.BytesIO(self.response)

    def settimeout(self, value):
        pass

    def close(self):
        self.closed = True


def _pinned_env(monkeypatch, answers, *, refuse=(), bad_tls=(), fail_send=()):
    tried, socks = [], []

    def fake_getaddrinfo(host, port, *a, **k):
        return [(socket.AF_INET6 if ":" in a_ else socket.AF_INET, socket.SOCK_STREAM, 6, "", (a_, 443)) for a_ in answers]

    def fake_connect(addr, timeout=None, *a, **k):
        tried.append(addr[0])
        if addr[0] in refuse:
            raise ConnectionRefusedError("refused")
        s = _FakeSock(addr[0], fail_send=addr[0] in fail_send)
        socks.append(s)
        return s

    class Ctx:
        def wrap_socket(self, sock, server_hostname=None):
            if sock.addr in bad_tls:
                raise ssl.SSLError("handshake failed")
            sock.server_hostname = server_hostname
            return sock

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(socket, "create_connection", fake_connect)
    monkeypatch.setattr(ssl, "create_default_context", lambda *a, **k: Ctx())
    return tried, socks


def test_p1_6_every_dns_answer_is_checked_before_any_connect(monkeypatch):
    tried, _ = _pinned_env(monkeypatch, ["2606:4700::1111", "1.1.1.1", "10.0.0.9"])
    with pytest.raises(T.TransportBlocked) as e:
        T.https_post_pinned(FLASHBOTS, b"{}", {})
    assert code_of(e) == "SSRF_DNS_PRIVATE_ADDRESS" and tried == []
    tried, _ = _pinned_env(monkeypatch, ["1.1.1.1", "fec0::1"])                # site-local IPv6 answer
    with pytest.raises(T.TransportBlocked) as e:
        T.https_post_pinned(FLASHBOTS, b"{}", {})
    assert code_of(e) == "SSRF_DNS_PRIVATE_ADDRESS" and tried == []


def test_p1_6_ipv4_first_fallback_only_before_write_and_sockets_closed(monkeypatch):
    tried, socks = _pinned_env(monkeypatch, ["2606:4700::1111", "1.1.1.1", "8.8.8.8"], refuse={"1.1.1.1"}, bad_tls={"8.8.8.8"})
    status, raw = T.https_post_pinned(FLASHBOTS + "/", b'{"a":1}', {"host": "evil.example", "HOST": "x", "X-Test": "1"})
    assert (status, raw) == (200, b"{}")
    assert tried == ["1.1.1.1", "8.8.8.8", "2606:4700::1111"]          # resolver order, IPv4 first, then IPv6
    tls_failed = next(s for s in socks if s.addr == "8.8.8.8")
    assert tls_failed.closed and tls_failed.sent == b""                # failed handshake: socket closed, nothing written
    used = next(s for s in socks if s.addr == "2606:4700::1111")
    head = used.sent.split(b"\r\n\r\n", 1)[0].decode().lower().splitlines()
    assert [h for h in head if h.startswith("host:")] == ["host: relay.flashbots.net"]
    assert used.server_hostname == "relay.flashbots.net" and used.closed

    tried, socks = _pinned_env(monkeypatch, ["1.1.1.1", "8.8.8.8"], fail_send={"1.1.1.1"})
    with pytest.raises(ConnectionResetError):                          # failure after writing started: never retried
        T.https_post_pinned(FLASHBOTS, b"{}", {})
    assert tried == ["1.1.1.1"] and socks[0].closed

    tried, socks = _pinned_env(monkeypatch, ["1.1.1.1"], refuse={"1.1.1.1"})
    with pytest.raises(T.TransportBlocked) as e:
        T.https_post_pinned(FLASHBOTS, b"{}", {})
    assert code_of(e) == "CONNECT_FAILED"


@pytest.mark.parametrize("url,code", [
    ("http://relay.flashbots.net", "RELAY_URL_NOT_HTTPS"), ("https://relay.flashbots.net:8443", "RELAY_PORT_FORBIDDEN"),
    ("https://u:p@relay.flashbots.net", "RELAY_URL_USERINFO_FORBIDDEN"), ("https://relay.flashbots.net/#x", "RELAY_URL_FRAGMENT_FORBIDDEN"),
])
def test_p2_3_pinned_poster_enforces_https_443_no_userinfo_no_fragment(monkeypatch, url, code):
    tried, _ = _pinned_env(monkeypatch, ["1.1.1.1"])
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no DNS")))
    with pytest.raises(T.TransportBlocked) as e:
        T.https_post_pinned(url, b"{}", {})
    assert code_of(e) == code and tried == []


@pytest.mark.parametrize("url,code", [
    ("https://[fec0::1]/", "SSRF_PRIVATE_ADDRESS"),
    ("https://0177.0.0.1/", "SSRF_NONCANONICAL_IP_LITERAL"),
    ("https://0x7f.0.0.1/", "SSRF_NONCANONICAL_IP_LITERAL"),
    ("https://127.1/", "SSRF_NONCANONICAL_IP_LITERAL"),
    ("https://2130706433/", "SSRF_NONCANONICAL_IP_LITERAL"),
    ("https://127.000.000.001/", "SSRF_NONCANONICAL_IP_LITERAL"),
    ("https://relay.example.0x10/", "SSRF_NONCANONICAL_IP_LITERAL"),
])
def test_p2_3_site_local_and_non_canonical_numeric_hosts_refused(url, code):
    hosts = frozenset({"fec0::1", "0177.0.0.1", "0x7f.0.0.1", "127.1", "2130706433", "127.000.000.001", "relay.example.0x10"})
    with pytest.raises(T.TransportBlocked) as e:
        T.validate_relay_url(url, hosts)
    assert code_of(e) == code
    if code == "SSRF_NONCANONICAL_IP_LITERAL":                         # not even a test mock may use these
        with pytest.raises(T.TransportBlocked):
            T.validate_relay_url(url, hosts, allow_private_for_tests=True)


# ---- P2-1: symlinked ancestors of the state dir fail closed
def test_p2_1_symlinked_state_dir_ancestor_fails_closed(tmp_path, monkeypatch):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    try:
        os.symlink(real, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        link.mkdir()
        fake_link_lstat(monkeypatch, link)
    state = link / "state"
    assert F.probe_flag(state / F.GLOBAL_HALT_NAME) == ("unknown", "ANCESTOR_SYMLINK")
    assert F._symlink_refusal(state / F.GLOBAL_HALT_NAME) == "ANCESTOR_SYMLINK"
    assert F.verify_fleet_journal(state / F.JOURNAL_NAME)["reason"] == "JOURNAL_ANCESTOR_SYMLINK"
    fl, handlers = launcher(state, mode=F.MODE_LIVE_OWNER_ARMED, env=armed_env(*F.VENUE_RAILS))
    rep = fl.run_cycle(one_per_rail())
    assert all("GLOBAL_HALT_UNKNOWN_FAIL_CLOSED:ANCESTOR_SYMLINK" in d["live_block_reasons"] for d in rep["decisions"])
    assert all(h.submitted == [] for h in handlers.values())
    halt = fl.emergency_global_halt("ancestor")
    assert halt["global_halt_file"] == {"written": False, "code": "GLOBAL_HALT_ANCESTOR_SYMLINK_REFUSED"}
    assert all(h.flattens == ["ancestor"] for h in handlers.values())
    assert not (real / "state" / F.GLOBAL_HALT_NAME).exists()


# ---- P2-2: simulated gasFees are part of the EVM floor; full uint256 balances are exact
def test_p2_2_evm_floor_includes_simulated_gas_fees():
    floor, fees = 10 ** 17, int(GAS_FEES_WEI)
    relay = FakeRelay(evm_ok_answers(balance_wei=floor + fees - 1))
    t = evm(env=EVM_ARMED, poster=relay, allow_network=True)
    b = t.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60)
    t.simulate(b.bundle_id)
    r = t.send(b.bundle_id)
    assert r.code == "GAS_FLOOR_BREACH" and r.detail["gas_floor"]["required_wei"] == str(floor + fees)
    assert r.detail["gas_floor"]["required_eth"] == "0.101" and "eth_sendBundle" not in relay.methods()
    no_fees = FakeRelay({**evm_ok_answers(), "eth_callBundle": {"results": [{"txHash": "0x" + "01" * 32, "gasUsed": 1}]}})
    t2 = evm(env=EVM_ARMED, poster=no_fees, allow_network=True)
    b2 = t2.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60)
    assert t2.simulate(b2.bundle_id).code == "SIMULATION_GAS_FEES_MISSING"


def test_p2_2_uint256_hex_balance_is_exact():
    relay = FakeRelay(evm_ok_answers())
    relay.answers["eth_getBalance"] = "0x" + "f" * 64
    t = evm(env=EVM_ARMED, poster=relay, allow_network=True)
    b = t.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60)
    t.simulate(b.bundle_id)
    r = t.send(b.bundle_id)
    assert r.status == "SENT" and r.detail["gas_floor"]["balance_wei"] == str(2 ** 256 - 1)
    assert Decimal(r.detail["gas_floor"]["balance_eth"]).scaleb(18, T._EXACT) == Decimal(2 ** 256 - 1)   # exact, no rounding
    with pytest.raises(T.TransportBlocked):
        T._amount_from_reply("0x1" + "0" * 64, "too big", allow_hex=True)


# ---- P2-4: replies with duplicate keys or deep nesting; sorted canonical payloads; bounded payload depth
def test_p2_4_reply_and_payload_hardening():
    with pytest.raises(T.TransportBlocked) as e:
        T.parse_reply(b'{"result":{"bundleHash":"0x1","bundleHash":"0x2"}}')
    assert code_of(e) == "DUPLICATE_JSON_KEY"
    with pytest.raises(T.TransportBlocked) as e:
        T.parse_reply(b"[" * 100_000 + b"]" * 100_000)
    assert code_of(e) == "MALFORMED_REPLY"
    assert T.canonical_json({"b": 1, "a": {"d": 2, "c": 3}}) == b'{"a":{"c":3,"d":2},"b":1}'
    deep: object = 1
    for _ in range(T.MAX_JSON_DEPTH + 2):
        deep = [deep]
    with pytest.raises(T.TransportBlocked) as e:
        T.canonical_json(deep)
    assert code_of(e) == "PAYLOAD_TOO_DEEP"
    relay = FakeRelay({**evm_ok_answers(),
                       "eth_sendBundle": lambda req: (200, b'{"jsonrpc":"2.0","id":1,"result":{},"result":{}}')})
    t = evm(env=EVM_ARMED, poster=relay, allow_network=True)
    b = t.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60)
    t.simulate(b.bundle_id)
    assert (lambda r: (r.status, r.code))(t.send(b.bundle_id)) == ("SEND_UNCONFIRMED", "DUPLICATE_JSON_KEY")


# ---- P2-5: secret-looking keys (any spelling) and secret-looking values never reach the journal
def test_p2_5_journal_redacts_secret_keys_and_values(tmp_path):
    j = F.FleetJournal(tmp_path / "j.jsonl")
    secrets_in = {
        "x-api-key": "k-one-value", "privkey": "k-two-value", "priv_key": "k-three-value", "Private-Key": "k-four-value",
        "note1": "Bearer abcdefghijklmnopqrstuvwxyz", "note2": "0x" + "ab" * 32, "note3": "sk-" + "a" * 24,
        "note4": "ghp_" + "b" * 24, "note5": "AKIA" + "C" * 16, "nested": [{"memo": "token is sk-" + "z" * 30}],
    }
    j.append("X", secrets_in, "t")
    text = (tmp_path / "j.jsonl").read_text(encoding="ascii")
    for leaked in ("k-one-value", "k-two-value", "k-three-value", "k-four-value", "abcdefghijklmnop", "ab" * 32, "a" * 24,
                   "b" * 24, "C" * 16, "z" * 30):
        assert leaked not in text, leaked
    assert F.verify_fleet_journal(tmp_path / "j.jsonl")["ok"]


# ---- P2-6: protected records are never evicted; a cancel racing a send is reported and chased
def test_p2_6_registry_never_evicts_sent_sending_or_cancelled(monkeypatch):
    monkeypatch.setattr(T, "MAX_TRACKED_BUNDLES", 2)
    relay = FakeRelay(evm_ok_answers())
    t = evm(env=EVM_ARMED, poster=relay, allow_network=True)
    b1 = t.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60)
    t.simulate(b1.bundle_id)
    assert t.send(b1.bundle_id).status == "SENT"
    b2 = t.build_bundle([TX_1559], target_block=101, min_timestamp=0, max_timestamp=60)
    t.cancel(b2.bundle_id)
    with pytest.raises(T.TransportBlocked) as e:
        t.build_bundle([TX_1559], target_block=102, min_timestamp=0, max_timestamp=60)
    assert code_of(e) == "BUNDLE_REGISTRY_FULL"
    assert t.bundle_state(b1.bundle_id) == "SENT" and t.bundle_state(b2.bundle_id) == "CANCELLED"

    t2 = evm(env=EVM_ARMED, poster=FakeRelay(evm_ok_answers()), allow_network=True)
    s1 = t2.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60)
    t2.simulate(s1.bundle_id)
    t2.send(s1.bundle_id)
    built = t2.build_bundle([TX_1559], target_block=101, min_timestamp=0, max_timestamp=60)
    t2.build_bundle([TX_1559], target_block=102, min_timestamp=0, max_timestamp=60)      # evicts the BUILT one, never the SENT
    assert t2.bundle_state(s1.bundle_id) == "SENT" and t2.bundle_state(built.bundle_id) is None


def test_p2_6_cancel_during_send_is_reported_and_remote_cancel_chased():
    holder = {}

    def send_while_cancelled(req):
        holder["cancel"] = holder["t"].cancel(holder["id"], "racing cancel")       # arrives while the send is on the wire
        return 200, json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"bundleHash": "0x" + "ef" * 32}}).encode()

    relay = FakeRelay({**evm_ok_answers(), "eth_sendBundle": send_while_cancelled})
    t = evm(env=EVM_ARMED, poster=relay, allow_network=True)
    b = t.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60)
    holder.update(t=t, id=b.bundle_id)
    t.simulate(b.bundle_id)
    r = t.send(b.bundle_id)
    assert r.status == "SENT" and r.detail["cancelled_during_send"] is True and r.detail["remote_cancel_needed"] is False
    assert holder["cancel"].code == "CANCELLED_LOCAL_AND_REMOTE"
    assert t.bundle_state(b.bundle_id) == "CANCELLED" and relay.methods().count("eth_cancelBundle") == 1

    def cancelling_signer(body):
        if b'"eth_sendBundle"' in body:
            t2.cancel(b2.bundle_id, "before wire")
        return FB_SIG

    relay2 = FakeRelay(evm_ok_answers())
    t2 = evm(env=EVM_ARMED, poster=relay2, allow_network=True, auth_signer=cancelling_signer)
    b2 = t2.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60)
    t2.simulate(b2.bundle_id)
    r2 = t2.send(b2.bundle_id)
    assert (r2.status, r2.code, r2.network_called) == ("CANCELLED", "CANCELLED_BEFORE_WIRE", False)
    assert "eth_sendBundle" not in relay2.methods() and t2.bundle_state(b2.bundle_id) == "CANCELLED"


def test_p2_6_jito_cancel_during_send_reports_no_remote_recall():
    holder = {}

    def send_while_cancelled(req):
        holder["t"].cancel(holder["id"])
        return 200, json.dumps({"jsonrpc": "2.0", "id": 1, "result": "ab" * 32}).encode()

    relay = FakeRelay({**jito_ok_answers(), "sendBundle": send_while_cancelled})
    t = jito(env=JITO_ARMED, poster=relay, allow_network=True)
    b = t.build_bundle([sol_b64(1)], tip_lamports=10_000)
    holder.update(t=t, id=b.bundle_id)
    t.simulate(b.bundle_id)
    r = t.send(b.bundle_id)
    assert r.status == "SENT" and r.detail["cancelled_during_send"] and r.detail["remote_cancel_unavailable"] is True
    assert r.detail["remote_cancel_needed"] is False

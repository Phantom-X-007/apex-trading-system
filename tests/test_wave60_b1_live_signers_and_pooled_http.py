"""Wave 60 PR-B1: live signers (HL L1, Polymarket EIP-712, Kalshi RSA-PSS, EVM EIP-1559 + DeFi calldata, Coinbase CDP JWT) and the
persistent keep-alive mainnet HTTPS pool. Offline only: every connection is a fake injected through connection_factory / resolver."""
from __future__ import annotations

import base64
import copy
import http.client
import json
import os
import pickle
import socket
import ssl
import threading
from decimal import Decimal
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa
from eth_abi import decode as abi_decode
from eth_account import Account
from eth_utils import keccak

from apex.live import live_signers as L
from apex.live import pooled_http as P
from tests.pred_counsel_fixture import counsel_env, with_geoblock
from apex.live.deribit_mt5_pred_transports import (HttpRequest, KalshiRestTransport, PolymarketClobTransport, PolymarketMarket,
                                                   kalshi_signing_message)
from apex.live.hl_universal_transport import HLMarket, HLUniversalTransport
from apex.live.onchain_relay_transports import TransportBlocked as RelayBlocked
from apex.live.onchain_relay_transports import _PRE_WIRE_CODES, validate_evm_raw_tx

# Throwaway test keys (never funded). The first is hyperliquid-python-sdk's own signing test key.
SDK_KEY = "0x" + "0123456789" * 6 + "0123"
KEY_A = "0x" + "11" * 32
KEY_B = "0x" + "22" * 32
ADDR_A = Account.from_key(KEY_A).address
ADDR_B = Account.from_key(KEY_B).address
USDC = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
WETH = "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"
POOL = "0x87870Bca3F3fD6335C3F4ce8392D69350B4fA4E2"
PUBLIC_IP = "93.184.216.34"


# ================================================================================================ canonical msgpack
@pytest.mark.parametrize("obj,hexout", [
    (None, "c0"), (True, "c3"), (False, "c2"), (0, "00"), (127, "7f"), (128, "cc80"), (255, "ccff"), (256, "cd0100"),
    (65535, "cdffff"), (65536, "ce00010000"), (2 ** 32 - 1, "ceffffffff"), (2 ** 32, "cf0000000100000000"),
    (2 ** 64 - 1, "cfffffffffffffffff"), (-1, "ff"), (-32, "e0"), (-33, "d0df"), (-128, "d080"), (-129, "d1ff7f"),
    (-32768, "d18000"), (-32769, "d2ffff7fff"), (-(2 ** 31), "d280000000"), (-(2 ** 31) - 1, "d3ffffffff7fffffff"),
    ("", "a0"), ("a", "a161"), ("x" * 31, "bf" + "78" * 31), ("x" * 32, "d920" + "78" * 32), ("é", "a2c3a9"),
    (b"ab", "c4026162"), ([], "90"), ([1, 2], "920102"), ((1,), "9101"), ({}, "80"),
    ({"b": 1, "a": 2}, "82a16201a16102"),
])
def test_msgpack_vectors(obj: Any, hexout: str) -> None:
    assert L.canonical_msgpack(obj).hex() == hexout


def test_msgpack_long_forms() -> None:
    assert L.canonical_msgpack("x" * 256)[:3].hex() == "da0100"
    assert L.canonical_msgpack("x" * 65536)[:5].hex() == "db00010000"
    assert L.canonical_msgpack(b"z" * 256)[:3].hex() == "c50100"
    assert L.canonical_msgpack(list(range(15)))[:1].hex() == "9f"
    assert L.canonical_msgpack(list(range(16)))[:3].hex() == "dc0010"
    assert L.canonical_msgpack({str(i): i for i in range(16)})[:3].hex() == "de0010"
    assert L.canonical_msgpack({str(i): i for i in range(15)})[:1].hex() == "8f"


@pytest.mark.parametrize("bad", [1.5, Decimal("1"), {1: "a"}, 2 ** 64, -(2 ** 63) - 1, object(), {"a": {1}}])
def test_msgpack_refuses_outside_subset(bad: Any) -> None:
    with pytest.raises(L.SignerRefusal):
        L.canonical_msgpack(bad)


def test_msgpack_depth_bound() -> None:
    deep: Any = 1
    for _ in range(L.MSGPACK_MAX_DEPTH + 2):
        deep = [deep]
    with pytest.raises(L.SignerRefusal, match="MSGPACK_TOO_DEEP"):
        L.canonical_msgpack(deep)


# ================================================================================================ Signer 1: Hyperliquid L1
SDK_ORDER_ACTION = {"type": "order", "orders": [{"a": 4, "b": True, "p": "1670.1", "s": "0.0147", "r": False,
                                                  "t": {"limit": {"tif": "Ioc"}}}], "grouping": "na"}


def test_hl_action_hash_matches_sdk_vector() -> None:
    # hyperliquid-python-sdk tests/signing_test.py::test_phantom_agent_creation_matches_production
    assert "0x" + L.hl_action_hash(SDK_ORDER_ACTION, 1677777606040).hex() == \
        "0x0fcbeda5ae3c4950a548021552a4fea2226858c4453571bf3f24ba017eac2908"


def test_hl_l1_signature_matches_sdk_vector() -> None:
    # hyperliquid-python-sdk tests/signing_test.py::test_l1_action_signing_matches (mainnet): action {"type": "dummy", "num": 1000e8}
    h = L.hl_action_hash({"type": "dummy", "num": 100_000_000_000}, 0)
    s = Account.sign_typed_data(SDK_KEY, full_message=L.hl_l1_typed_data(h))
    assert hex(s.r) == "0x53749d5b30552aeb2fca34b530185976545bb22d0b3ce6f62e31be961a59298"
    assert hex(s.s) == "0x755c40ba9bf05223521753995abb2f73ab3229be8ec921f350cb447e384d8ed8"
    assert s.v == 27


def test_hl_signer_round_trip_and_shape() -> None:
    signer = L.build_hl_l1_signer(KEY_A, expected_address=ADDR_A)
    sig = signer(SDK_ORDER_ACTION, 1677777606040)
    assert set(sig) == {"r", "s", "v"} and sig["r"].startswith("0x") and sig["s"].startswith("0x") and sig["v"] in (27, 28)
    assert L.recover_hl_l1_signer(SDK_ORDER_ACTION, 1677777606040, sig) == ADDR_A
    assert L.recover_hl_l1_signer(SDK_ORDER_ACTION, 1677777606041, sig) != ADDR_A       # bound to the nonce
    cancel = {"type": "cancelByCloid", "cancels": [{"asset": 4, "cloid": "0x" + "ab" * 16}]}
    assert L.recover_hl_l1_signer(cancel, 5, signer(cancel, 5)) == ADDR_A


def test_hl_vault_and_expiry_change_the_hash() -> None:
    base = L.hl_action_hash(SDK_ORDER_ACTION, 7)
    assert L.hl_action_hash(SDK_ORDER_ACTION, 7, ADDR_B) != base
    assert L.hl_action_hash(SDK_ORDER_ACTION, 7, None, 99) != base
    signer = L.HyperliquidL1Signer(KEY_A)
    sig = signer.sign_l1_action(SDK_ORDER_ACTION, 7, vault_address=ADDR_B)
    assert L.recover_hl_l1_signer(SDK_ORDER_ACTION, 7, sig, vault_address=ADDR_B) == ADDR_A


def test_hl_mainnet_only_and_action_allowlist() -> None:
    with pytest.raises(L.SignerRefusal, match="HL_TESTNET_SOURCE_REFUSED"):
        L.hl_phantom_agent(b"\x00" * 32, L.HL_SOURCE_TESTNET)
    with pytest.raises(L.SignerRefusal, match="HL_TESTNET_SOURCE_REFUSED"):
        L.hl_l1_typed_data(b"\x00" * 32, "b")
    signer = L.HyperliquidL1Signer(KEY_A)
    for bad in ({"type": "withdraw3", "amount": "1"}, {"type": "usdSend"}, {"type": "approveAgent"}, {"type": "updateLeverage"}):
        with pytest.raises(L.SignerRefusal, match="HL_ACTION_TYPE_REFUSED"):
            signer(bad, 1)
    with pytest.raises(L.SignerRefusal, match="HL_BUILDER_FIELD_REFUSED"):
        signer({**SDK_ORDER_ACTION, "builder": {"b": ADDR_B, "f": 10}}, 1)
    with pytest.raises(L.SignerConfigError):
        L.HyperliquidL1Signer(KEY_A, allowed_action_types={"order", "withdraw3"})
    wider = L.HyperliquidL1Signer(KEY_A, allowed_action_types={"order", "updateLeverage"})
    assert wider({"type": "updateLeverage", "asset": 1, "isCross": True, "leverage": 2}, 3)["v"] in (27, 28)


def test_hl_key_hygiene_env_and_expected_address() -> None:
    signer = L.HyperliquidL1Signer.from_env({L.HL_PRIVATE_KEY_ENV: KEY_A})
    assert signer.address == ADDR_A
    text = repr(signer) + str(signer)
    assert KEY_A[2:] not in text and ADDR_A not in text and L.mask_address(ADDR_A) in text
    for fn in (pickle.dumps, copy.copy, copy.deepcopy):
        with pytest.raises(TypeError):
            fn(signer)
    with pytest.raises(L.SignerConfigError, match="KEY_ENV_MISSING"):
        L.HyperliquidL1Signer.from_env({})
    with pytest.raises(L.SignerConfigError, match="KEY_ADDRESS_MISMATCH"):
        L.HyperliquidL1Signer(KEY_A, expected_address=ADDR_B)
    with pytest.raises(L.SignerConfigError) as ei:
        L.HyperliquidL1Signer("0x" + "zz" * 32)
    assert "zz" not in str(ei.value)
    with pytest.raises(L.SignerConfigError):
        L.HyperliquidL1Signer("0x" + "00" * 32)                      # zero scalar is not a key


# ================================================================================================ Signer 2: Polymarket
def _poly_order(signer_addr: str, **kw: Any) -> Dict[str, Any]:
    o = {"salt": 123456789, "maker": signer_addr, "signer": signer_addr, "taker": L.ZERO_ADDRESS,
         "tokenId": "71321045679252212594626385532706912750332728571942532289631379312455583992563", "makerAmount": "5000000",
         "takerAmount": "10000000", "expiration": "0", "nonce": "0", "feeRateBps": "0", "side": "BUY", "signatureType": 0}
    o.update(kw)
    return o


@pytest.mark.parametrize("neg_risk,contract", [(False, L.POLY_CTF_EXCHANGE), (True, L.POLY_NEG_RISK_CTF_EXCHANGE)])
def test_polymarket_round_trip(neg_risk: bool, contract: str) -> None:
    signer = L.build_polymarket_eip712_signer(KEY_A)
    order = _poly_order(ADDR_A)
    out = signer(order, neg_risk)
    assert len(out["signature"]) == 2 + 130 and len(out["order_hash"]) == 2 + 64
    assert L.recover_polymarket_signer(order, neg_risk, out["signature"]) == ADDR_A
    assert out["order_hash"] == L.polymarket_order_hash(order, neg_risk)
    td = L.polymarket_typed_data(order, neg_risk)
    assert td["domain"] == {"name": "Polymarket CTF Exchange", "version": "1", "chainId": 137, "verifyingContract": contract}
    assert td["message"]["side"] == 0 and td["message"]["makerAmount"] == 5_000_000
    # independent digest: keccak(0x1901 || domainSeparator || structHash) built by hand from the struct type string
    type_str = ("Order(uint256 salt,address maker,address signer,address taker,uint256 tokenId,uint256 makerAmount,uint256 takerAmount,"
                "uint256 expiration,uint256 nonce,uint256 feeRateBps,uint8 side,uint8 signatureType)")
    from eth_abi import encode
    m = td["message"]
    struct_hash = keccak(encode(["bytes32", "uint256", "address", "address", "address", "uint256", "uint256", "uint256", "uint256",
                                 "uint256", "uint256", "uint8", "uint8"],
                                [keccak(text=type_str), m["salt"], m["maker"], m["signer"], m["taker"], m["tokenId"], m["makerAmount"],
                                 m["takerAmount"], m["expiration"], m["nonce"], m["feeRateBps"], m["side"], m["signatureType"]]))
    dom_hash = keccak(encode(["bytes32", "bytes32", "bytes32", "uint256", "address"],
                             [keccak(text="EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"),
                              keccak(text="Polymarket CTF Exchange"), keccak(text="1"), 137, contract]))
    assert "0x" + keccak(b"\x19\x01" + dom_hash + struct_hash).hex() == out["order_hash"]


def test_polymarket_std_and_negrisk_differ_and_refusals() -> None:
    signer = L.PolymarketEip712Signer(KEY_A)
    order = _poly_order(ADDR_A)
    assert signer(order, False)["order_hash"] != signer(order, True)["order_hash"]
    with pytest.raises(L.SignerRefusal, match="POLY_SIGNER_NOT_THIS_KEY"):
        signer(_poly_order(ADDR_B), False)
    with pytest.raises(L.SignerRefusal, match="POLY_EOA_MAKER_NOT_SIGNER"):
        signer(_poly_order(ADDR_A, maker=ADDR_B), False)
    assert L.recover_polymarket_signer(_poly_order(ADDR_A, maker=ADDR_B, signatureType=2), False,
                                       signer(_poly_order(ADDR_A, maker=ADDR_B, signatureType=2), False)["signature"]) == ADDR_A
    for bad in ({"side": "HOLD"}, {"side": True}, {"signatureType": 3}, {"makerAmount": "1.5"}, {"makerAmount": 1.5},
                {"feeRateBps": "10001"}, {"tokenId": "-1"}):
        with pytest.raises(L.SignerRefusal):
            signer(_poly_order(ADDR_A, **bad), False)
    with pytest.raises(L.SignerRefusal):
        signer(_poly_order(ADDR_A), "yes")                            # neg_risk must be a bool
    o = _poly_order(ADDR_A)
    del o["nonce"]
    with pytest.raises(L.SignerRefusal, match="POLY_ORDER_FIELD_MISSING"):
        signer(o, False)


# ================================================================================================ Signer 3: Kalshi
@pytest.fixture(scope="module")
def rsa_pem() -> bytes:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


def test_kalshi_rsa_pss_verifies(rsa_pem: bytes) -> None:
    signer = L.build_kalshi_rsa_pss_signer(rsa_pem)
    msg = kalshi_signing_message(1_733_000_000_000, "POST", "/trade-api/v2/portfolio/orders?x=1")
    sig_b64 = signer(msg)
    sig = base64.b64decode(sig_b64, validate=True)
    pub = serialization.load_pem_private_key(rsa_pem, None).public_key()
    pub.verify(sig, msg, padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
    assert signer(msg) != sig_b64                                     # PSS is randomised
    pub.verify(base64.b64decode(signer.sign_request(1_733_000_000_000, "post", "/trade-api/v2/portfolio/orders?x=1")), msg,
               padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
    assert "BEGIN" not in repr(signer) and "2048" in repr(signer)
    with pytest.raises(TypeError):
        pickle.dumps(signer)
    with pytest.raises(L.SignerRefusal):
        signer(b"")


def test_kalshi_loading_paths_and_refusals(rsa_pem: bytes, tmp_path: Any) -> None:
    escaped = rsa_pem.decode().strip().replace("\n", "\\n")
    assert L.KalshiRsaPssSigner.from_env({L.KALSHI_PEM_ENV: escaped}).key_size == 2048
    f = tmp_path / "k.pem"
    f.write_bytes(rsa_pem)
    os.chmod(f, 0o600)   # the loader refuses a group/world-readable key on POSIX (W62 key-file rules); Linux CI's umask gives 644
    assert L.KalshiRsaPssSigner.from_env({L.KALSHI_PEM_PATH_ENV: str(f)}).key_size == 2048
    assert L.build_kalshi_rsa_pss_signer(pem_path=f).key_size == 2048
    with pytest.raises(L.SignerConfigError, match="KEY_ENV_MISSING"):
        L.KalshiRsaPssSigner.from_env({})
    small = rsa.generate_private_key(public_exponent=65537, key_size=1024).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    with pytest.raises(L.SignerConfigError, match="KALSHI_KEY_TOO_SMALL"):
        L.KalshiRsaPssSigner(small)
    ec_pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                                  serialization.NoEncryption())
    with pytest.raises(L.SignerConfigError, match="KALSHI_KEY_NOT_RSA"):
        L.KalshiRsaPssSigner(ec_pem)
    with pytest.raises(L.SignerConfigError) as ei:
        L.KalshiRsaPssSigner(b"-----BEGIN PRIVATE KEY-----\nnot-a-key\n-----END PRIVATE KEY-----\n")
    assert "not-a-key" not in str(ei.value)


# ================================================================================================ Signer 4: EVM + DeFi
def _tx(**kw: Any) -> Dict[str, Any]:
    t = {"to": POOL, "nonce": 7, "gas": 300_000, "maxFeePerGas": 40 * 10 ** 9, "maxPriorityFeePerGas": 2 * 10 ** 9, "value": 0,
         "data": "0x"}
    t.update(kw)
    return t


def test_evm_eip1559_round_trip_all_mainnet_chains() -> None:
    assert L.MAINNET_EVM_CHAIN_IDS == frozenset({1, 10, 56, 137, 8453, 42161, 43114, 999, 130, 146})
    for chain in sorted(L.MAINNET_EVM_CHAIN_IDS):
        signer = L.build_evm_eip1559_signer(chain, KEY_A, expected_address=ADDR_A,
                                            allowed_calls={POOL: [L.DEFI_SELECTORS["aave_v3_supply"]]})
        data = L.encode_defi_calldata("aave_v3_supply", asset=USDC, amount=1_000_000, on_behalf_of=ADDR_A)
        out = signer.sign_transaction(_tx(data=data))
        assert out.raw_tx.startswith("0x02") and out.chain_id == chain and out.sender == ADDR_A
        assert Account.recover_transaction(out.raw_tx) == ADDR_A
        assert "0x" + keccak(bytes.fromhex(out.raw_tx[2:])).hex() == out.tx_hash
        assert validate_evm_raw_tx(out.raw_tx)                       # the relay transport takes it as is
    from eth_account.typed_transactions import TypedTransaction
    from hexbytes import HexBytes
    decoded = TypedTransaction.from_bytes(HexBytes(out.raw_tx)).as_dict()
    assert decoded["chainId"] == max(L.MAINNET_EVM_CHAIN_IDS) and decoded["nonce"] == 7 and decoded["gas"] == 300_000
    assert decoded["maxFeePerGas"] == 40 * 10 ** 9 and decoded["maxPriorityFeePerGas"] == 2 * 10 ** 9
    assert "0x" + bytes(decoded["data"]).hex() == data


@pytest.mark.parametrize("chain", [0, 5, 1337, 31337, 11155111, 84532, 421614, 998, "1", True])
def test_evm_refuses_non_mainnet_chain(chain: Any) -> None:
    with pytest.raises(L.SignerConfigError, match="EVM_CHAIN_NOT_MAINNET"):
        L.EvmEip1559Signer(KEY_A, chain)


@pytest.mark.parametrize("bad", [
    {"maxFeePerGas": 1, "maxPriorityFeePerGas": 2}, {"maxPriorityFeePerGas": 0}, {"value": -1}, {"value": 1.0}, {"nonce": -1},
    {"nonce": True}, {"gas": 20_999}, {"gas": 30_000_001}, {"to": None}, {"to": L.ZERO_ADDRESS}, {"chainId": 10}, {"type": 0},
    {"gasPrice": 1}, {"data": "0x123"}, {"from": ADDR_B}, {"maxFeePerGas": Decimal("1.5")},
])
def test_evm_tx_validation(bad: Dict[str, Any]) -> None:
    with pytest.raises(L.SignerRefusal):
        L.EvmEip1559Signer(KEY_A, 1, allow_any_call=True).sign_transaction(_tx(**bad))


def test_evm_forbidden_approvals() -> None:
    signer = L.EvmEip1559Signer(KEY_A, 42161, approval_spenders=[POOL], allow_any_call=True)   # W62 B3: needs a listed spender
    from eth_abi import encode
    approve = lambda amt: "0x" + L.SEL_APPROVE + encode(["address", "uint256"], [POOL, amt]).hex()
    with pytest.raises(L.SignerRefusal, match="UNLIMITED_APPROVAL_FORBIDDEN"):
        signer.sign_transaction(_tx(to=USDC, data=approve(L.MAX_UINT256)))
    with pytest.raises(L.SignerRefusal, match="UNLIMITED_APPROVAL_FORBIDDEN"):
        signer.sign_transaction(_tx(to=USDC, data=approve(2 ** 255)))
    assert signer.sign_transaction(_tx(to=USDC, data=approve(5_000_000))).raw_tx.startswith("0x02")       # exact allowance is fine
    assert signer.sign_transaction(_tx(to=USDC, data=approve(0))).raw_tx.startswith("0x02")               # revoke is fine
    inc = "0x" + L.SEL_INCREASE_ALLOWANCE + encode(["address", "uint256"], [POOL, L.MAX_UINT256]).hex()
    with pytest.raises(L.SignerRefusal, match="UNLIMITED_APPROVAL_FORBIDDEN"):
        signer.sign_transaction(_tx(to=USDC, data=inc))
    p2 = "0x" + L.SEL_PERMIT2_APPROVE + encode(["address", "address", "uint160", "uint48"], [USDC, POOL, 2 ** 160 - 1, 2 ** 48 - 1]).hex()
    with pytest.raises(L.SignerRefusal, match="UNLIMITED_APPROVAL_FORBIDDEN"):
        signer.sign_transaction(_tx(to=USDC, data=p2))
    for_all = lambda flag: "0x" + L.SEL_SET_APPROVAL_FOR_ALL + encode(["address", "bool"], [POOL, flag]).hex()
    with pytest.raises(L.SignerRefusal, match="SET_APPROVAL_FOR_ALL_FORBIDDEN"):
        signer.sign_transaction(_tx(to=USDC, data=for_all(True)))
    assert signer.sign_transaction(_tx(to=USDC, data=for_all(False))).raw_tx.startswith("0x02")
    with pytest.raises(L.SignerRefusal, match="APPROVE_CALLDATA_MALFORMED"):
        signer.sign_transaction(_tx(to=USDC, data="0x" + L.SEL_APPROVE + "00" * 10))
    assert keccak(text="approve(address,uint256)")[:4].hex() == L.SEL_APPROVE
    assert keccak(text="setApprovalForAll(address,bool)")[:4].hex() == L.SEL_SET_APPROVAL_FOR_ALL
    assert keccak(text="increaseAllowance(address,uint256)")[:4].hex() == L.SEL_INCREASE_ALLOWANCE
    assert keccak(text="approve(address,address,uint160,uint48)")[:4].hex() == L.SEL_PERMIT2_APPROVE


def test_defi_selectors_match_known_onchain_values() -> None:
    assert L.DEFI_SELECTORS == {
        "aave_v3_supply": "617ba037", "aave_v3_withdraw": "69328dec", "aave_v3_repay": "573ade81", "erc4626_deposit": "6e553f65",
        "erc4626_redeem": "ba087652", "univ3_mint": "88316456", "univ3_increase_liquidity": "219f5d17",
        "univ3_decrease_liquidity": "0c49ccbe", "univ3_collect": "fc6f7865",
    }


def _decode(calldata: str, types: List[str]) -> Tuple[str, tuple]:
    raw = bytes.fromhex(calldata[2:])
    return raw[:4].hex(), abi_decode(types, raw[4:])


def test_defi_calldata_decodes_exactly() -> None:
    T = (WETH, USDC) if int(WETH, 16) < int(USDC, 16) else (USDC, WETH)
    cases = [
        ("aave_v3_supply", dict(asset=USDC, amount=10 ** 6, on_behalf_of=ADDR_A, referral_code=0), ["address", "uint256", "address", "uint16"],
         (USDC, 10 ** 6, ADDR_A, 0)),
        ("aave_v3_withdraw", dict(asset=USDC, amount=L.MAX_UINT256, to=ADDR_A), ["address", "uint256", "address"],
         (USDC, L.MAX_UINT256, ADDR_A)),
        ("aave_v3_repay", dict(asset=USDC, amount=5, on_behalf_of=ADDR_A), ["address", "uint256", "uint256", "address"], (USDC, 5, 2, ADDR_A)),
        ("erc4626_deposit", dict(assets=10 ** 18, receiver=ADDR_A), ["uint256", "address"], (10 ** 18, ADDR_A)),
        ("erc4626_redeem", dict(shares=77, receiver=ADDR_A, owner=ADDR_A), ["uint256", "address", "address"], (77, ADDR_A, ADDR_A)),
        ("univ3_mint", dict(token0=T[0], token1=T[1], fee=500, tick_lower=-600, tick_upper=600, amount0_desired=10, amount1_desired=20,
                            amount0_min=9, amount1_min=18, recipient=ADDR_A, deadline=1_900_000_000),
         ["(address,address,uint24,int24,int24,uint256,uint256,uint256,uint256,address,uint256)"],
         ((T[0], T[1], 500, -600, 600, 10, 20, 9, 18, ADDR_A, 1_900_000_000),)),
        ("univ3_increase_liquidity", dict(token_id=42, amount0_desired=1, amount1_desired=2, amount0_min=0, amount1_min=1,
                                          deadline=1_900_000_000),
         ["(uint256,uint256,uint256,uint256,uint256,uint256)"], ((42, 1, 2, 0, 1, 1_900_000_000),)),
        ("univ3_decrease_liquidity", dict(token_id=42, liquidity=10 ** 12, amount0_min=0, amount1_min=0, deadline=1_900_000_000),
         ["(uint256,uint128,uint256,uint256,uint256)"], ((42, 10 ** 12, 0, 0, 1_900_000_000),)),
        ("univ3_collect", dict(token_id=42, recipient=ADDR_A), ["(uint256,address,uint128,uint128)"],
         ((42, ADDR_A, L.MAX_UINT128, L.MAX_UINT128),)),
    ]
    for name, params, types, expected in cases:
        sel, vals = _decode(L.encode_defi_calldata(name, **params), types)
        assert sel == L.DEFI_SELECTORS[name], name
        norm = lambda v: v.lower() if isinstance(v, str) else (tuple(norm(x) for x in v) if isinstance(v, tuple) else v)
        assert norm(tuple(vals)) == norm(expected), name


@pytest.mark.parametrize("name,params", [
    ("aave_v3_supply", dict(asset=USDC, amount=0, on_behalf_of=ADDR_A)),
    ("aave_v3_supply", dict(asset=L.ZERO_ADDRESS, amount=1, on_behalf_of=ADDR_A)),
    ("aave_v3_supply", dict(asset=USDC, amount=1.0, on_behalf_of=ADDR_A)),
    ("aave_v3_repay", dict(asset=USDC, amount=1, on_behalf_of=ADDR_A, interest_rate_mode=1)),
    ("erc4626_deposit", dict(assets=-5, receiver=ADDR_A)),
    ("univ3_mint", dict(token0=USDC, token1=WETH, fee=500, tick_lower=-600, tick_upper=600, amount0_desired=1, amount1_desired=1,
                        amount0_min=0, amount1_min=0, recipient=ADDR_A, deadline=1) if int(USDC, 16) > int(WETH, 16) else
     dict(token0=WETH, token1=USDC, fee=500, tick_lower=-600, tick_upper=600, amount0_desired=1, amount1_desired=1, amount0_min=0,
          amount1_min=0, recipient=ADDR_A, deadline=1)),
    ("univ3_mint", dict(token0=WETH, token1=USDC, fee=123, tick_lower=-600, tick_upper=600, amount0_desired=1, amount1_desired=1,
                        amount0_min=0, amount1_min=0, recipient=ADDR_A, deadline=1)),
    ("univ3_mint", dict(token0=WETH, token1=USDC, fee=500, tick_lower=600, tick_upper=600, amount0_desired=1, amount1_desired=1,
                        amount0_min=0, amount1_min=0, recipient=ADDR_A, deadline=1)),
    ("univ3_mint", dict(token0=WETH, token1=USDC, fee=500, tick_lower=-900000, tick_upper=600, amount0_desired=1, amount1_desired=1,
                        amount0_min=0, amount1_min=0, recipient=ADDR_A, deadline=1)),
    ("univ3_increase_liquidity", dict(token_id=1, amount0_desired=5, amount1_desired=0, amount0_min=6, amount1_min=0, deadline=1)),
    ("univ3_decrease_liquidity", dict(token_id=1, liquidity=2 ** 128, amount0_min=0, amount1_min=0, deadline=1)),
    ("univ3_collect", dict(token_id=1, recipient=ADDR_A, amount0_max=0, amount1_max=0)),
    ("univ3_collect", dict(token_id=1)),
    ("transfer_everything", dict()),
])
def test_defi_refusals(name: str, params: Dict[str, Any]) -> None:
    with pytest.raises(L.SignerRefusal):
        L.encode_defi_calldata(name, **params)


def test_evm_sign_defi_call_and_key_hygiene() -> None:
    signer = L.EvmEip1559Signer.from_env(8453, {L.EVM_PRIVATE_KEY_ENV: KEY_B},
                                         allowed_calls={POOL: [L.DEFI_SELECTORS["erc4626_deposit"]]})
    out = signer.sign_defi_call("erc4626_deposit", to=POOL, nonce=0, gas=200_000, max_fee_per_gas=10 ** 9,
                                max_priority_fee_per_gas=10 ** 8, assets=10 ** 6, receiver=ADDR_B)
    assert Account.recover_transaction(out.raw_tx) == ADDR_B
    assert KEY_B[2:] not in repr(signer) + repr(out) and ADDR_B not in repr(signer)
    capped = L.EvmEip1559Signer(KEY_B, 1, max_fee_cap_wei=10 ** 9, allow_any_call=True)
    with pytest.raises(L.SignerRefusal, match="EVM_MAX_FEE_ABOVE_CAP"):
        capped.sign_transaction(_tx(maxFeePerGas=2 * 10 ** 9, maxPriorityFeePerGas=1))
    with pytest.raises(TypeError):
        pickle.dumps(signer)


# ================================================================================================ Signer 5: Coinbase CDP JWT
def _pem(key: Any) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


def test_coinbase_es256_rest_jwt_verifies() -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    name = "organizations/org-1/apiKeys/key-9a8b"
    signer = L.CoinbaseCdpJwtSigner(name, _pem(key).decode(), clock_s=lambda: 1_733_000_000.7)
    tok = signer.rest_jwt("post", "/api/v3/brokerage/orders?ignored=1")
    header, claims = L.verify_jwt(tok, key.public_key())
    assert header["alg"] == "ES256" and header["kid"] == name and header["typ"] == "JWT" and len(header["nonce"]) == 32
    assert claims == {"sub": name, "iss": "cdp", "nbf": 1_733_000_000, "exp": 1_733_000_120,
                      "uri": "POST api.coinbase.com/api/v3/brokerage/orders"}
    sig = L.b64url_decode(tok.rsplit(".", 1)[1])
    assert len(sig) == 64                                              # raw r || s, not DER
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    key.public_key().verify(encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big")),
                            tok.rsplit(".", 1)[0].encode(), ec.ECDSA(hashes.SHA256()))
    h2, _ = L.verify_jwt(signer.rest_jwt("GET", "/api/v3/brokerage/accounts"), key.public_key())
    assert h2["nonce"] != header["nonce"]
    tampered = tok.split(".")
    tampered[1] = L.b64url(json.dumps({**claims, "exp": 9_999_999_999}, separators=(",", ":")).encode())
    with pytest.raises(L.SignerError, match="JWT_VERIFY_FAILED"):
        L.verify_jwt(".".join(tampered), key.public_key())
    assert signer.rest_headers("GET", "/api/v3/brokerage/accounts")["Authorization"].startswith("Bearer ey")
    assert "BEGIN" not in repr(signer) and "org-1" not in repr(signer)


def _leak_surface(e: BaseException) -> str:
    return " ".join([repr(e), repr(e.args), repr(e.__context__), repr(e.__cause__), repr(getattr(e, "object", None))])


def test_non_ascii_key_text_never_leaks_the_key_into_the_exception(rsa_pem: bytes) -> None:
    body = rsa_pem.decode().splitlines()[3]                           # a line of key material
    bom_env = "﻿" + rsa_pem.decode().strip().replace("\n", "\\n")
    with pytest.raises(L.SignerConfigError, match="PEM_NOT_ASCII") as e1:
        L.KalshiRsaPssSigner.from_env({L.KALSHI_PEM_ENV: bom_env})
    with pytest.raises(L.SignerConfigError, match="PEM_NOT_ASCII") as e2:
        L.KalshiRsaPssSigner(rsa_pem.replace(b"-----END", "“".encode() + b"-----END"))
    ec_pem = _pem(ec.generate_private_key(ec.SECP256R1()))
    ec_body = ec_pem.decode().splitlines()[1]
    name = "organizations/org-1/apiKeys/key-9a8b"
    with pytest.raises(L.SignerConfigError, match="CDP_SECRET_NOT_ASCII") as e3:
        L.CoinbaseCdpJwtSigner(name, "﻿" + ec_pem.decode())
    with pytest.raises(L.SignerConfigError, match="CDP_SECRET_NOT_ASCII") as e4:
        L.CoinbaseCdpJwtSigner(name, "﻿".encode() + ec_pem)
    for exc, secret in ((e1, body), (e2, body), (e3, ec_body), (e4, ec_body)):
        assert secret not in _leak_surface(exc.value)


def test_coinbase_es256_jwt_decodes_with_pyjwt() -> None:
    jwt = pytest.importorskip("jwt")                                    # independent implementation, not the module's verify_jwt
    key = ec.generate_private_key(ec.SECP256R1())
    name = "organizations/org-1/apiKeys/key-9a8b"
    signer = L.CoinbaseCdpJwtSigner(name, _pem(key).decode(), clock_s=lambda: 1_733_000_000.7)
    tok = signer.rest_jwt("GET", "/api/v3/brokerage/accounts")
    claims = jwt.decode(tok, key.public_key(), algorithms=["ES256"], options={"verify_exp": False, "verify_nbf": False})
    assert claims["uri"] == "GET api.coinbase.com/api/v3/brokerage/accounts" and claims["iss"] == "cdp" and claims["sub"] == name
    assert jwt.get_unverified_header(tok)["kid"] == name


def test_coinbase_ed25519_pem_and_raw_and_ws() -> None:
    key = ed25519.Ed25519PrivateKey.generate()
    signer = L.CoinbaseCdpJwtSigner("kid-ed", _pem(key), clock_s=lambda: 100)
    header, claims = L.verify_jwt(signer.ws_jwt(), key.public_key())
    assert header["alg"] == "EdDSA" and "uri" not in claims and claims["exp"] - claims["nbf"] == 120
    seed = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
    pub = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    raw_signer = L.CoinbaseCdpJwtSigner.from_env({L.COINBASE_KEY_NAME_ENV: "kid-raw",
                                                  L.COINBASE_SECRET_ENV: base64.b64encode(seed + pub).decode()})
    _, c = L.verify_jwt(raw_signer.rest_jwt("DELETE", "/api/v3/brokerage/orders/batch_cancel"), key.public_key())
    assert c["uri"] == "DELETE api.coinbase.com/api/v3/brokerage/orders/batch_cancel"
    with pytest.raises(L.SignerConfigError, match="CDP_ED25519_PUBLIC_MISMATCH"):
        L.CoinbaseCdpJwtSigner("k", base64.b64encode(seed + b"\x00" * 32).decode())


def test_coinbase_refusals() -> None:
    key = _pem(ec.generate_private_key(ec.SECP256R1()))
    signer = L.CoinbaseCdpJwtSigner("k1", key)
    for host in ("api-sandbox.coinbase.com", "api.exchange.coinbase.com", "API.coinbase.com", "evil.com"):
        with pytest.raises(L.SignerRefusal, match="CDP_HOST_REFUSED"):
            signer.rest_jwt("GET", "/api/v3/brokerage/accounts", host)
    with pytest.raises(L.SignerRefusal):
        signer.rest_jwt("TRACE", "/x")
    with pytest.raises(L.SignerRefusal):
        signer.rest_jwt("GET", "no-leading-slash")
    with pytest.raises(L.SignerConfigError, match="CDP_LIFETIME_INVALID"):
        L.CoinbaseCdpJwtSigner("k1", key, lifetime_s=121)
    with pytest.raises(L.SignerConfigError, match="CDP_EC_CURVE_NOT_P256"):
        L.CoinbaseCdpJwtSigner("k1", _pem(ec.generate_private_key(ec.SECP384R1())))
    with pytest.raises(L.SignerConfigError, match="CDP_KEY_TYPE_REFUSED"):
        L.CoinbaseCdpJwtSigner("k1", _pem(rsa.generate_private_key(public_exponent=65537, key_size=2048)))
    with pytest.raises(L.SignerConfigError, match="CDP_KEY_NAME_INVALID"):
        L.CoinbaseCdpJwtSigner("bad name", key)
    with pytest.raises(TypeError):
        pickle.dumps(signer)


# ================================================================================================ pooled HTTP: fakes
class FakeResp:
    def __init__(self, status: int, body: bytes, will_close: bool) -> None:
        self.status, self._body, self.will_close, self._closed = status, body, will_close, False

    def read(self, n: int) -> bytes:
        self._closed = True
        return self._body[:n]

    def isclosed(self) -> bool:
        return self._closed


Responder = Callable[["FakeConn", str, str, Dict[str, str], Optional[bytes]], Any]


class FakeConn:
    def __init__(self, net: "FakeNet", host: str, ip: str) -> None:
        self.net, self.host, self.ip = net, host, ip
        self.alive, self.closed, self.requests = True, False, []
        self.sock = object()
        self._pending: Any = None

    def connect(self) -> None:
        if self.net.connect_error:
            raise self.net.connect_error

    def request(self, method: str, target: str, body: Optional[bytes] = None, headers: Optional[Dict[str, str]] = None) -> None:
        self.requests.append((method, target, dict(headers or {}), body))
        self.net.wire.append((self.ip, method, target, body))
        self._pending = self.net.responder(self, method, target, dict(headers or {}), body)

    def getresponse(self) -> FakeResp:
        r = self._pending
        if isinstance(r, BaseException):
            raise r
        if callable(r):
            r = r()
        status, body, will_close = r
        return FakeResp(status, body, will_close)

    def close(self) -> None:
        self.closed = True


class FakeNet:
    def __init__(self, responder: Responder, addrs: Tuple[str, ...] = (PUBLIC_IP,)) -> None:
        self.responder, self.addrs = responder, addrs
        self.conns: List[FakeConn] = []
        self.wire: List[Tuple[Any, ...]] = []
        self.connect_error: Optional[BaseException] = None
        self.resolved: List[str] = []
        self.now = 1000.0

    def resolver(self, host: str, port: int) -> List[str]:
        assert port == 443
        self.resolved.append(host)
        return list(self.addrs)

    def factory(self, host: str, ip: str, ct: float, rt: float, ctx: ssl.SSLContext) -> FakeConn:
        assert ctx.minimum_version >= ssl.TLSVersion.TLSv1_2 and ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
        c = FakeConn(self, host, ip)
        self.conns.append(c)
        return c

    def client(self, **kw: Any) -> P.PooledMainnetHttpClient:
        kw.setdefault("allow_network", True)
        return P.PooledMainnetHttpClient(resolver=self.resolver, connection_factory=self.factory, clock=lambda: self.now,
                                         liveness_probe=lambda c: c.alive and not c.closed, **kw)


def ok(body: bytes = b'{"ok":true}', status: int = 200, will_close: bool = False) -> Responder:
    return lambda conn, m, t, h, b: (status, body, will_close)


HL_INFO = "https://api.hyperliquid.xyz/info"


# ================================================================================================ pooled HTTP: gates
def test_pool_default_is_network_blocked() -> None:
    net = FakeNet(ok())
    c = P.PooledMainnetHttpClient(resolver=net.resolver, connection_factory=net.factory)
    with pytest.raises(P.PooledNetworkBlocked, match="NETWORK_DISABLED"):
        c.request("POST", HL_INFO, {}, "{}")
    assert net.resolved == [] and net.conns == [] and P.LIVE_ORDER_CAPABLE is False and P.STRICT_MAINNET_ONLY is True


@pytest.mark.parametrize("url,code", [
    ("https://api.hyperliquid-testnet.xyz/info", "TESTNET_REFUSED"), ("https://testnet.binancefuture.com/fapi/v1/order", "TESTNET_REFUSED"),
    ("https://api-demo.bybit.com/v5/order/create", "TESTNET_REFUSED"), ("https://clob-staging.polymarket.com/order", "TESTNET_REFUSED"),
    ("https://demo-api.kalshi.co/trade-api/v2/x", "TESTNET_REFUSED"), ("https://test.deribit.com/api/v2/x", "TESTNET_REFUSED"),
    ("https://api.sandbox.example.com/x", "TESTNET_REFUSED"),
    ("http://api.hyperliquid.xyz/info", "URL_NOT_HTTPS"), ("https://api.hyperliquid.xyz:8443/info", "URL_PORT_REFUSED"),
    ("https://user:pw@api.hyperliquid.xyz/info", "URL_USERINFO_REFUSED"), ("https://127.0.0.1/info", "SSRF_IP_LITERAL_REFUSED"),
    ("https://0x7f.1/info", "SSRF_NONCANONICAL_IP_LITERAL"), ("https://localhost/info", "SSRF_LOCAL_HOSTNAME_REFUSED"),
    ("https://evil.example.com/info", "HOST_NOT_ON_MAINNET_ALLOWLIST"), ("https://api.hyperliquid.xyz/info#x", "URL_FRAGMENT_REFUSED"),
])
def test_pool_refuses_non_mainnet_urls(url: str, code: str) -> None:
    net = FakeNet(ok())
    with pytest.raises(P.PooledUrlRefused) as ei:
        net.client().request("GET", url)
    assert ei.value.code == code and ei.value.pre_wire is True and net.conns == [] and net.resolved == []


@pytest.mark.parametrize("addrs", [("10.0.0.5",), ("127.0.0.1",), ("169.254.169.254",), ("::1",), ("fe80::1%eth0",),
                                   ("::ffff:127.0.0.1",), ("0.0.0.0",), ("224.0.0.1",), (PUBLIC_IP, "192.168.1.1"), ("100.64.0.1",),
                                   ("not-an-ip",)])
def test_pool_ssrf_dns_rebinding_block(addrs: Tuple[str, ...]) -> None:
    net = FakeNet(ok(), addrs=addrs)
    with pytest.raises(P.PooledUrlRefused) as ei:
        net.client().request("GET", HL_INFO)
    assert ei.value.code in ("SSRF_DNS_PRIVATE_ADDRESS", "SSRF_DNS_UNPARSEABLE") and net.conns == [] and net.wire == []


def test_pool_header_and_method_checks() -> None:
    net = FakeNet(ok())
    c = net.client()
    for hdrs, code in (({"Host": "evil"}, "HEADER_FORBIDDEN"), ({"X-A": "a\r\nInjected: 1"}, "HEADER_VALUE_INVALID"),
                       ({"Bad Name": "x"}, "HEADER_NAME_INVALID"), ({"X-A": "1", "x-a": "2"}, "HEADER_DUPLICATE"),
                       ({"Connection": "close"}, "HEADER_FORBIDDEN")):
        with pytest.raises(P.PooledUrlRefused, match=code):
            c.request("POST", HL_INFO, hdrs, "{}")
    with pytest.raises(P.PooledUrlRefused, match="METHOD_REFUSED"):
        c.request("CONNECT", HL_INFO)
    with pytest.raises(P.PooledUrlRefused, match="BODY_ON_READ_REFUSED"):
        c.request("GET", HL_INFO, {}, "x")
    assert net.conns == []
    assert P.PooledMainnetHttpClient(extra_hosts=["rpc.mainnet-provider.io"]).extra_hosts == frozenset({"rpc.mainnet-provider.io"})
    with pytest.raises(Exception):
        P.PooledMainnetHttpClient(extra_hosts=["rpc.sepolia.io"])


# ================================================================================================ pooled HTTP: keep-alive behaviour
def test_pool_keepalive_reuse_and_stats() -> None:
    net = FakeNet(ok())
    with net.client() as c:
        for _ in range(5):
            assert c.request("POST", HL_INFO, {"Content-Type": "application/json"}, '{"type":"meta"}') == (200, b'{"ok":true}')
        st = c.stats()
        assert len(net.conns) == 1 and len(net.conns[0].requests) == 5
        assert st["pool_misses"] == 1 and st["pool_hits"] == 4 and st["connects"] == 1 and st["requests"] == 5
        assert st["latency_hit_ms"]["count"] == 4 and st["latency_miss_ms"]["count"] == 1 and st["idle_connections"] == 1
        assert st["idle_hosts"] == ["api.hyperliquid.xyz"]
        sent_headers = net.conns[0].requests[0][2]
        assert sent_headers["Accept-Encoding"] == "identity" and net.conns[0].requests[0][1] == "/info"
    assert net.conns[0].closed and c.closed
    with pytest.raises(P.PooledNetworkBlocked, match="CLIENT_CLOSED"):
        c.request("GET", HL_INFO)


def test_pool_idle_ttl_and_dead_socket_eviction() -> None:
    net = FakeNet(ok())
    c = net.client(idle_ttl_s=10)
    c.request("GET", HL_INFO)
    net.now += 11
    c.request("GET", HL_INFO)
    assert len(net.conns) == 2 and net.conns[0].closed and c.stats()["evicted_ttl"] == 1
    net.conns[1].alive = False                                         # server closed the idle socket
    c.request("POST", HL_INFO, {}, "{}")
    assert len(net.conns) == 3 and c.stats()["evicted_dead"] == 1
    assert net.conns[1].requests and all(r[0] == "GET" for r in net.conns[1].requests)   # the POST never touched the dead socket


def test_pool_server_close_is_not_pooled() -> None:
    net = FakeNet(ok(will_close=True))
    c = net.client()
    c.request("GET", HL_INFO)
    c.request("GET", HL_INFO)
    assert len(net.conns) == 2 and all(x.closed for x in net.conns) and c.idle_count() == 0 and c.stats()["closed_by_server"] == 2


def test_pool_redirect_returned_never_followed() -> None:
    net = FakeNet(lambda conn, m, t, h, b: (302, b"", False))
    status, raw = net.client().request("POST", HL_INFO, {}, "{}")
    assert status == 302 and len(net.wire) == 1


def test_get_retried_once_on_fresh_connection() -> None:
    calls = {"n": 0}

    def responder(conn: FakeConn, m: str, t: str, h: Dict[str, str], b: Any) -> Any:
        calls["n"] += 1
        return http.client.RemoteDisconnected("closed") if calls["n"] == 1 else (200, b"ok", False)

    net = FakeNet(responder)
    c = net.client()
    assert c.request("GET", HL_INFO) == (200, b"ok")
    assert len(net.conns) == 2 and net.conns[0].closed and c.stats()["get_retries"] == 1


def test_get_gives_up_after_retries() -> None:
    net = FakeNet(lambda conn, m, t, h, b: ConnectionResetError("rst"))
    with pytest.raises(P.ReadFailed) as ei:
        net.client(get_retries=1).request("GET", HL_INFO)
    assert ei.value.pre_wire is False and len(net.wire) == 2


@pytest.mark.parametrize("method", ["POST", "DELETE", "PUT", "PATCH"])
@pytest.mark.parametrize("err", [http.client.RemoteDisconnected("x"), ConnectionResetError("x"), socket.timeout("x"),
                                 BrokenPipeError("x"), http.client.BadStatusLine("x")])
def test_write_never_retried_after_bytes_hit_wire(method: str, err: BaseException) -> None:
    net = FakeNet(lambda conn, m, t, h, b: err)
    secret = "sk-live-SUPERSECRETVALUE1234567890"
    c = net.client(get_retries=3)
    with pytest.raises(P.ConnectionDroppedUncertain) as ei:
        c.request(method, "https://api.bybit.com/v5/order/create", {"X-BAPI-API-KEY": secret}, '{"orderLinkId":"ax1"}')
    assert len(net.wire) == 1 and ei.value.pre_wire is False and ei.value.code == "CONNECTION_DROPPED_UNCERTAIN"
    assert secret not in str(ei.value) and "orderLinkId" not in str(ei.value) and c.stats()["uncertain_drops"] == 1
    assert c.idle_count() == 0 and net.conns[0].closed


def test_connect_failure_is_pre_wire_and_tries_next_address() -> None:
    net = FakeNet(ok(), addrs=(PUBLIC_IP, "8.8.8.8"))
    net.connect_error = ssl.SSLError("handshake")
    with pytest.raises(P.ConnectFailed) as ei:
        net.client().request("POST", HL_INFO, {}, "{}")
    assert ei.value.pre_wire is True and len(net.conns) == 2 and net.wire == []


def test_response_too_large() -> None:
    net = FakeNet(ok(body=b"x" * 2048))
    with pytest.raises(P.ResponseTooLarge):
        net.client(max_response_bytes=1024).request("GET", HL_INFO)
    assert net.conns[0].closed


def test_pool_bounded_under_concurrency() -> None:
    barrier = threading.Barrier(6)

    def responder(conn: FakeConn, m: str, t: str, h: Dict[str, str], b: Any) -> Any:
        def later() -> Tuple[int, bytes, bool]:
            barrier.wait(timeout=5)
            return 200, b"ok", False
        return later

    net = FakeNet(responder)
    c = net.client(max_idle_per_host=2, max_idle_total=2)
    errors: List[BaseException] = []

    def worker() -> None:
        try:
            assert c.request("GET", HL_INFO) == (200, b"ok")
        except BaseException as e:                                     # pragma: no cover - surfaced below
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert not errors and len(net.conns) == 6
    assert c.idle_count() == 2 and c.stats()["evicted_overflow"] == 4 and sum(x.closed for x in net.conns) == 4
    c.close()
    assert all(x.closed for x in net.conns)


def test_scrub_and_repr_hygiene() -> None:
    raw = ("Bearer eyJhbGciOiJFUzI1NiJ9.eyJzdWIiOiJ4In0.sig api_key=abcdef123456 0x" + "ab" * 32 + " secret=hunter2hunter2")
    out = P.scrub(raw, ["hunter2hunter2"])
    assert "eyJhbGci" not in out and "abcdef123456" not in out and "ab" * 32 not in out and "hunter2" not in out
    net = FakeNet(ok())
    c = net.client(secrets=["my-private-token-value"])
    c.request("GET", HL_INFO)
    assert "token" not in repr(c) and "hyperliquid" not in repr(c)
    with pytest.raises(TypeError):
        pickle.dumps(c)


# ================================================================================================ real connection class (no network)
def test_pinned_connection_sets_nodelay_sni_and_pins_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: Dict[str, Any] = {}

    class Sock:
        def setsockopt(self, *a: Any) -> None:
            seen["opt"] = a

        def close(self) -> None:
            seen["closed"] = True

    class Tls:
        def settimeout(self, t: float) -> None:
            seen["read_timeout"] = t

    class Ctx:
        def wrap_socket(self, sock: Any, server_hostname: str) -> Tls:
            seen["sni"] = server_hostname
            return Tls()

    def create_connection(addr: Tuple[str, int], timeout: float) -> Sock:
        seen["addr"], seen["connect_timeout"] = addr, timeout
        return Sock()

    monkeypatch.setattr(P.socket, "create_connection", create_connection)
    conn = P.PinnedKeepAliveHTTPSConnection("api.hyperliquid.xyz", PUBLIC_IP, connect_timeout_s=2.0, read_timeout_s=7.0,
                                            context=Ctx())  # type: ignore[arg-type]
    conn.connect()
    assert seen["addr"] == (PUBLIC_IP, 443) and seen["sni"] == "api.hyperliquid.xyz"
    assert seen["opt"] == (socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    assert seen["connect_timeout"] == 2.0 and seen["read_timeout"] == 7.0

    class BadCtx:
        def wrap_socket(self, sock: Any, server_hostname: str) -> Any:
            raise ssl.SSLCertVerificationError("bad cert")

    seen.clear()
    conn2 = P.PinnedKeepAliveHTTPSConnection("api.hyperliquid.xyz", PUBLIC_IP, connect_timeout_s=2.0, read_timeout_s=7.0,
                                             context=BadCtx())  # type: ignore[arg-type]
    with pytest.raises(ssl.SSLError):
        conn2.connect()
    assert seen.get("closed") is True                                  # no leaked TCP socket


def test_tls_context_and_liveness_probe() -> None:
    ctx = P.make_tls_context()
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_3 and ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
    assert P.make_tls_context("1.2").minimum_version == ssl.TLSVersion.TLSv1_2
    with pytest.raises(ValueError):
        P.make_tls_context("1.0")
    a, b = socket.socketpair()

    class C:
        sock = a

    try:
        assert P.idle_connection_alive(C()) is True
        b.close()
        assert P.idle_connection_alive(C()) is False                    # EOF from the server side
    finally:
        a.close()

    class NoSock:
        sock = None

    assert P.idle_connection_alive(NoSock()) is False


# ================================================================================================ adapters + real transports
def test_hl_transport_with_real_signer_over_pool() -> None:
    signer = L.build_hl_l1_signer(KEY_A)
    posted: List[Dict[str, Any]] = []

    def responder(conn: FakeConn, m: str, t: str, h: Dict[str, str], b: Any) -> Any:
        doc = json.loads(b)
        posted.append(doc)
        if t == "/exchange":
            return 200, json.dumps({"status": "ok", "response": {"type": "order", "data": {"statuses": [
                {"resting": {"oid": 77}}]}}}).encode(), False
        return 200, b'{"status":"unknownOid"}', False

    net = FakeNet(responder)
    pool = net.client()
    tr = HLUniversalTransport([HLMarket("BTC", 0, 5)], user_address=ADDR_A, sign_action=signer, http_post=pool.as_hl_post(),
                              allow_network=True, armed=True)
    cloid = "0x" + "ab" * 16
    ans = tr.submit({"venue": "hyperliquid", "symbol": "BTC", "side": "buy", "qty": Decimal("0.001"), "price": Decimal("97000"),
                     "cloid": cloid, "kind": "order", "tif": "Alo"})
    assert ans["status"] == "resting", ans
    body = posted[0]
    assert body["vaultAddress"] is None and set(body["signature"]) == {"r", "s", "v"}
    assert L.recover_hl_l1_signer(body["action"], body["nonce"], body["signature"]) == ADDR_A
    assert tr.lookup_order_by_cloid("hyperliquid", "BTC", cloid) is None
    assert len(net.conns) == 1 and pool.stats()["pool_hits"] == 1     # the info read reused the order's connection


def test_hl_transport_maps_pool_drop_to_unknown() -> None:
    from apex.live.hl_universal_transport import VenueUnknownError
    net = FakeNet(lambda conn, m, t, h, b: http.client.RemoteDisconnected("x"))
    tr = HLUniversalTransport([HLMarket("BTC", 0, 5)], user_address=ADDR_A, sign_action=L.HyperliquidL1Signer(KEY_A),
                              http_post=net.client().as_hl_post(), allow_network=True, armed=True)
    with pytest.raises(VenueUnknownError):
        tr.submit({"venue": "hyperliquid", "symbol": "BTC", "side": "buy", "qty": Decimal("0.001"), "price": Decimal("97000"),
                   "cloid": "0x" + "cd" * 16, "kind": "order"})
    assert len(net.wire) == 1                                          # written once, never resent


def test_polymarket_transport_with_real_signer_over_pool(tmp_path: Any) -> None:
    signer = L.PolymarketEip712Signer(KEY_A)
    state: Dict[str, Any] = {}

    def responder(conn: FakeConn, m: str, t: str, h: Dict[str, str], b: Any) -> Any:
        doc = json.loads(b)
        state["doc"], state["headers"] = doc, h
        order = dict(doc["order"])
        sig = order.pop("signature")
        state["recovered"] = L.recover_polymarket_signer(order, False, sig)
        return 200, json.dumps({"success": True, "orderID": L.polymarket_order_hash(order, False), "status": "live"}).encode(), False

    net = FakeNet(responder)
    tr = PolymarketClobTransport(address=ADDR_A, api_key="pk-1234", api_secret=base64.urlsafe_b64encode(b"s" * 32).decode(),
                                 api_passphrase="pp-1234", markets={"m1": PolymarketMarket("m1", "123", "456")},
                                 http=with_geoblock(net.client().as_deribit_request()), order_signer=signer,
                                 index_path=tmp_path / "poly.json", allow_network=True,
                                 env={"APEX_POLYMARKET_TRANSPORT_ARMED": "1", **counsel_env("polymarket")})
    out = tr.send({"venue": "polymarket", "cloid": "c-1", "market_id": "m1", "outcome": "YES", "side": "BUY", "reduce_only": False,
                   "price": "0.50", "size": "10"})
    assert out["accepted"] is True and not out["reasons"], out
    assert state["recovered"] == ADDR_A and net.conns[0].requests[0][1] == "/order"


def test_kalshi_transport_with_real_signer_over_pool(rsa_pem: bytes) -> None:
    signer = L.KalshiRsaPssSigner(rsa_pem)
    pub = signer.public_key()
    seen: List[Tuple[str, str, Dict[str, str]]] = []

    def responder(conn: FakeConn, m: str, t: str, h: Dict[str, str], b: Any) -> Any:
        seen.append((m, t, h))
        msg = f"{h['KALSHI-ACCESS-TIMESTAMP']}{m}{t.split('?')[0]}".encode()
        pub.verify(base64.b64decode(h["KALSHI-ACCESS-SIGNATURE"]), msg,
                   padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
        return 200, b'{"orders": [], "cursor": ""}', False

    net = FakeNet(responder)
    tr = KalshiRestTransport(key_id="kid-1", signer=signer, http=net.client().as_deribit_request(), allow_network=True, env={},
                             clock_ms=lambda: 1_733_000_000_000)
    assert tr.lookup("cloid-1") is None
    assert seen and seen[0][0] == "GET" and seen[0][1].startswith("/trade-api/v2/portfolio/orders?")
    assert net.conns[0].requests[0][3] is None                         # an empty GET body is sent as no body


def test_cex_and_deribit_adapter_shapes() -> None:
    net = FakeNet(ok(body=b'{"serverTime": 1}'))
    pool = net.client()
    status, text = pool.as_cex_request()("GET", "https://fapi.binance.com/fapi/v1/time", {}, None)
    assert status == 200 and isinstance(text, str) and json.loads(text) == {"serverTime": 1}
    req = HttpRequest("POST", "https://www.deribit.com/api/v2/private/buy", "/api/v2/private/buy", {"Authorization": "Bearer abc.def"},
                      b'{"jsonrpc":"2.0"}')
    status, raw = pool.as_deribit_request()(req)
    assert status == 200 and isinstance(raw, bytes)
    assert net.wire[-1][2] == "/api/v2/private/buy" and len(net.conns) == 2                 # different hosts, different pools


def test_relay_poster_maps_pre_and_post_wire() -> None:
    net = FakeNet(ok(body=b'{"jsonrpc":"2.0","id":1,"result":{}}'), addrs=("10.1.2.3",))
    post = net.client().as_relay_poster()
    with pytest.raises(RelayBlocked) as ei:
        post("https://relay.flashbots.net", b"{}", {"Content-Type": "application/json"})
    assert ei.value.code == "SSRF_DNS_PRIVATE_ADDRESS" and ei.value.code in _PRE_WIRE_CODES
    with pytest.raises(RelayBlocked) as ei2:
        post("https://relay.sepolia.flashbots.net", b"{}", {})
    assert ei2.value.code in _PRE_WIRE_CODES
    net_ok = FakeNet(ok(body=b'{"jsonrpc":"2.0","id":1,"result":{}}'))
    assert net_ok.client().as_relay_poster()("https://relay.flashbots.net", b"{}", {}) == (200, b'{"jsonrpc":"2.0","id":1,"result":{}}')
    net_drop = FakeNet(lambda conn, m, t, h, b: ConnectionResetError("x"))
    with pytest.raises(P.ConnectionDroppedUncertain):
        net_drop.client().as_relay_poster()("https://relay.flashbots.net", b"{}", {})
    big = FakeNet(ok(body=b"x" * 4096))
    with pytest.raises(RelayBlocked) as ei3:
        big.client(max_response_bytes=1024).as_relay_poster()("https://relay.flashbots.net", b"{}", {})
    assert ei3.value.code == "REPLY_TOO_LARGE"


def test_modules_are_not_live_order_capable() -> None:
    # W62 G-1: live_signers is wired (execution.batch_request signs mainnet HL batches with it); pooled_http is still not.
    assert L.LIVE_ORDER_CAPABLE is True and L.EXECUTION_MODE == "SIGNER_HL_L1_WIRED" and L.STRICT_MAINNET_ONLY is True
    assert P.LIVE_ORDER_CAPABLE is False and P.STRICT_MAINNET_ONLY is True

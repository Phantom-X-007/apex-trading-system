"""Wave 61 B6 (Lane B): precomputed signing in apex/live/live_signers.py (docs/pending/W61_HOTPATH_LATENCY_PROPOSALS.md P3, P4, P5, P12).

HyperliquidL1Signer.sign_l1_action, PolymarketEip712Signer.sign_order and EvmEip1559Signer.sign_transaction no longer go through
eth_account per call: the fixed EIP-712 parts are hashed once per signer and one secp256k1 key object is kept. canonical_msgpack
dispatches on the exact type first. This file proves the change is output-identical:

  1. a randomized differential test (fixed seeds, thousands of inputs) against a FROZEN copy of the pre-B6 implementation, kept here
     and never in apex/: same r / s / v, signature and order-hash bytes, raw tx and tx hash, and the same refusal code on bad input;
  2. the same under eth_keys' pure-Python backend (the non-coincurve branch);
  3. counting checks: the domain separator, type hash and key object are built once, at construction, and never per call; and
     eth_account's generic encoders are not called on the sign path;
  4. key hygiene for the new key holder (no key in repr or in a signing failure; no pickle or copy).
"""
from __future__ import annotations

import copy
import pickle
import random
import struct
from collections import OrderedDict
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional, Tuple

import pytest
from eth_account import Account
from eth_utils import keccak, to_checksum_address

from apex.live import live_signers as L

SECP256K1_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141


def _keys(rng: random.Random, n: int) -> List[str]:
    edge = ["0x" + "00" * 31 + "01", "0x" + (SECP256K1_N - 1).to_bytes(32, "big").hex(), "0x" + "11" * 32]
    return edge + ["0x" + rng.randrange(1, SECP256K1_N).to_bytes(32, "big").hex() for _ in range(n)]


def _addr(rng: random.Random) -> str:
    raw = "0x" + rng.getrandbits(160).to_bytes(20, "big").hex()
    return rng.choice([to_checksum_address(raw), raw.lower(), "0x" + raw[2:].upper()])


def _outcome(fn: Any, *a: Any) -> Tuple[str, Any]:
    try:
        return "ok", fn(*a)
    except L.SignerError as e:
        return type(e).__name__, e.code


# ================================================================================================ frozen pre-B6 implementation
def old_canonical_msgpack(obj: Any) -> bytes:
    out = bytearray()
    _old_pack(obj, out, 0)
    return bytes(out)


def _old_pack(o: Any, out: bytearray, depth: int) -> None:
    if depth > L.MSGPACK_MAX_DEPTH:
        raise L.SignerRefusal("MSGPACK_TOO_DEEP")
    if o is None:
        out.append(0xC0)
    elif o is True:
        out.append(0xC3)
    elif o is False:
        out.append(0xC2)
    elif isinstance(o, int):
        _old_pack_int(o, out)
    elif isinstance(o, str):
        b = o.encode("utf-8")
        n = len(b)
        if n < 32:
            out.append(0xA0 | n)
        elif n <= 0xFF:
            out += bytes((0xD9, n))
        elif n <= 0xFFFF:
            out.append(0xDA)
            out += struct.pack(">H", n)
        elif n <= 0xFFFFFFFF:
            out.append(0xDB)
            out += struct.pack(">I", n)
        else:
            raise L.SignerRefusal("MSGPACK_STR_TOO_LONG")
        out += b
    elif isinstance(o, (bytes, bytearray)):
        n = len(o)
        if n <= 0xFF:
            out += bytes((0xC4, n))
        elif n <= 0xFFFF:
            out.append(0xC5)
            out += struct.pack(">H", n)
        elif n <= 0xFFFFFFFF:
            out.append(0xC6)
            out += struct.pack(">I", n)
        else:
            raise L.SignerRefusal("MSGPACK_BIN_TOO_LONG")
        out += bytes(o)
    elif isinstance(o, (list, tuple)):
        n = len(o)
        if n < 16:
            out.append(0x90 | n)
        elif n <= 0xFFFF:
            out.append(0xDC)
            out += struct.pack(">H", n)
        elif n <= 0xFFFFFFFF:
            out.append(0xDD)
            out += struct.pack(">I", n)
        else:
            raise L.SignerRefusal("MSGPACK_ARRAY_TOO_LONG")
        for item in o:
            _old_pack(item, out, depth + 1)
    elif isinstance(o, Mapping):
        n = len(o)
        if n < 16:
            out.append(0x80 | n)
        elif n <= 0xFFFF:
            out.append(0xDE)
            out += struct.pack(">H", n)
        elif n <= 0xFFFFFFFF:
            out.append(0xDF)
            out += struct.pack(">I", n)
        else:
            raise L.SignerRefusal("MSGPACK_MAP_TOO_LONG")
        for k, v in o.items():
            if not isinstance(k, str):
                raise L.SignerRefusal("MSGPACK_KEY_NOT_STR", type(k).__name__)
            _old_pack(k, out, depth + 1)
            _old_pack(v, out, depth + 1)
    else:
        raise L.SignerRefusal("MSGPACK_TYPE_REFUSED", type(o).__name__)


def _old_pack_int(v: int, out: bytearray) -> None:
    if v >= 0:
        if v <= 0x7F:
            out.append(v)
        elif v <= 0xFF:
            out += bytes((0xCC, v))
        elif v <= 0xFFFF:
            out.append(0xCD)
            out += struct.pack(">H", v)
        elif v <= 0xFFFFFFFF:
            out.append(0xCE)
            out += struct.pack(">I", v)
        elif v <= 0xFFFFFFFFFFFFFFFF:
            out.append(0xCF)
            out += struct.pack(">Q", v)
        else:
            raise L.SignerRefusal("MSGPACK_INT_OUT_OF_RANGE")
    else:
        if v >= -32:
            out += struct.pack(">b", v)
        elif v >= -0x80:
            out.append(0xD0)
            out += struct.pack(">b", v)
        elif v >= -0x8000:
            out.append(0xD1)
            out += struct.pack(">h", v)
        elif v >= -0x80000000:
            out.append(0xD2)
            out += struct.pack(">i", v)
        elif v >= -0x8000000000000000:
            out.append(0xD3)
            out += struct.pack(">q", v)
        else:
            raise L.SignerRefusal("MSGPACK_INT_OUT_OF_RANGE")


def old_hl_action_hash(action: Mapping[str, Any], nonce: int, vault_address: Optional[str] = None,
                       expires_after: Optional[int] = None) -> bytes:
    if not isinstance(action, Mapping):
        raise L.SignerRefusal("HL_ACTION_NOT_A_MAPPING")
    n = L._int_strict(nonce, "nonce", 0, 2 ** 64 - 1)
    data = old_canonical_msgpack(action) + n.to_bytes(8, "big")
    if vault_address is None:
        data += b"\x00"
    else:
        data += b"\x01" + bytes.fromhex(L._address(vault_address, "vault_address", allow_zero=False)[2:])
    if expires_after is not None:
        data += b"\x00" + L._int_strict(expires_after, "expires_after", 1, 2 ** 64 - 1).to_bytes(8, "big")
    return keccak(data)


_EIP712_DOMAIN_FIELDS = [{"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                         {"name": "chainId", "type": "uint256"}, {"name": "verifyingContract", "type": "address"}]


def old_hl_l1_typed_data(action_hash: bytes) -> Dict[str, Any]:
    return {
        "types": {"EIP712Domain": _EIP712_DOMAIN_FIELDS,
                  "Agent": [{"name": "source", "type": "string"}, {"name": "connectionId", "type": "bytes32"}]},
        "primaryType": "Agent",
        "domain": {"name": "Exchange", "version": "1", "chainId": 1337, "verifyingContract": "0x" + "0" * 40},
        "message": {"source": "a", "connectionId": bytes(action_hash)},
    }


def old_hl_sign(signer: L.HyperliquidL1Signer, action: Mapping[str, Any], nonce: int, vault_address: Optional[str] = None,
                expires_after: Optional[int] = None) -> Dict[str, Any]:
    if not isinstance(action, Mapping):
        raise L.SignerRefusal("HL_ACTION_NOT_A_MAPPING")
    kind = action.get("type")
    if kind not in signer.allowed_action_types:
        raise L.SignerRefusal("HL_ACTION_TYPE_REFUSED", str(kind)[:32])
    if "builder" in action:
        raise L.SignerRefusal("HL_BUILDER_FIELD_REFUSED", "APEX never pays a builder fee")
    vault = vault_address if vault_address is not None else signer.vault_address
    h = old_hl_action_hash(action, nonce, vault, expires_after)
    signed = Account.sign_typed_data(signer._acct.key, full_message=old_hl_l1_typed_data(h))
    return {"r": hex(signed.r), "s": hex(signed.s), "v": int(signed.v)}


def old_poly_typed_data(order: Mapping[str, Any], neg_risk: bool) -> Dict[str, Any]:
    if not isinstance(neg_risk, bool):
        raise L.SignerRefusal("POLY_NEG_RISK_INVALID")
    domain = {"name": "Polymarket CTF Exchange", "version": "1", "chainId": 137,
              "verifyingContract": ("0xC5d563A36AE78145C45a50134d48A1215220f80a" if neg_risk
                                    else "0x4bFb41d5B3570DeFd03C39a9A4D8dE6Bd8B8982E")}
    return {"types": {"EIP712Domain": _EIP712_DOMAIN_FIELDS, "Order": [dict(f) for f in L.POLY_ORDER_TYPES["Order"]]},
            "primaryType": "Order", "domain": domain, "message": L.polymarket_order_message(order)}


def old_poly_sign(signer: L.PolymarketEip712Signer, order: Mapping[str, Any], neg_risk: bool) -> Dict[str, str]:
    typed = old_poly_typed_data(order, neg_risk)
    if typed["message"]["signer"] != signer.address:
        raise L.SignerRefusal("POLY_SIGNER_NOT_THIS_KEY", "")
    signed = Account.sign_typed_data(signer._acct.key, full_message=typed)
    return {"signature": "0x" + bytes(signed.signature).hex(), "order_hash": "0x" + bytes(signed.message_hash).hex()}


def old_evm_sign(signer: L.EvmEip1559Signer, tx: Mapping[str, Any]) -> L.SignedEvmTx:
    built = signer.build_transaction(tx)
    signed = Account.sign_transaction(built, signer._acct.key)
    raw = "0x" + bytes(signed.raw_transaction).hex()
    assert raw.startswith("0x02")
    return L.SignedEvmTx(raw, "0x" + bytes(signed.hash).hex(), signer.address, built["chainId"], built["nonce"])


# ================================================================================================ random inputs
class _Str(str):
    pass


class _Int(int):
    pass


def _rand_int(rng: random.Random) -> int:
    bits = rng.choice([3, 7, 8, 15, 16, 31, 32, 63, 64])
    v = rng.getrandbits(bits)
    return -v if rng.random() < 0.3 and v <= 2 ** 63 else v


def _rand_str(rng: random.Random) -> str:
    n = rng.choice([0, 1, 5, 31, 32, 33, 200, 255, 256, 300]) if rng.random() < 0.2 else rng.randrange(0, 40)
    alphabet = "abcXYZ0123456789.-_" if rng.random() < 0.8 else "abcé中\U0001f600"
    return "".join(rng.choices(alphabet, k=n))


def _rand_value(rng: random.Random, depth: int = 0) -> Any:
    roll = rng.random()
    if depth >= 4 or roll < 0.45:
        pick = rng.randrange(10)
        return [None, True, False, _rand_int(rng), _rand_str(rng), _rand_str(rng), _rand_int(rng),
                rng.randbytes(rng.choice([0, 3, 255, 256, 300])),
                _Str(_rand_str(rng)), _Int(_rand_int(rng))][pick]
    if roll < 0.72:
        n = rng.choice([0, 1, 3, 15, 16, 20]) if rng.random() < 0.3 else rng.randrange(0, 5)
        items = [_rand_value(rng, depth + 1) for _ in range(n)]
        return tuple(items) if rng.random() < 0.15 else items
    n = rng.choice([0, 1, 15, 16, 18]) if rng.random() < 0.3 else rng.randrange(0, 6)
    d = {f"k{i}_{_rand_str(rng)[:6]}": _rand_value(rng, depth + 1) for i in range(n)}
    return OrderedDict(d) if rng.random() < 0.1 else d


def _rand_order_wire(rng: random.Random) -> Dict[str, Any]:
    t = ({"limit": {"tif": rng.choice(["Gtc", "Ioc", "Alo"])}} if rng.random() < 0.7 else
         {"trigger": {"isMarket": rng.random() < 0.5, "triggerPx": str(rng.randrange(1, 10 ** 6)), "tpsl": rng.choice(["tp", "sl"])}})
    o = {"a": rng.randrange(0, 20000), "b": rng.random() < 0.5, "p": f"{rng.randrange(1, 10 ** 6)}.{rng.randrange(0, 10 ** 4)}",
         "s": f"{rng.randrange(0, 10 ** 5)}.{rng.randrange(0, 100)}", "r": rng.random() < 0.2, "t": t}
    if rng.random() < 0.7:
        o["c"] = "0x" + rng.getrandbits(128).to_bytes(16, "big").hex()
    return o


def _rand_hl_action(rng: random.Random) -> Any:
    roll = rng.random()
    if roll < 0.45:
        return {"type": "order", "orders": [_rand_order_wire(rng) for _ in range(rng.choice([1, 1, 2, 5, 16, 17]))],
                "grouping": rng.choice(["na", "normalTpsl", "positionTpsl"])}
    if roll < 0.65:
        return {"type": "cancelByCloid", "cancels": [{"asset": rng.randrange(0, 20000),
                                                      "cloid": "0x" + rng.getrandbits(128).to_bytes(16, "big").hex()}
                                                     for _ in range(rng.randrange(1, 4))]}
    if roll < 0.95:
        base = _rand_value(rng, 1)
        act = dict(base) if isinstance(base, dict) else {"x": base}
        act["type"] = rng.choice(sorted(L.HL_L1_ACTION_TYPES))
        return act
    return rng.choice([{"type": "order", "builder": {"b": "0x" + "00" * 20, "f": 1}}, {"type": "usdSend"}, {"type": "order", "x": 1.5},
                       {"type": "order", "x": Decimal("1")}, {"type": "order", 1: 2}, ["type", "order"],
                       {"type": "order", "x": 2 ** 64}])


# ================================================================================================ 1. differential: frozen old vs new
def test_canonical_msgpack_matches_frozen_copy_and_msgpack_python() -> None:
    msgpack = pytest.importorskip("msgpack")
    rng = random.Random(610601)
    for _ in range(4000):
        obj = _rand_value(rng)
        new, old = _outcome(L.canonical_msgpack, obj), _outcome(old_canonical_msgpack, obj)
        assert new == old
        if new[0] == "ok":
            assert new[1] == msgpack.packb(obj, use_bin_type=True)
    deep: Any = "x"
    for _ in range(L.MSGPACK_MAX_DEPTH + 1):
        deep = [deep]
    assert _outcome(L.canonical_msgpack, deep) == _outcome(old_canonical_msgpack, deep) == ("SignerRefusal", "MSGPACK_TOO_DEEP")
    deep_map: Any = {"k": 1}
    for _ in range(L.MSGPACK_MAX_DEPTH):
        deep_map = {"k": deep_map}
    assert _outcome(L.canonical_msgpack, deep_map) == _outcome(old_canonical_msgpack, deep_map)
    for big in ("x" * 65535, "x" * 65536, "中" * 30000, b"y" * 65535, b"y" * 65536, list(range(65536)),
                {f"k{i}": i for i in range(70000)}):
        assert L.canonical_msgpack({"a": big}) == old_canonical_msgpack({"a": big}) == msgpack.packb({"a": big}, use_bin_type=True)
    for bad in (1.5, Decimal("1"), {1: 2}, 2 ** 64, -(2 ** 63) - 1, object()):
        assert _outcome(L.canonical_msgpack, {"a": bad}) == _outcome(old_canonical_msgpack, {"a": bad})
        assert _outcome(L.canonical_msgpack, {"a": bad})[0] == "SignerRefusal"


def test_hl_sign_l1_action_differential_against_frozen_eth_account_path() -> None:
    rng = random.Random(610602)
    signers = [L.HyperliquidL1Signer(k, allowed_action_types=L.HL_L1_ACTION_TYPES) for k in _keys(rng, 3)]
    signers.append(L.HyperliquidL1Signer(_keys(rng, 0)[2], vault_address=to_checksum_address("0x" + "ab" * 20),
                                         vault_wired=True))
    ok = refused = 0
    for i in range(5000):
        s = signers[i % len(signers)]
        action = _rand_hl_action(rng)
        nonce = rng.choice([0, 1, 2 ** 64 - 1, rng.getrandbits(64), 1_733_300_000_000 + i, "17"])
        if rng.random() < 0.04:
            nonce = rng.choice([-1, 2 ** 64, 1.0, True, Decimal("1.5"), None])
        vault = None if rng.random() < 0.7 else _addr(rng)
        if s.vault_address is not None and rng.random() < 0.6:
            vault = rng.choice([s.vault_address, s.vault_address.lower()])
        expires = None if rng.random() < 0.7 else rng.choice([1, 2 ** 64 - 1, rng.getrandbits(63) + 1, 0])
        new = _outcome(s.sign_l1_action, action, nonce, vault, expires)
        old = _outcome(old_hl_sign, s, action, nonce, vault, expires)
        if s.vault_address is not None and (vault is None or vault.lower() != s.vault_address.lower()):
            # W62 B6 review: a vault-bound signer refuses any explicit vault but its own, None included (after the action checks)
            early = old[0] == "SignerRefusal" and old[1] in ("HL_ACTION_NOT_A_MAPPING", "HL_ACTION_TYPE_REFUSED",
                                                             "HL_BUILDER_FIELD_REFUSED")
            assert new == (old if early else ("SignerRefusal", "HL_VAULT_MISMATCH")), (i, action, nonce, vault, expires)
            refused += 1
            continue
        assert new == old, (i, action, nonce, vault, expires)
        if new[0] == "ok":
            ok += 1
            assert set(new[1]) == {"r", "s", "v"} and new[1]["v"] in (27, 28)
            assert int(new[1]["s"], 16) <= SECP256K1_N // 2                       # low-S, as eth_keys / libsecp256k1 emit
            if i % 97 == 0:
                eff_vault = vault if vault is not None else s.vault_address
                assert L.recover_hl_l1_signer(action, nonce, new[1], eff_vault, expires) == s.address
        else:
            refused += 1
    assert ok > 3500 and refused > 200
    for s in signers[:2]:                                     # the transport call shape (vault from the signer, no expiry)
        for n in range(50):
            a = {"type": "order", "orders": [_rand_order_wire(rng)], "grouping": "na"}
            if s.allowed_action_types >= {"order"}:
                assert s(a, 1_733_300_000_000 + n) == old_hl_sign(s, a, 1_733_300_000_000 + n)


def _rand_poly_order(rng: random.Random, signer_addr: str) -> Dict[str, Any]:
    def amount(lo: int = 0) -> Any:
        v = rng.choice([lo, lo + 1, rng.getrandbits(rng.choice([8, 40, 64, 128, 255, 256]))])
        v = max(v, lo)
        return rng.choice([v, str(v), hex(v) if v < 2 ** 256 and len(hex(v)) <= 66 else v])
    sig_type = rng.choice([0, 0, 1, 2])
    maker = signer_addr if sig_type == 0 else _addr(rng)
    order = {"salt": amount(), "maker": maker, "signer": rng.choice([signer_addr, signer_addr.lower()]),
             "taker": "0x" + "0" * 40 if rng.random() < 0.6 else _addr(rng), "tokenId": amount(1), "makerAmount": amount(1),
             "takerAmount": amount(1), "expiration": rng.choice([0, rng.getrandbits(40)]), "nonce": amount(),
             "feeRateBps": rng.choice([0, 1, 100, 10_000]), "side": rng.choice(["BUY", "SELL", 0, 1]), "signatureType": sig_type}
    roll = rng.random()
    if roll < 0.03:
        order["signer"] = _addr(rng)
    elif roll < 0.05:
        order["side"] = rng.choice(["buy", 2, True, 0.0])
    elif roll < 0.07:
        order["makerAmount"] = rng.choice([0, 1.5, Decimal("2.5"), "-1", 2 ** 256])
    elif roll < 0.08:
        order.pop("nonce")
    elif roll < 0.09:
        order["feeRateBps"] = 10_001
    return order


def test_polymarket_sign_order_differential_against_frozen_eth_account_path() -> None:
    rng = random.Random(610603)
    signers = [L.PolymarketEip712Signer(k) for k in _keys(rng, 3)]
    ok = refused = 0
    for i in range(4000):
        s = signers[i % len(signers)]
        order = _rand_poly_order(rng, s.address)
        neg = rng.choice([True, False]) if rng.random() < 0.97 else rng.choice([1, 0, None, "true"])
        new, old = _outcome(s.sign_order, order, neg), _outcome(old_poly_sign, s, order, neg)
        assert new == old, (i, order, neg)
        if new[0] == "ok":
            ok += 1
            sig = bytes.fromhex(new[1]["signature"][2:])
            assert len(sig) == 65 and sig[64] in (27, 28) and int.from_bytes(sig[32:64], "big") <= SECP256K1_N // 2
            if isinstance(neg, bool) and i % 53 == 0:
                assert new[1]["order_hash"] == L.polymarket_order_hash(order, neg)
                assert L.recover_polymarket_signer(order, neg, new[1]["signature"]) == s.address
        else:
            refused += 1
    assert ok > 3300 and refused > 100
    # a non-bool neg_risk is refused before the order is looked at, as before (domain built before message)
    assert _outcome(signers[0].sign_order, {"bad": 1}, 1) == ("SignerRefusal", "POLY_NEG_RISK_INVALID")


def _rand_evm_tx(rng: random.Random, chain_id: int, sender: str) -> Dict[str, Any]:
    prio = rng.choice([1, rng.getrandbits(32) + 1, rng.getrandbits(200) + 1])
    tx: Dict[str, Any] = {
        "to": _addr(rng), "nonce": rng.choice([0, 1, 127, 128, 255, 256, rng.getrandbits(40), 2 ** 64 - 2]),
        "gas": rng.choice([21_000, 30_000_000, rng.randrange(21_000, 30_000_001)]),
        "maxPriorityFeePerGas": prio, "maxFeePerGas": prio + rng.choice([0, 1, rng.getrandbits(64)]),
        "value": rng.choice([0, 1, 127, 128, rng.getrandbits(64), 2 ** 256 - 1]),
        "data": "0x" + rng.randbytes(rng.choice([0, 1, 4, 54, 55, 56, 68, 300, 70000 if rng.random() < 0.05 else 0])).hex(),
    }
    if rng.random() < 0.3:
        tx["accessList"] = [{"address": _addr(rng),
                             "storageKeys": ["0x" + rng.getrandbits(256).to_bytes(32, "big").hex() for _ in range(rng.randrange(0, 4))]}
                            for _ in range(rng.randrange(0, 4))]
    if rng.random() < 0.2:
        tx["chainId"] = chain_id
    if rng.random() < 0.2:
        tx["type"] = rng.choice([2, "0x2", "0x02"])
    if rng.random() < 0.1:
        tx["from"] = sender
    if rng.random() < 0.15:
        tx["data"] = "0x" + rng.choice([L.SEL_APPROVE, L.SEL_SET_APPROVAL_FOR_ALL]) + "00" * 12 + "ab" * 20 + \
            rng.choice([0, 1, 2 ** 128, 2 ** 256 - 1]).to_bytes(32, "big").hex()
    roll = rng.random()
    if roll < 0.02:
        tx["gas"] = 20_999
    elif roll < 0.04:
        tx["maxFeePerGas"] = 1.0
    elif roll < 0.05:
        tx["to"] = None
    elif roll < 0.06:
        tx["chainId"] = 11155111
    elif roll < 0.07:
        tx["maxFeePerGas"], tx["maxPriorityFeePerGas"] = 1, 2
    elif roll < 0.08:
        tx["value"] = -1
    return tx


def test_evm_sign_transaction_differential_against_frozen_eth_account_path() -> None:
    rng = random.Random(610604)
    keys = _keys(rng, 2)
    signers = [L.EvmEip1559Signer(k, c, allow_any_call=True) for k in keys for c in (1, 137, 8453, 42161, 999)]   # W62 B3 opt-out
    signers.append(L.EvmEip1559Signer(keys[0], 1, max_fee_cap_wei=10 ** 12, allow_any_call=True))
    ok = refused = 0
    for i in range(3000):
        s = signers[i % len(signers)]
        tx = _rand_evm_tx(rng, s.chain_id, s.address)
        new, old = _outcome(s.sign_transaction, tx), _outcome(old_evm_sign, s, tx)
        assert new == old, (i, tx)
        if new[0] == "ok":
            ok += 1
            raw = bytes.fromhex(new[1].raw_tx[2:])
            assert raw[0] == 2 and "0x" + keccak(raw).hex() == new[1].tx_hash
            if i % 61 == 0:
                assert Account.recover_transaction(new[1].raw_tx) == s.address
        else:
            refused += 1
    assert ok > 1500 and refused > 300        # W62 B3 review: value sent to a random non-beneficiary with < 4 bytes of data is refused


def test_differential_under_eth_keys_native_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """The non-coincurve branch of _Secp256k1Key (eth_keys' own sign_msg_hash), against the old path under the same backend."""
    monkeypatch.setenv("ECC_BACKEND_CLASS", "eth_keys.backends.NativeECCBackend")
    rng = random.Random(610605)
    key = _keys(rng, 1)[3]
    hl = L.HyperliquidL1Signer(key, allowed_action_types=L.HL_L1_ACTION_TYPES)
    poly = L.PolymarketEip712Signer(key)
    evm = L.EvmEip1559Signer(key, 1, allow_any_call=True)
    for s in (hl, poly, evm):
        assert s._sk._cc is None and s._sk._ek is not None
    for i in range(12):
        a = {"type": "order", "orders": [_rand_order_wire(rng)], "grouping": "na"}
        assert hl.sign_l1_action(a, 1_733_300_000_000 + i) == old_hl_sign(hl, a, 1_733_300_000_000 + i)
        o = _rand_poly_order(rng, poly.address)
        neg = bool(i % 2)
        assert _outcome(poly.sign_order, o, neg) == _outcome(old_poly_sign, poly, o, neg)
        tx = _rand_evm_tx(rng, 1, evm.address)
        assert _outcome(evm.sign_transaction, tx) == _outcome(old_evm_sign, evm, tx)
    monkeypatch.delenv("ECC_BACKEND_CLASS")
    fast = L.HyperliquidL1Signer(key)                 # coincurve backend: the same signature as the native one
    a = {"type": "order", "orders": [_rand_order_wire(rng)], "grouping": "na"}
    assert fast._sk._cc is not None and fast.sign_l1_action(a, 7) == hl.sign_l1_action(a, 7)


def test_precomputed_constants_equal_eth_account_encoders() -> None:
    from eth_account._utils.encode_typed_data.encoding_and_hashing import hash_domain, hash_type
    d = L.HL_EIP712_DOMAIN
    assert L._eip712_domain_separator(d["name"], d["version"], d["chainId"], d["verifyingContract"]) == hash_domain(dict(d))
    for nr in (False, True):
        dom = L.polymarket_domain(nr)
        assert L._eip712_domain_separator(dom["name"], dom["version"], dom["chainId"], dom["verifyingContract"]) == hash_domain(dom)
    assert L._eip712_type_hash("Agent", L.HL_AGENT_TYPES["Agent"]) == hash_type("Agent", L.HL_AGENT_TYPES)
    assert L._eip712_type_hash("Order", L.POLY_ORDER_TYPES["Order"]) == hash_type("Order", L.POLY_ORDER_TYPES)
    assert L._rlp(b"") == b"\x80" and L._rlp(b"\x7f") == b"\x7f" and L._rlp(b"\x80") == b"\x81\x80"
    assert L._rlp(b"a" * 56)[:2] == b"\xb8\x38" and L._rlp([]) == b"\xc0" and L._rlp_uint(0) == b"" and L._rlp_uint(256) == b"\x01\x00"


# ================================================================================================ 3. once-per-signer setup
class _Counter:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, owner: Any, name: str) -> None:
        self.n = 0
        real = getattr(owner, name)

        def wrapped(*a: Any, **kw: Any) -> Any:
            self.n += 1
            return real(*a, **kw)
        monkeypatch.setattr(owner, name, wrapped)


def _forbid(monkeypatch: pytest.MonkeyPatch, owner: Any, name: str) -> None:
    def boom(*a: Any, **kw: Any) -> Any:
        raise AssertionError(f"{name} called on the sign path")
    monkeypatch.setattr(owner, name, boom)


def test_setup_runs_once_per_signer_never_per_call(monkeypatch: pytest.MonkeyPatch) -> None:
    import coincurve
    from eth_keys import datatypes
    dom = _Counter(monkeypatch, L, "_eip712_domain_separator")
    typ = _Counter(monkeypatch, L, "_eip712_type_hash")
    key = _Counter(monkeypatch, L, "_Secp256k1Key")
    cc = _Counter(monkeypatch, coincurve, "PrivateKey")
    ek = _Counter(monkeypatch, datatypes.PrivateKey, "__init__")
    rng = random.Random(610606)
    k = _keys(rng, 1)[3]
    hl = L.HyperliquidL1Signer(k)
    assert (dom.n, typ.n, key.n, cc.n) == (1, 1, 1, 1)
    poly = L.PolymarketEip712Signer(k)
    assert (dom.n, typ.n, key.n, cc.n) == (3, 2, 2, 2)
    evm = L.EvmEip1559Signer(k, 1, allow_any_call=True)
    assert (dom.n, typ.n, key.n, cc.n) == (3, 2, 3, 3)
    before = (dom.n, typ.n, key.n, cc.n, ek.n)
    _forbid(monkeypatch, Account, "sign_typed_data")
    _forbid(monkeypatch, Account, "sign_transaction")
    _forbid(monkeypatch, Account, "sign_message")
    for i in range(200):
        hl({"type": "order", "orders": [_rand_order_wire(rng)], "grouping": "na"}, 1_733_300_000_000 + i)
        _outcome(poly.sign_order, _rand_poly_order(rng, poly.address), bool(i % 2))
        _outcome(evm.sign_transaction, _rand_evm_tx(rng, 1, evm.address))
    assert (dom.n, typ.n, key.n, cc.n, ek.n) == before


# ================================================================================================ 4. hygiene
@pytest.mark.parametrize("make", [lambda k: L.HyperliquidL1Signer(k), lambda k: L.PolymarketEip712Signer(k),
                                  lambda k: L.EvmEip1559Signer(k, 1, allow_any_call=True)])
def test_key_holder_hygiene_and_sign_failure_never_echoes_key(make: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    key = "0x" + "5a" * 32
    s = make(key)
    text = repr(s) + str(s) + repr(s._sk) + str(s._sk)
    assert key[2:] not in text.lower() and "5a5a5a5a" not in text.lower()
    for fn in (pickle.dumps, copy.copy, copy.deepcopy):
        with pytest.raises(TypeError):
            fn(s._sk)
        with pytest.raises(TypeError):
            fn(s)

    def leaky(digest: bytes) -> Any:
        raise ValueError(key)
    monkeypatch.setattr(s._sk, "sign", leaky)
    with pytest.raises(L.SignerError) as ei:
        if isinstance(s, L.HyperliquidL1Signer):
            s({"type": "order", "orders": [], "grouping": "na"}, 1)
        elif isinstance(s, L.PolymarketEip712Signer):
            s.sign_order({"salt": 1, "maker": s.address, "signer": s.address, "taker": "0x" + "0" * 40, "tokenId": 1, "makerAmount": 1,
                          "takerAmount": 1, "expiration": 0, "nonce": 0, "feeRateBps": 0, "side": "BUY", "signatureType": 0}, False)
        else:
            s.sign_transaction({"to": "0x" + "ab" * 20, "nonce": 0, "gas": 21_000, "maxFeePerGas": 2, "maxPriorityFeePerGas": 1})
    e = ei.value
    assert e.code.endswith("_SIGN_FAILED") and e.detail == "ValueError"
    blob = " ".join([repr(e), repr(e.args), repr(e.__context__), repr(e.__cause__)])
    assert "5a5a5a5a" not in blob.lower()
    assert e.__cause__ is None and e.__context__ is None          # raised outside the except block: the inner exception is not kept

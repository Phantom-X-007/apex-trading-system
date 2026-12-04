"""Production cryptographic signers for the Stage 2/3/5/6/7 mainnet transports (Wave 60 PR-B1, Lane B).

What it is. Five signers whose call shapes are exactly what the existing transports take, so the owner can inject them without glue:
  HyperliquidL1Signer       sign_action(action, nonce, vault) -> {"r", "s", "v"} hl_universal_transport.HLUniversalTransport(sign_action=)
  PolymarketEip712Signer    order_signer(order, neg_risk) -> {"signature", "order_hash"}
                                                                                deribit_mt5_pred_transports.PolymarketClobTransport(order_signer=)
  KalshiRsaPssSigner        signer(message: bytes) -> base64 str                deribit_mt5_pred_transports.KalshiRestTransport(signer=)
  EvmEip1559Signer          sign_transaction(tx) -> {"raw_tx", "tx_hash", ...}  signed bytes for onchain_relay_transports bundles
  CoinbaseCdpJwtSigner      rest_jwt(method, path) / ws_jwt() -> compact JWS    Coinbase Advanced Trade REST and WebSocket auth
plus canonical_msgpack (Hyperliquid's action wire subset, no third-party msgpack) and encode_defi_calldata (Stage 7 DeFi calls).

Wired (W62 G-1): apex.desk.execution.batch_request signs Hyperliquid MAINNET order batches with HyperliquidL1Signer (after a
per-exchange self-check against ccxt), so this module is live-reachable (tests/test_live_reachability.py) and LIVE_ORDER_CAPABLE is
True. The other four signers stay unwired: nothing live constructs them.
A signer only produces bytes; it sends nothing, opens no socket and reads no file or environment variable until its from_env() /
from_pem_file() is called by the owner's wiring code.

Mainnet only (owner directive 2026-12-02: nothing is testnet apart from PAPER), STRICT_MAINNET_ONLY is True and cannot be turned off:
  Hyperliquid   the phantom agent's source is always "a" (mainnet); "b" (testnet) is refused wherever it could be asked for.
  Polymarket    chainId 137 (Polygon PoS) and the two production exchange contracts only.
  EVM           chain ids on MAINNET_EVM_CHAIN_IDS only (an allowlist, never a testnet denylist).
  Coinbase      api.coinbase.com / advanced-trade-ws.coinbase.com only; sandbox hosts are refused.

Invariants
  S1 Key material never appears in a repr, str, log line or exception message; signers refuse pickling and copying; addresses are
     masked (0x1234...abcd) in every repr.
  S2 Every signature is made over exactly the bytes / typed data the transport posts; nothing is re-encoded after signing.
  S3 A refused input raises SignerRefusal BEFORE any signing operation: the transports read any signer exception as "nothing sent".
  S4 Integers only for EVM wei / gas / nonce; float, bool, Decimal-with-fraction and NaN are refused at the door.
  S5 EVM call policy, two layers (see check_calldata_not_forbidden):
     1. The guarantee is the per-signer (to, selector) allowlist, allowed_calls. It defaults to EMPTY: a signer built without it
        signs no transaction at all. Only allow_any_call=True (benches and tests, never live wiring) skips this layer. The
        allowlist applies to every call the signer can see, so calls inside a DECODED wrapper (CALL_WRAPPERS) must be listed too.
        An OPAQUE wrapper (OPAQUE_WRAPPER_SELECTORS: Safe multiSend, Universal Router execute, 4337 execute / parallel-array
        executeBatch, Morpho Bundler3 multicall) is never signed under allow_any_call. Listing one exactly allows it, and then
        whatever its payload encodes is signed UNCHECKED: an allowlisted opaque wrapper signs anything inside it.
     2. A block-list applied in both modes, to the top-level call and every decoded inner call: approve / increaseAllowance /
        increaseApproval / Permit2 approve at or above 2**128, above the signer's cap or to a spender outside approval_spenders;
        (operator, true) grants (setApprovalForAll, Compound III allow, Morpho setAuthorization, ERC-6909 setOperator, Balancer
        setRelayerApproval); ERC-777 authorizeOperator, Maker hope and Aave approveDelegation; and payments to anyone but the
        signer or an allowlisted beneficiary (the Stage 7 DeFi calls, ERC-4626 withdraw / mint receivers, ERC-20 transfer, plain
        value transfers). Revocations (0 / false) are signed. The block-list names known shapes only: a grant or payment through a
        selector it does not know is stopped by layer 1 alone, which is why layer 1 is required.

Failure modes
  Key files (from_pem_file): the owner / mode / no-symlink rule protects POSIX hosts only; Windows has no O_NOFOLLOW and no ACL
  check here (check_key_file_stat).
  Wrong key for the account: expected_address (all EVM-key signers) refuses to build. Clock: the HL nonce and Kalshi timestamp come
  from the transport, never from here; the Coinbase JWT uses an injectable clock and a <= 120 s lifetime. A signer exception is a
  pre-send refusal in every transport (nothing reaches the venue).

Venue facts (GROUND_TRUTH section 1; venue SDK sources read 2026-12-04, CONFIRM each on a funded account before arming):
  Hyperliquid  action_hash = keccak256(msgpack(action) || nonce u64 BE || 0x00 | 0x01 || vault 20 bytes [|| 0x00 || expiresAfter u64
               BE]); EIP-712 domain Exchange / 1 / chainId 1337 / zero verifyingContract; primary type Agent(string source, bytes32
               connectionId). Signature r and s are hex of the integers (hyperliquid-python-sdk signing.sign_inner).
  Polymarket   EIP-712 "Polymarket CTF Exchange" / 1 / chainId 137, Order(salt, maker, signer, taker, tokenId, makerAmount, takerAmount,
               expiration, nonce, feeRateBps, uint8 side BUY=0 SELL=1, uint8 signatureType); the CLOB's order id is the typed-data hash.
  Kalshi       RSA-PSS SHA-256, MGF1 SHA-256, salt length = digest length, base64 standard alphabet, over timestamp_ms + METHOD + path.
  Coinbase     CDP keys: ES256 (EC P-256 PEM) or EdDSA (Ed25519); header {alg, kid, nonce, typ}; claims {sub, iss "cdp", nbf, exp,
               uri "METHOD host/path"} (uri omitted for the WebSocket JWT); lifetime at most 120 s.
"""
from __future__ import annotations

import base64
import binascii
import json
import os
import re
import secrets as _secrets
import stat
import struct
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

LIVE_ORDER_CAPABLE = True             # W62 G-1: execution.batch_request signs mainnet HL batches with HyperliquidL1Signer
STRICT_MAINNET_ONLY = True            # owner directive 2026-12-02; nothing in this module can turn it off
EXECUTION_MODE = "SIGNER_HL_L1_WIRED"
MODULE_ID = "apex.live.live_signers"

# ------------------------------------------------------------------------------------------------ constants
ZERO_ADDRESS = "0x" + "0" * 40
MAX_UINT256 = 2 ** 256 - 1
MAX_UINT128 = 2 ** 128 - 1
UNLIMITED_APPROVAL_THRESHOLD = 2 ** 128   # no real allowance is this large; MAX_UINT256 / uint160 max / 2**255 all land above it

HL_SOURCE_MAINNET = "a"               # phantom-agent source: "a" mainnet, "b" testnet (refused)
HL_SOURCE_TESTNET = "b"
HL_EIP712_DOMAIN: Dict[str, Any] = {"name": "Exchange", "version": "1", "chainId": 1337, "verifyingContract": ZERO_ADDRESS}
HL_AGENT_TYPES: Dict[str, List[Dict[str, str]]] = {
    "Agent": [{"name": "source", "type": "string"}, {"name": "connectionId", "type": "bytes32"}],
}
# Actions signed as L1 (phantom agent). User-signed actions (usdSend, withdraw3, spotSend, approveAgent, approveBuilderFee, ...) use a
# different typed-data scheme and are never signed here.
HL_L1_ACTION_TYPES: FrozenSet[str] = frozenset({
    "order", "cancel", "cancelByCloid", "modify", "batchModify", "scheduleCancel", "updateLeverage", "updateIsolatedMargin",
    "twapOrder", "twapCancel", "noop",
})
HL_DEFAULT_ACTIONS: FrozenSet[str] = frozenset({"order", "cancelByCloid"})     # mainnet.ALLOWED_ACTIONS
HL_PRIVATE_KEY_ENV = "APEX_HL_PRIVATE_KEY"

POLYGON_CHAIN_ID = 137
POLY_EXCHANGE_NAME = "Polymarket CTF Exchange"
POLY_CTF_EXCHANGE = "0x4bFb41d5B3570DeFd03C39a9A4D8dE6Bd8B8982E"
POLY_NEG_RISK_CTF_EXCHANGE = "0xC5d563A36AE78145C45a50134d48A1215220f80a"
POLY_ORDER_TYPES: Dict[str, List[Dict[str, str]]] = {
    "Order": [
        {"name": "salt", "type": "uint256"}, {"name": "maker", "type": "address"}, {"name": "signer", "type": "address"},
        {"name": "taker", "type": "address"}, {"name": "tokenId", "type": "uint256"}, {"name": "makerAmount", "type": "uint256"},
        {"name": "takerAmount", "type": "uint256"}, {"name": "expiration", "type": "uint256"}, {"name": "nonce", "type": "uint256"},
        {"name": "feeRateBps", "type": "uint256"}, {"name": "side", "type": "uint8"}, {"name": "signatureType", "type": "uint8"},
    ],
}
POLY_SIDES: Dict[str, int] = {"BUY": 0, "SELL": 1}
POLY_SIGNATURE_TYPES = (0, 1, 2)      # EOA, POLY_PROXY, POLY_GNOSIS_SAFE
POLY_PRIVATE_KEY_ENV = "APEX_POLYMARKET_PRIVATE_KEY"

KALSHI_PEM_ENV = "APEX_KALSHI_PRIVATE_KEY_PEM"
KALSHI_PEM_PATH_ENV = "APEX_KALSHI_PRIVATE_KEY_PATH"
KALSHI_MIN_RSA_BITS = 2048

# Ethereum, Optimism, BNB Chain, Polygon PoS, Base, Arbitrum One, Avalanche C-Chain, HyperEVM, Unichain, Sonic.
MAINNET_EVM_CHAIN_IDS: FrozenSet[int] = frozenset({1, 10, 56, 137, 8453, 42161, 43114, 999, 130, 146})
EVM_PRIVATE_KEY_ENV = "APEX_EVM_PRIVATE_KEY"
EVM_MAX_GAS = 30_000_000
EVM_MIN_GAS = 21_000
EVM_MAX_CALLDATA_BYTES = 128 * 1024
SEL_APPROVE = "095ea7b3"              # approve(address,uint256)
SEL_SET_APPROVAL_FOR_ALL = "a22cb465"  # setApprovalForAll(address,bool)
SEL_INCREASE_ALLOWANCE = "39509351"   # increaseAllowance(address,uint256)
SEL_INCREASE_APPROVAL = "d73dd623"    # increaseApproval(address,uint256) (LINK, older OpenZeppelin): the approve layout
SEL_PERMIT2_APPROVE = "87517c45"      # Permit2 approve(address,address,uint160,uint48)
SEL_APPROVE_DELEGATION = "c04a8a10"   # Aave debt token approveDelegation(address,uint256): credit delegation, never signed (W62 B3)
SEL_AUTHORIZE_OPERATOR = "959b8c3f"   # ERC-777 authorizeOperator(address): an unlimited operator, never signed
SEL_COMET_ALLOW = "110496e5"          # Compound III allow(address,bool)
SEL_MORPHO_SET_AUTHORIZATION = "eecea000"  # Morpho Blue setAuthorization(address,bool)
SEL_ERC6909_SET_OPERATOR = "558a7297"  # ERC-6909 setOperator(address,bool)
SEL_BALANCER_SET_RELAYER_APPROVAL = "fa6e671d"  # Balancer V2 Vault setRelayerApproval(address,address,bool)
SEL_MAKER_HOPE = "a3b22fc4"           # Maker Vat / Pot hope(address): an unlimited operator with no revocable amount, never signed
SEL_ERC20_TRANSFER = "a9059cbb"       # transfer(address,uint256)
SEL_ERC4626_WITHDRAW = "b460af94"     # ERC-4626 withdraw(uint256,address,address)
SEL_ERC4626_MINT = "94bf804d"         # ERC-4626 mint(uint256,address)
# (operator, bool) grants: one word address + one word bool; any non-zero bool word is a grant and is refused (a revoke is signed).
OPERATOR_BOOL_SELECTORS: FrozenSet[str] = frozenset({SEL_SET_APPROVAL_FOR_ALL, SEL_COMET_ALLOW, SEL_MORPHO_SET_AUTHORIZATION,
                                                     SEL_ERC6909_SET_OPERATOR})
APPROVE_SELECTORS: FrozenSet[str] = frozenset({SEL_APPROVE, SEL_INCREASE_ALLOWANCE, SEL_INCREASE_APPROVAL, SEL_PERMIT2_APPROVE})
DEFAULT_MAX_APPROVAL_AMOUNT = 10 ** 24  # absolute approve cap in token base units (1e6 of an 18-dec token); per signer, int or Decimal
CALL_WRAPPER_MAX_DEPTH = 3
# Stage 7 wiring (W62 B3 review): a live EVM signer signs nothing until its wiring lists the calls. The deleverage path approves
# before it repays, so the Stage 7 signer must be built with allowed_calls covering (token, approve) and the pool / NPM calls,
# approval_spenders=[pool, NPM] and max_approval_amount sized to the book (an 18-decimal debt above 1e6 units is > 1e24 base units
# and is refused at the default cap). Without them every deleverage bundle is refused before signing.
STAGE7_SIGNER_REQUIRED_KWARGS: Tuple[str, ...] = ("allowed_calls", "approval_spenders", "max_approval_amount")

COINBASE_REST_HOST = "api.coinbase.com"
COINBASE_WS_HOSTS: FrozenSet[str] = frozenset({"advanced-trade-ws.coinbase.com", "advanced-trade-ws-user.coinbase.com"})
COINBASE_REST_HOSTS: FrozenSet[str] = frozenset({COINBASE_REST_HOST})
COINBASE_MAX_LIFETIME_S = 120
COINBASE_KEY_NAME_ENV = "APEX_COINBASE_CDP_KEY_NAME"
COINBASE_SECRET_ENV = "APEX_COINBASE_CDP_PRIVATE_KEY"
_TESTNET_MARKERS = ("testnet", "sandbox", "staging", "demo", "sepolia", "goerli", "holesky", "devnet", "amoy", "mumbai", "fuji")

_ADDR_RE = re.compile(r"0x[0-9a-fA-F]{40}")
_HEX_RE = re.compile(r"(?:0x)?[0-9a-fA-F]*")
_PATH_RE = re.compile(r"/[A-Za-z0-9/_.~%:@!$&'()*+,;=-]*")
_HTTP_METHODS = frozenset({"GET", "POST", "PUT", "DELETE", "PATCH"})
MSGPACK_MAX_DEPTH = 32


# ------------------------------------------------------------------------------------------------ errors and hygiene
class SignerError(RuntimeError):
    """A signer failure. The message is a reason code (and at most a short scrubbed detail): never key material."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = _clip(detail)
        super().__init__(f"{code}: {self.detail}" if self.detail else code)


class SignerRefusal(SignerError, ValueError):
    """The input was refused before any signing operation (S3)."""


class SignerConfigError(SignerError):
    """A key is missing, malformed, the wrong type or for the wrong account."""


_SECRETISH = re.compile(r"(?i)\b0x[0-9a-f]{64}\b|-----BEGIN[^-]*-----[\s\S]*?(?:-----END[^-]*-----|$)|\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_.-]+")


def _clip(text: Any) -> str:
    s = _SECRETISH.sub("***", str(text))
    s = "".join(ch if 32 <= ord(ch) < 127 else "?" for ch in s)
    return s[:120]


def mask_address(addr: Any) -> str:
    return f"{addr[:6]}...{addr[-4:]}" if isinstance(addr, str) and len(addr) >= 12 else "0x?"


class _NoCopy:
    """Signers hold key material: they refuse pickling, copying and deep-copying (S1)."""

    def __reduce_ex__(self, protocol: Any) -> Any:
        raise TypeError("a signer holds key material and cannot be pickled or copied")

    def __copy__(self) -> Any:
        raise TypeError("a signer holds key material and cannot be copied")

    def __deepcopy__(self, memo: Any) -> Any:
        raise TypeError("a signer holds key material and cannot be copied")


def _env_value(name: str, env: Optional[Mapping[str, str]]) -> str:
    src = os.environ if env is None else env
    val = src.get(name)
    if not isinstance(val, str) or not val.strip():
        raise SignerConfigError("KEY_ENV_MISSING", name)
    return val.strip()


def _int_strict(v: Any, name: str, lo: int = 0, hi: int = MAX_UINT256) -> int:
    """An exact integer in [lo, hi]. A bool, float, fractional Decimal, NaN or a malformed string is refused. A decimal string of
    digits (or 0x-hex) is accepted, as the Polymarket order dict carries its amounts as strings."""
    if isinstance(v, bool):
        raise SignerRefusal("INT_INVALID", name)
    if isinstance(v, int):
        out = v
    elif isinstance(v, str) and re.fullmatch(r"[0-9]{1,78}", v):
        out = int(v)
    elif isinstance(v, str) and re.fullmatch(r"0x[0-9a-fA-F]{1,64}", v):
        out = int(v, 16)
    elif isinstance(v, Decimal) and v.is_finite() and v == v.to_integral_value():
        out = int(v)
    else:
        raise SignerRefusal("INT_INVALID", name)
    if not lo <= out <= hi:
        raise SignerRefusal("INT_OUT_OF_RANGE", name)
    return out


def _address(v: Any, name: str, *, allow_zero: bool = True) -> str:
    """A checksummed 0x address. A wrong-case mixed checksum is refused (a typo guard), all-lower / all-upper are accepted."""
    from eth_utils import is_checksum_address, to_checksum_address
    if not isinstance(v, str) or not _ADDR_RE.fullmatch(v):
        raise SignerRefusal("ADDRESS_INVALID", name)
    body = v[2:]
    if body != body.lower() and body != body.upper() and not is_checksum_address(v):
        raise SignerRefusal("ADDRESS_CHECKSUM_INVALID", name)
    out = to_checksum_address(v)
    if not allow_zero and out == ZERO_ADDRESS:
        raise SignerRefusal("ADDRESS_ZERO", name)
    return out


def _load_eth_account(private_key: Any) -> Any:
    """eth_account LocalAccount for a 32-byte secp256k1 key (0x-hex or raw bytes). The key text is never echoed in an error."""
    from eth_account import Account
    if isinstance(private_key, (bytes, bytearray)):
        raw = bytes(private_key)
    elif isinstance(private_key, str):
        h = private_key.strip()
        h = h[2:] if h[:2] in ("0x", "0X") else h
        if not re.fullmatch(r"[0-9a-fA-F]{64}", h):
            raise SignerConfigError("PRIVATE_KEY_MALFORMED", "expected 32 bytes of hex")
        raw = bytes.fromhex(h)
    else:
        raise SignerConfigError("PRIVATE_KEY_MALFORMED", type(private_key).__name__)
    if len(raw) != 32:
        raise SignerConfigError("PRIVATE_KEY_MALFORMED", "expected 32 bytes")
    try:
        return Account.from_key(raw)
    except Exception as e:                        # out-of-range scalar etc.; never echo the key
        raise SignerConfigError("PRIVATE_KEY_INVALID", type(e).__name__) from None


def _check_expected(acct: Any, expected_address: Optional[str]) -> None:
    if expected_address is not None and _address(expected_address, "expected_address") != acct.address:
        raise SignerConfigError("KEY_ADDRESS_MISMATCH", f"key is {mask_address(acct.address)}, expected {mask_address(expected_address)}")


# ------------------------------------------------------------------------------------------------ precomputed signing (Wave 61 B6)
# The HL, Polymarket and EVM signers used to go through eth_account per call, which rebuilds the generic EIP-712 / transaction encoder
# and re-derives the public key every time. They now hash the fixed parts once per signer and keep one key object. The digests, the
# ECDSA call and the output encodings are the ones eth_account produces (pinned by the SDK / py_order_utils / eth_account vectors and
# by tests/test_wave61_b6_signer_precompute.py, a randomized differential test against a frozen copy of the eth_account path).
EIP712_DOMAIN_TYPE = "EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"


def _eip712_domain_separator(name: str, version: str, chain_id: int, verifying_contract: str) -> bytes:
    """hashStruct(EIP712Domain) for the four-field domain (name, version, chainId, verifyingContract), as eth_account encodes it."""
    from eth_hash.auto import keccak
    return keccak(keccak(EIP712_DOMAIN_TYPE.encode("ascii")) + keccak(name.encode("utf-8")) + keccak(version.encode("utf-8"))
                  + chain_id.to_bytes(32, "big") + bytes(12) + bytes.fromhex(verifying_contract[2:]))


def _eip712_type_hash(primary: str, fields: Sequence[Mapping[str, str]]) -> bytes:
    """keccak(encodeType) for a struct with no nested struct types."""
    from eth_hash.auto import keccak
    return keccak((primary + "(" + ",".join(f"{f['type']} {f['name']}" for f in fields) + ")").encode("ascii"))


class _Secp256k1Key(_NoCopy):
    """One secp256k1 signing key, built once per signer. sign(digest) -> (recovery id 0|1, r, s), exactly what eth_account's sign path
    gets from eth_keys' PrivateKey.sign_msg_hash: under eth_keys' coincurve backend that is coincurve's sign_recoverable(digest,
    hasher=None) (RFC 6979, low-S) on a key object rebuilt per call, here kept; under any other backend, the eth_keys key's own
    sign_msg_hash. The backend is resolved once, when the signer is built. Never repr'd, pickled or copied (S1)."""

    def __init__(self, raw: bytes) -> None:
        from eth_keys import keys
        from eth_keys.backends.coincurve import CoinCurveECCBackend
        self._cc: Any = None
        self._ek: Any = None
        failed = ""
        try:
            ek = keys.PrivateKey(raw)
            if isinstance(ek.backend, CoinCurveECCBackend):
                import coincurve
                self._cc = coincurve.PrivateKey(raw)
            else:
                self._ek = ek
        except Exception as e:
            failed = type(e).__name__
        if failed:                                # never echo the key; raised outside the handler, so no __context__ is kept
            raise SignerConfigError("PRIVATE_KEY_INVALID", failed)

    def sign(self, digest: bytes) -> Tuple[int, int, int]:
        if self._cc is not None:
            sig = self._cc.sign_recoverable(digest, hasher=None)
            return sig[64], int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:64], "big")
        v, r, s = self._ek.sign_msg_hash(digest).vrs
        return v, r, s

    def __repr__(self) -> str:
        return "_Secp256k1Key(***)"

    __str__ = __repr__


def _signing_key(acct: Any) -> _Secp256k1Key:
    return _Secp256k1Key(bytes(acct.key))


def _rlp(item: Any) -> bytes:
    """RLP (Ethereum yellow paper, appendix B) of bytes and (nested) lists of bytes."""
    if isinstance(item, bytes):
        if len(item) == 1 and item[0] < 0x80:
            return item
        return _rlp_prefix(len(item), 0x80) + item
    body = b"".join([_rlp(x) for x in item])
    return _rlp_prefix(len(body), 0xC0) + body


def _rlp_prefix(n: int, offset: int) -> bytes:
    if n < 56:
        return bytes((offset + n,))
    nb = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes((offset + 55 + len(nb),)) + nb


def _rlp_uint(v: int) -> bytes:
    """A non-negative integer as RLP wants it: minimal big-endian bytes, zero as the empty string."""
    return v.to_bytes((v.bit_length() + 7) // 8, "big") if v else b""


# ================================================================================================ canonical MessagePack
def canonical_msgpack(obj: Any) -> bytes:
    """MessagePack bytes for Hyperliquid's action wire subset, byte-identical to msgpack-python's packb(obj) (use_bin_type=True):
    nil, bool, int (smallest fixint / uint8..64 for >= 0, int8..64 for < 0), str (fixstr / str8 / str16 / str32, UTF-8), bin
    (bin8 / bin16 / bin32), array (list / tuple: fixarray / array16 / array32) and map (dict, insertion order kept: fixmap / map16 /
    map32; keys must be str). A float, Decimal or any other type is refused: Hyperliquid carries prices and sizes as strings."""
    out = bytearray()
    _pack(obj, out, 0)
    return bytes(out)


def _pack(o: Any, out: bytearray, depth: int) -> None:
    if depth > MSGPACK_MAX_DEPTH:
        raise SignerRefusal("MSGPACK_TOO_DEEP")
    t = type(o)                                   # exact-type fast path for the action wire's hot types (P12); the same bytes as the
    if t is str:                                  # generic chain below, which still handles subclasses and every other type
        _pack_str(o, out)
    elif t is dict:
        _pack_map(o, out, depth)
    elif t is int:
        _pack_int(o, out)
    elif t is list:
        _pack_array(o, out, depth)
    elif o is None:
        out.append(0xC0)
    elif o is True:
        out.append(0xC3)
    elif o is False:
        out.append(0xC2)
    elif isinstance(o, int):
        _pack_int(o, out)
    elif isinstance(o, str):
        _pack_str(o, out)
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
            raise SignerRefusal("MSGPACK_BIN_TOO_LONG")
        out += bytes(o)
    elif isinstance(o, (list, tuple)):
        _pack_array(o, out, depth)
    elif isinstance(o, Mapping):
        _pack_map(o, out, depth)
    else:
        raise SignerRefusal("MSGPACK_TYPE_REFUSED", type(o).__name__)


def _pack_str(o: str, out: bytearray) -> None:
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
        raise SignerRefusal("MSGPACK_STR_TOO_LONG")
    out += b


def _pack_array(o: Sequence[Any], out: bytearray, depth: int) -> None:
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
        raise SignerRefusal("MSGPACK_ARRAY_TOO_LONG")
    for item in o:
        _pack(item, out, depth + 1)


def _pack_map(o: Mapping[Any, Any], out: bytearray, depth: int) -> None:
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
        raise SignerRefusal("MSGPACK_MAP_TOO_LONG")
    for k, v in o.items():
        if not isinstance(k, str):
            raise SignerRefusal("MSGPACK_KEY_NOT_STR", type(k).__name__)
        _pack(k, out, depth + 1)
        _pack(v, out, depth + 1)


def _pack_int(v: int, out: bytearray) -> None:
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
            raise SignerRefusal("MSGPACK_INT_OUT_OF_RANGE")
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
            raise SignerRefusal("MSGPACK_INT_OUT_OF_RANGE")


# ================================================================================================ Signer 1: Hyperliquid L1
def hl_action_hash(action: Mapping[str, Any], nonce: int, vault_address: Optional[str] = None,
                   expires_after: Optional[int] = None) -> bytes:
    """keccak256(msgpack(action) || nonce u64 BE || 0x00 (no vault) | 0x01 || vault 20 bytes [|| 0x00 || expiresAfter u64 BE])."""
    from eth_utils import keccak
    if not isinstance(action, Mapping):
        raise SignerRefusal("HL_ACTION_NOT_A_MAPPING")
    n = _int_strict(nonce, "nonce", 0, 2 ** 64 - 1)
    data = canonical_msgpack(action) + n.to_bytes(8, "big")
    if vault_address is None:
        data += b"\x00"
    else:
        data += b"\x01" + bytes.fromhex(_address(vault_address, "vault_address", allow_zero=False)[2:])
    if expires_after is not None:
        data += b"\x00" + _int_strict(expires_after, "expires_after", 1, 2 ** 64 - 1).to_bytes(8, "big")
    return keccak(data)


def hl_phantom_agent(action_hash: bytes, source: str = HL_SOURCE_MAINNET) -> Dict[str, Any]:
    """{"source": "a", "connectionId": hash}. Only the mainnet source is ever built (STRICT_MAINNET_ONLY)."""
    if source != HL_SOURCE_MAINNET:
        raise SignerRefusal("HL_TESTNET_SOURCE_REFUSED", "the phantom agent source must be 'a' (mainnet)")
    if not isinstance(action_hash, (bytes, bytearray)) or len(action_hash) != 32:
        raise SignerRefusal("HL_ACTION_HASH_INVALID")
    return {"source": HL_SOURCE_MAINNET, "connectionId": bytes(action_hash)}


def hl_l1_typed_data(action_hash: bytes, source: str = HL_SOURCE_MAINNET) -> Dict[str, Any]:
    """The full EIP-712 message signed for an L1 action (domain Exchange / 1 / 1337 / zero address, primary type Agent)."""
    return {
        "types": {
            "EIP712Domain": [{"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                             {"name": "chainId", "type": "uint256"}, {"name": "verifyingContract", "type": "address"}],
            **HL_AGENT_TYPES,
        },
        "primaryType": "Agent",
        "domain": dict(HL_EIP712_DOMAIN),
        "message": hl_phantom_agent(action_hash, source),
    }


class HyperliquidL1Signer(_NoCopy):
    """Hyperliquid mainnet L1 (phantom agent) signer. Callable as sign_action(action, nonce) -> {"r": "0x..", "s": "0x..", "v": 27|28},
    the shape HLUniversalTransport takes. Only action types in allowed_action_types (default "order" and "cancelByCloid", as
    mainnet.ALLOWED_ACTIONS) are signed. A vault_address is hashed into every signature, so the transport must post the same
    vaultAddress or the venue rejects every action, cancels included (W62 B6): it needs vault_wired=True, and the vault is part of
    the signing call: HLUniversalTransport calls sign_action(action, nonce, vault_address) with the vaultAddress it will post, and
    this signer refuses (HL_VAULT_MISMATCH) any vault other than its own, None included. A two-argument wrapper (lambda,
    functools.partial) therefore fails at the call and the transport refuses the send (SIGNER_FAILED) instead of posting an action
    signed for another vault."""

    _OWN_VAULT: Any = object()                        # sign_l1_action's "use this signer's vault" default

    def __init__(self, private_key: Union[str, bytes], *, expected_address: Optional[str] = None,
                 allowed_action_types: Iterable[str] = HL_DEFAULT_ACTIONS, vault_address: Optional[str] = None,
                 vault_wired: bool = False) -> None:
        from eth_hash.auto import keccak
        self._acct = _load_eth_account(private_key)
        _check_expected(self._acct, expected_address)
        allowed = frozenset(allowed_action_types) if not isinstance(allowed_action_types, str) else frozenset({allowed_action_types})
        if not allowed or not allowed <= HL_L1_ACTION_TYPES:
            raise SignerConfigError("HL_ACTION_TYPES_INVALID", ",".join(sorted(str(a) for a in allowed - HL_L1_ACTION_TYPES))[:80])
        self.allowed_action_types = allowed
        if vault_address is not None and vault_wired is not True:
            raise SignerConfigError("HL_VAULT_NOT_WIRED", "pass vault_wired=True and the same vault_address to the transport")
        self.vault_address = None if vault_address is None else _address(vault_address, "vault_address", allow_zero=False)
        # Fixed per signer (P3): "\x19\x01" || domain separator, and the Agent struct prefix typeHash || keccak("a") (mainnet source).
        d = HL_EIP712_DOMAIN
        self._eip712_prefix = b"\x19\x01" + _eip712_domain_separator(d["name"], d["version"], d["chainId"], d["verifyingContract"])
        self._agent_prefix = _eip712_type_hash("Agent", HL_AGENT_TYPES["Agent"]) + keccak(HL_SOURCE_MAINNET.encode("utf-8"))
        self._sk = _signing_key(self._acct)

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None, *, var: str = HL_PRIVATE_KEY_ENV, **kw: Any) -> "HyperliquidL1Signer":
        """The key from the environment variable var (default APEX_HL_PRIVATE_KEY), read only now."""
        return cls(_env_value(var, env), **kw)

    @property
    def address(self) -> str:
        return self._acct.address

    def __repr__(self) -> str:
        return (f"HyperliquidL1Signer(address={mask_address(self.address)}, source='a', vault="
                f"{mask_address(self.vault_address) if self.vault_address else None}, actions={sorted(self.allowed_action_types)})")

    __str__ = __repr__

    def _vault_matches(self, vault_address: Any) -> bool:
        mine = self.vault_address
        if vault_address is None or mine is None:
            return vault_address is None and mine is None
        return isinstance(vault_address, str) and vault_address.lower() == mine.lower()

    def sign_l1_action(self, action: Mapping[str, Any], nonce: int, vault_address: Any = _OWN_VAULT,
                       expires_after: Optional[int] = None) -> Dict[str, Any]:
        """Sign one L1 action. vault_address omitted: this signer's own vault (None for a plain signer). A plain signer signs for an
        explicit vault_address (the SDK's call shape, pinned by the vector tests); a vault-bound signer refuses any explicit vault
        other than its own, None included (HL_VAULT_MISMATCH), so a wrapper cannot make it sign for a vault it will not post."""
        from eth_hash.auto import keccak
        if not isinstance(action, Mapping):
            raise SignerRefusal("HL_ACTION_NOT_A_MAPPING")
        kind = action.get("type")
        if kind not in self.allowed_action_types:
            raise SignerRefusal("HL_ACTION_TYPE_REFUSED", str(kind)[:32])
        if "builder" in action:
            raise SignerRefusal("HL_BUILDER_FIELD_REFUSED", "APEX never pays a builder fee")
        if vault_address is self._OWN_VAULT:
            vault = self.vault_address
        elif self.vault_address is not None and not self._vault_matches(vault_address):
            raise SignerRefusal("HL_VAULT_MISMATCH", "this signer signs only for its own vault")
        else:
            vault = vault_address
        h = hl_action_hash(action, nonce, vault, expires_after)
        failed = ""
        try:
            # = the EIP-712 digest of hl_l1_typed_data(h): keccak(0x1901 || domainSeparator || hashStruct(Agent{"a", h}))
            v_raw, r, s = self._sk.sign(keccak(self._eip712_prefix + keccak(self._agent_prefix + h)))
        except Exception as e:
            failed = type(e).__name__
        if failed:                                    # raised outside the handler: no __context__ is kept (S1)
            raise SignerError("HL_SIGN_FAILED", failed)
        return {"r": hex(r), "s": hex(s), "v": v_raw + 27}

    def __call__(self, action: Mapping[str, Any], nonce: int, vault_address: Optional[str] = None) -> Dict[str, Any]:
        """The transport call shape: sign_action(action, nonce, vault_address), vault_address being the vaultAddress the transport
        will post (None = no vault). It must equal this signer's vault, both None included (HL_VAULT_MISMATCH otherwise)."""
        if not self._vault_matches(vault_address):
            raise SignerRefusal("HL_VAULT_MISMATCH", "the posted vaultAddress differs from the vault this signer signs for")
        return self.sign_l1_action(action, nonce)


def build_hl_l1_signer(private_key: Optional[Union[str, bytes]] = None, *, env: Optional[Mapping[str, str]] = None,
                       **kw: Any) -> HyperliquidL1Signer:
    """A HyperliquidL1Signer from an explicit key or, when none is given, from APEX_HL_PRIVATE_KEY."""
    return HyperliquidL1Signer(private_key, **kw) if private_key is not None else HyperliquidL1Signer.from_env(env, **kw)


def recover_hl_l1_signer(action: Mapping[str, Any], nonce: int, signature: Mapping[str, Any], vault_address: Optional[str] = None,
                         expires_after: Optional[int] = None) -> str:
    """The address that made signature over this action (mainnet source): an offline verifier for tests and reconciliation."""
    from eth_account import Account
    from eth_account.messages import encode_typed_data
    msg = encode_typed_data(full_message=hl_l1_typed_data(hl_action_hash(action, nonce, vault_address, expires_after)))
    return Account.recover_message(msg, vrs=(int(signature["v"]), int(signature["r"], 16), int(signature["s"], 16)))


# ================================================================================================ Signer 2: Polymarket CLOB
def polymarket_domain(neg_risk: bool) -> Dict[str, Any]:
    if not isinstance(neg_risk, bool):
        raise SignerRefusal("POLY_NEG_RISK_INVALID")
    return {"name": POLY_EXCHANGE_NAME, "version": "1", "chainId": POLYGON_CHAIN_ID,
            "verifyingContract": POLY_NEG_RISK_CTF_EXCHANGE if neg_risk else POLY_CTF_EXCHANGE}


def polymarket_order_message(order: Mapping[str, Any]) -> Dict[str, Any]:
    """The Order struct values from a PolymarketClobTransport order dict (string amounts, "BUY"/"SELL" side), typed and range-checked."""
    if not isinstance(order, Mapping):
        raise SignerRefusal("POLY_ORDER_NOT_A_MAPPING")
    missing = [f["name"] for f in POLY_ORDER_TYPES["Order"] if f["name"] not in order]
    if missing:
        raise SignerRefusal("POLY_ORDER_FIELD_MISSING", ",".join(missing))
    side = order["side"]
    if isinstance(side, str) and side in POLY_SIDES:
        side_i = POLY_SIDES[side]
    elif type(side) is int and side in (0, 1):
        side_i = side
    else:
        raise SignerRefusal("POLY_SIDE_INVALID")
    sig_type = order["signatureType"]
    if type(sig_type) is not int or sig_type not in POLY_SIGNATURE_TYPES:
        raise SignerRefusal("POLY_SIGNATURE_TYPE_INVALID")
    msg = {
        "salt": _int_strict(order["salt"], "salt"),
        "maker": _address(order["maker"], "maker", allow_zero=False),
        "signer": _address(order["signer"], "signer", allow_zero=False),
        "taker": _address(order["taker"], "taker"),
        "tokenId": _int_strict(order["tokenId"], "tokenId", 1),
        "makerAmount": _int_strict(order["makerAmount"], "makerAmount", 1),
        "takerAmount": _int_strict(order["takerAmount"], "takerAmount", 1),
        "expiration": _int_strict(order["expiration"], "expiration"),
        "nonce": _int_strict(order["nonce"], "nonce"),
        "feeRateBps": _int_strict(order["feeRateBps"], "feeRateBps", 0, 10_000),
        "side": side_i,
        "signatureType": sig_type,
    }
    if sig_type == 0 and msg["maker"] != msg["signer"]:
        raise SignerRefusal("POLY_EOA_MAKER_NOT_SIGNER", "signatureType 0 (EOA) needs maker == signer")
    return msg


def polymarket_typed_data(order: Mapping[str, Any], neg_risk: bool) -> Dict[str, Any]:
    return {
        "types": {
            "EIP712Domain": [{"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                             {"name": "chainId", "type": "uint256"}, {"name": "verifyingContract", "type": "address"}],
            **POLY_ORDER_TYPES,
        },
        "primaryType": "Order",
        "domain": polymarket_domain(neg_risk),
        "message": polymarket_order_message(order),
    }


def polymarket_order_hash(order: Mapping[str, Any], neg_risk: bool) -> str:
    """The EIP-712 digest of the order (the CLOB's order id), 0x + 64 hex."""
    from eth_account.messages import _hash_eip191_message, encode_typed_data
    return "0x" + bytes(_hash_eip191_message(encode_typed_data(full_message=polymarket_typed_data(order, neg_risk)))).hex()


class PolymarketEip712Signer(_NoCopy):
    """Polymarket CTF / NegRisk CTF Exchange order signer on Polygon mainnet. Callable as order_signer(order, neg_risk) ->
    {"signature": "0x" + 130 hex (r || s || v, v 27/28), "order_hash": "0x" + 64 hex}, the shape PolymarketClobTransport takes. The
    order's signer field must be this key's address (a mismatched order is refused, never signed)."""

    def __init__(self, private_key: Union[str, bytes], *, expected_address: Optional[str] = None) -> None:
        self._acct = _load_eth_account(private_key)
        _check_expected(self._acct, expected_address)
        # Fixed per signer (P5): "\x19\x01" || domain separator for both exchanges, the Order type hash and the field layout.
        self._eip712_prefix = {nr: b"\x19\x01" + _eip712_domain_separator(POLY_EXCHANGE_NAME, "1", POLYGON_CHAIN_ID,
                                                                          POLY_NEG_RISK_CTF_EXCHANGE if nr else POLY_CTF_EXCHANGE)
                               for nr in (False, True)}
        self._order_type_hash = _eip712_type_hash("Order", POLY_ORDER_TYPES["Order"])
        self._order_fields = tuple((f["name"], f["type"] == "address") for f in POLY_ORDER_TYPES["Order"])
        self._sk = _signing_key(self._acct)

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None, *, var: str = POLY_PRIVATE_KEY_ENV, **kw: Any) -> "PolymarketEip712Signer":
        return cls(_env_value(var, env), **kw)

    @property
    def address(self) -> str:
        return self._acct.address

    def __repr__(self) -> str:
        return f"PolymarketEip712Signer(address={mask_address(self.address)}, chainId={POLYGON_CHAIN_ID})"

    __str__ = __repr__

    def sign_order(self, order: Mapping[str, Any], neg_risk: bool) -> Dict[str, str]:
        from eth_hash.auto import keccak
        if not isinstance(neg_risk, bool):            # checked first, as polymarket_typed_data builds the domain before the message
            raise SignerRefusal("POLY_NEG_RISK_INVALID")
        msg = polymarket_order_message(order)
        if msg["signer"] != self.address:
            raise SignerRefusal("POLY_SIGNER_NOT_THIS_KEY", f"order signer {mask_address(msg['signer'])}")
        failed = ""
        try:
            # = the EIP-712 digest of polymarket_typed_data(order, neg_risk): uint words big-endian, addresses left-padded to 32 bytes
            enc = b"".join([bytes(12) + bytes.fromhex(msg[name][2:]) if is_addr else msg[name].to_bytes(32, "big")
                            for name, is_addr in self._order_fields])
            digest = keccak(self._eip712_prefix[neg_risk] + keccak(self._order_type_hash + enc))
            v_raw, r, s = self._sk.sign(digest)
        except Exception as e:
            failed = type(e).__name__
        if failed:                                    # raised outside the handler: no __context__ is kept (S1)
            raise SignerError("POLY_SIGN_FAILED", failed)
        sig = r.to_bytes(32, "big") + s.to_bytes(32, "big") + bytes((v_raw + 27,))
        return {"signature": "0x" + sig.hex(), "order_hash": "0x" + digest.hex()}

    def __call__(self, order: Mapping[str, Any], neg_risk: bool) -> Dict[str, str]:
        return self.sign_order(order, neg_risk)


def build_polymarket_eip712_signer(private_key: Optional[Union[str, bytes]] = None, *, env: Optional[Mapping[str, str]] = None,
                                   **kw: Any) -> PolymarketEip712Signer:
    return PolymarketEip712Signer(private_key, **kw) if private_key is not None else PolymarketEip712Signer.from_env(env, **kw)


def recover_polymarket_signer(order: Mapping[str, Any], neg_risk: bool, signature: str) -> str:
    from eth_account import Account
    from eth_account.messages import encode_typed_data
    return Account.recover_message(encode_typed_data(full_message=polymarket_typed_data(order, neg_risk)), signature=signature)


# ================================================================================================ Signer 3: Kalshi RSA-PSS
def _load_pem_private_key(pem: Union[str, bytes]) -> Any:
    from cryptography.hazmat.primitives import serialization
    # Check before converting: a Unicode{En,De}codeError carries the whole key text in e.args / e.object (and on __context__).
    if isinstance(pem, str):
        if not pem.isascii():
            raise SignerConfigError("PEM_NOT_ASCII")
        data = pem.encode("ascii")
    elif isinstance(pem, (bytes, bytearray)):
        data = bytes(pem)
        if not data.isascii():
            raise SignerConfigError("PEM_NOT_ASCII")
    else:
        raise SignerConfigError("PEM_PRIVATE_KEY_INVALID", type(pem).__name__)
    try:
        return serialization.load_pem_private_key(data, password=None)
    except Exception as e:                        # never echo the PEM
        raise SignerConfigError("PEM_PRIVATE_KEY_INVALID", type(e).__name__) from None


def check_key_file_stat(st: os.stat_result, *, posix: bool, uid: Optional[int] = None) -> None:
    """W62 B5, the same rule as the node signers: a regular file (never a symlink), on POSIX owned by this process's uid with no
    group / other bits (mode & 0o077 == 0).

    The owner / mode rule and the O_NOFOLLOW open in _read_key_file protect POSIX hosts ONLY. On Windows there are no POSIX owner /
    mode bits (os.stat fakes them), no O_NOFOLLOW and no ACL check here: only the file type of the path is checked, and a path swapped
    to a symlink between the lstat and the open is followed. On a Windows host the key file's protection is entirely the ACL the
    owner sets (readable by the runner's account alone) and a key directory nobody else can write."""
    if stat.S_ISLNK(st.st_mode):
        raise SignerConfigError("KEY_FILE_SYMLINK_REFUSED")
    if not stat.S_ISREG(st.st_mode):
        raise SignerConfigError("KEY_FILE_NOT_REGULAR")
    if posix:
        if st.st_uid != uid:
            raise SignerConfigError("KEY_FILE_OWNER_MISMATCH")
        if st.st_mode & 0o077:
            raise SignerConfigError("KEY_FILE_MODE_TOO_OPEN", "chmod 600")


def _read_key_file(path: Union[str, Path]) -> bytes:
    posix = os.name == "posix"
    uid = os.geteuid() if posix else None
    try:
        check_key_file_stat(os.lstat(path), posix=posix, uid=uid)
        # O_NOFOLLOW + fstat on the open descriptor: a swap to a symlink after the lstat is refused, not followed.
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    except OSError as e:
        raise SignerConfigError("KEY_FILE_UNREADABLE", type(e).__name__) from None
    try:
        check_key_file_stat(os.fstat(fd), posix=posix, uid=uid)
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            data = fh.read(64 * 1024 + 1)
    except OSError as e:
        raise SignerConfigError("KEY_FILE_UNREADABLE", type(e).__name__) from None
    finally:
        if fd >= 0:
            os.close(fd)
    if not data or len(data) > 64 * 1024:
        raise SignerConfigError("KEY_FILE_SIZE_INVALID")
    return data


class KalshiRsaPssSigner(_NoCopy):
    """Kalshi trade-api v2 request signer: signer(message: bytes) -> base64 RSA-PSS SHA-256 signature (MGF1 SHA-256, salt length =
    digest length), the shape KalshiRestTransport takes. The message is built by the transport (timestamp_ms + METHOD + path)."""

    def __init__(self, private_key_pem: Union[str, bytes]) -> None:
        from cryptography.hazmat.primitives.asymmetric import rsa
        key = _load_pem_private_key(private_key_pem)
        if not isinstance(key, rsa.RSAPrivateKey):
            raise SignerConfigError("KALSHI_KEY_NOT_RSA")
        if key.key_size < KALSHI_MIN_RSA_BITS:
            raise SignerConfigError("KALSHI_KEY_TOO_SMALL", str(key.key_size))
        self._key = key

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None, *, pem_var: str = KALSHI_PEM_ENV,
                 path_var: str = KALSHI_PEM_PATH_ENV) -> "KalshiRsaPssSigner":
        """The PEM from pem_var (literal text, "\\n" escapes allowed) or, when absent, from the file named by path_var."""
        src = os.environ if env is None else env
        pem = src.get(pem_var)
        if isinstance(pem, str) and pem.strip():
            return cls(pem.strip().replace("\\n", "\n"))
        path = src.get(path_var)
        if isinstance(path, str) and path.strip():
            return cls(_read_key_file(path.strip()))
        raise SignerConfigError("KEY_ENV_MISSING", f"{pem_var} or {path_var}")

    @classmethod
    def from_pem_file(cls, path: Union[str, Path]) -> "KalshiRsaPssSigner":
        return cls(_read_key_file(path))

    @property
    def key_size(self) -> int:
        return int(self._key.key_size)

    def public_key(self) -> Any:
        return self._key.public_key()

    def __repr__(self) -> str:
        return f"KalshiRsaPssSigner(rsa_bits={self.key_size}, padding=PSS-SHA256)"

    __str__ = __repr__

    def sign(self, message: bytes) -> str:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        if not isinstance(message, (bytes, bytearray)) or not message or len(message) > 8192:
            raise SignerRefusal("KALSHI_MESSAGE_INVALID")
        try:
            sig = self._key.sign(bytes(message), padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
                                 hashes.SHA256())
        except Exception as e:
            raise SignerError("KALSHI_SIGN_FAILED", type(e).__name__) from None
        return base64.b64encode(sig).decode("ascii")

    def sign_request(self, timestamp_ms: int, method: str, path: str) -> str:
        """The signature over timestamp_ms + METHOD + path (query stripped), as kalshi_signing_message builds it."""
        ts = _int_strict(timestamp_ms, "timestamp_ms", 1, 2 ** 63 - 1)
        if not isinstance(method, str) or method.upper() not in _HTTP_METHODS or not isinstance(path, str) or not path.startswith("/"):
            raise SignerRefusal("KALSHI_REQUEST_INVALID")
        return self.sign(f"{ts}{method.upper()}{path.split('?')[0]}".encode("utf-8"))

    def __call__(self, message: bytes) -> str:
        return self.sign(message)


def build_kalshi_rsa_pss_signer(private_key_pem: Optional[Union[str, bytes]] = None, *, env: Optional[Mapping[str, str]] = None,
                                pem_path: Optional[Union[str, Path]] = None) -> KalshiRsaPssSigner:
    if private_key_pem is not None:
        return KalshiRsaPssSigner(private_key_pem)
    if pem_path is not None:
        return KalshiRsaPssSigner.from_pem_file(pem_path)
    return KalshiRsaPssSigner.from_env(env)


# ================================================================================================ Signer 4: EVM EIP-1559 + DeFi calldata
def _selector(signature: str) -> str:
    from eth_utils import keccak
    return keccak(text=signature)[:4].hex()


DEFI_SIGNATURES: Dict[str, str] = {
    "aave_v3_supply": "supply(address,uint256,address,uint16)",
    "aave_v3_withdraw": "withdraw(address,uint256,address)",
    "aave_v3_repay": "repay(address,uint256,uint256,address)",
    "erc4626_deposit": "deposit(uint256,address)",
    "erc4626_redeem": "redeem(uint256,address,address)",
    "univ3_mint": "mint((address,address,uint24,int24,int24,uint256,uint256,uint256,uint256,address,uint256))",
    "univ3_increase_liquidity": "increaseLiquidity((uint256,uint256,uint256,uint256,uint256,uint256))",
    "univ3_decrease_liquidity": "decreaseLiquidity((uint256,uint128,uint256,uint256,uint256))",
    "univ3_collect": "collect((uint256,address,uint128,uint128))",
}
DEFI_SELECTORS: Dict[str, str] = {name: _selector(sig) for name, sig in DEFI_SIGNATURES.items()}
UNIV3_FEE_TIERS = frozenset({100, 500, 3000, 10000})
UNIV3_MIN_TICK, UNIV3_MAX_TICK = -887272, 887272
AAVE_VARIABLE_RATE_MODE = 2            # stable-rate borrowing is retired on Aave v3 markets: only variable debt is repaid here


def _abi_types(signature: str) -> List[str]:
    inner = signature[signature.index("(") + 1:-1]
    if inner.startswith("("):
        return [inner]
    return inner.split(",")


def _calldata(name: str, args: Sequence[Any]) -> str:
    from eth_abi import encode
    sig = DEFI_SIGNATURES[name]
    try:
        body = encode(_abi_types(sig), list(args))
    except Exception as e:
        raise SignerRefusal("CALLDATA_ENCODE_FAILED", f"{name}: {type(e).__name__}") from None
    return "0x" + DEFI_SELECTORS[name] + body.hex()


def _amount(v: Any, name: str, *, positive: bool = True, hi: int = MAX_UINT256) -> int:
    return _int_strict(v, name, 1 if positive else 0, hi)


def aave_v3_supply(asset: str, amount: int, on_behalf_of: str, referral_code: int = 0) -> str:
    return _calldata("aave_v3_supply", [_address(asset, "asset", allow_zero=False), _amount(amount, "amount"),
                                        _address(on_behalf_of, "on_behalf_of", allow_zero=False),
                                        _int_strict(referral_code, "referral_code", 0, 2 ** 16 - 1)])


def aave_v3_withdraw(asset: str, amount: int, to: str) -> str:
    """amount = MAX_UINT256 withdraws the whole balance (Aave's documented sentinel)."""
    return _calldata("aave_v3_withdraw", [_address(asset, "asset", allow_zero=False), _amount(amount, "amount"),
                                          _address(to, "to", allow_zero=False)])


def aave_v3_repay(asset: str, amount: int, on_behalf_of: str, interest_rate_mode: int = AAVE_VARIABLE_RATE_MODE) -> str:
    if interest_rate_mode != AAVE_VARIABLE_RATE_MODE or isinstance(interest_rate_mode, bool):
        raise SignerRefusal("AAVE_RATE_MODE_REFUSED", "only variable (2) debt is repaid")
    return _calldata("aave_v3_repay", [_address(asset, "asset", allow_zero=False), _amount(amount, "amount"), AAVE_VARIABLE_RATE_MODE,
                                       _address(on_behalf_of, "on_behalf_of", allow_zero=False)])


def erc4626_deposit(assets: int, receiver: str) -> str:
    return _calldata("erc4626_deposit", [_amount(assets, "assets"), _address(receiver, "receiver", allow_zero=False)])


def erc4626_redeem(shares: int, receiver: str, owner: str) -> str:
    return _calldata("erc4626_redeem", [_amount(shares, "shares"), _address(receiver, "receiver", allow_zero=False),
                                        _address(owner, "owner", allow_zero=False)])


def _deadline(v: Any) -> int:
    return _int_strict(v, "deadline", 1, 2 ** 64 - 1)


def univ3_mint(*, token0: str, token1: str, fee: int, tick_lower: int, tick_upper: int, amount0_desired: int, amount1_desired: int,
               amount0_min: int, amount1_min: int, recipient: str, deadline: int) -> str:
    t0, t1 = _address(token0, "token0", allow_zero=False), _address(token1, "token1", allow_zero=False)
    if int(t0, 16) >= int(t1, 16):
        raise SignerRefusal("UNIV3_TOKEN_ORDER", "token0 must sort below token1")
    if type(fee) is not int or fee not in UNIV3_FEE_TIERS:
        raise SignerRefusal("UNIV3_FEE_TIER_INVALID")
    lo = _int_strict(tick_lower, "tick_lower", UNIV3_MIN_TICK, UNIV3_MAX_TICK)
    hi = _int_strict(tick_upper, "tick_upper", UNIV3_MIN_TICK, UNIV3_MAX_TICK)
    if lo >= hi:
        raise SignerRefusal("UNIV3_TICK_RANGE_INVALID")
    a0, a1 = _amount(amount0_desired, "amount0_desired", positive=False), _amount(amount1_desired, "amount1_desired", positive=False)
    if a0 == 0 and a1 == 0:
        raise SignerRefusal("UNIV3_ZERO_LIQUIDITY")
    m0, m1 = _amount(amount0_min, "amount0_min", positive=False, hi=a0), _amount(amount1_min, "amount1_min", positive=False, hi=a1)
    return _calldata("univ3_mint", [(t0, t1, fee, lo, hi, a0, a1, m0, m1, _address(recipient, "recipient", allow_zero=False),
                                     _deadline(deadline))])


def univ3_increase_liquidity(*, token_id: int, amount0_desired: int, amount1_desired: int, amount0_min: int, amount1_min: int,
                             deadline: int) -> str:
    a0, a1 = _amount(amount0_desired, "amount0_desired", positive=False), _amount(amount1_desired, "amount1_desired", positive=False)
    if a0 == 0 and a1 == 0:
        raise SignerRefusal("UNIV3_ZERO_LIQUIDITY")
    return _calldata("univ3_increase_liquidity", [(_amount(token_id, "token_id"), a0, a1,
                                                   _amount(amount0_min, "amount0_min", positive=False, hi=a0),
                                                   _amount(amount1_min, "amount1_min", positive=False, hi=a1), _deadline(deadline))])


def univ3_decrease_liquidity(*, token_id: int, liquidity: int, amount0_min: int, amount1_min: int, deadline: int) -> str:
    return _calldata("univ3_decrease_liquidity", [(_amount(token_id, "token_id"), _amount(liquidity, "liquidity", hi=MAX_UINT128),
                                                   _amount(amount0_min, "amount0_min", positive=False),
                                                   _amount(amount1_min, "amount1_min", positive=False), _deadline(deadline))])


def univ3_collect(*, token_id: int, recipient: str, amount0_max: int = MAX_UINT128, amount1_max: int = MAX_UINT128) -> str:
    a0 = _amount(amount0_max, "amount0_max", positive=False, hi=MAX_UINT128)
    a1 = _amount(amount1_max, "amount1_max", positive=False, hi=MAX_UINT128)
    if a0 == 0 and a1 == 0:
        raise SignerRefusal("UNIV3_COLLECT_NOTHING")
    return _calldata("univ3_collect", [(_amount(token_id, "token_id"), _address(recipient, "recipient", allow_zero=False), a0, a1)])


DEFI_ENCODERS: Dict[str, Callable[..., str]] = {
    "aave_v3_supply": aave_v3_supply, "aave_v3_withdraw": aave_v3_withdraw, "aave_v3_repay": aave_v3_repay,
    "erc4626_deposit": erc4626_deposit, "erc4626_redeem": erc4626_redeem, "univ3_mint": univ3_mint,
    "univ3_increase_liquidity": univ3_increase_liquidity, "univ3_decrease_liquidity": univ3_decrease_liquidity,
    "univ3_collect": univ3_collect,
}


def encode_defi_calldata(action: str, **params: Any) -> str:
    """0x calldata for one Stage 7 DeFi call by name (DEFI_ENCODERS). Every argument is range-checked; a refused input raises
    SignerRefusal before anything is encoded."""
    enc = DEFI_ENCODERS.get(action) if isinstance(action, str) else None
    if enc is None:
        raise SignerRefusal("DEFI_ACTION_UNKNOWN", str(action)[:40])
    try:
        return enc(**params)
    except TypeError as e:
        raise SignerRefusal("DEFI_PARAMS_INVALID", f"{action}: {type(e).__name__}") from None


def _hex_bytes(v: Any, name: str, max_len: int) -> bytes:
    if v is None or v == "" or v == b"":
        return b""
    if isinstance(v, (bytes, bytearray)):
        b = bytes(v)
    elif isinstance(v, str) and _HEX_RE.fullmatch(v) and len(v.removeprefix("0x")) % 2 == 0:
        b = bytes.fromhex(v.removeprefix("0x"))
    else:
        raise SignerRefusal("HEX_INVALID", name)
    if len(b) > max_len:
        raise SignerRefusal("HEX_TOO_LONG", name)
    return b


# Batching wrappers whose inner calls are decoded and checked one by one (W62 B3): signature -> (abi types, index of the call
# array, index of the calldata in each tuple (target address at index 0) or None when the items are bare calldata run against the
# wrapper itself, index of the per-call value in each tuple or None).
_DECODED_WRAPPERS: Dict[str, Tuple[List[str], int, Optional[int], Optional[int]]] = {
    "multicall(bytes[])": (["bytes[]"], 0, None, None),
    "multicall(uint256,bytes[])": (["uint256", "bytes[]"], 1, None, None),
    "multicall(bytes32,bytes[])": (["bytes32", "bytes[]"], 1, None, None),
    "batch(bytes[],bool)": (["bytes[]", "bool"], 0, None, None),                       # BoringBatchable (Sushi / Kashi / Abracadabra)
    "aggregate((address,bytes)[])": (["(address,bytes)[]"], 0, 1, None),
    "blockAndAggregate((address,bytes)[])": (["(address,bytes)[]"], 0, 1, None),
    "tryAggregate(bool,(address,bytes)[])": (["bool", "(address,bytes)[]"], 1, 1, None),
    "tryBlockAndAggregate(bool,(address,bytes)[])": (["bool", "(address,bytes)[]"], 1, 1, None),
    "aggregate3((address,bool,bytes)[])": (["(address,bool,bytes)[]"], 0, 2, None),
    "aggregate3Value((address,bool,uint256,bytes)[])": (["(address,bool,uint256,bytes)[]"], 0, 3, 2),
    "executeBatch((address,uint256,bytes)[])": (["(address,uint256,bytes)[]"], 0, 2, 1),  # ERC-4337 / ERC-7579 style account batch
}
CALL_WRAPPERS: Dict[str, Tuple[List[str], int, Optional[int], Optional[int]]] = {_selector(k): v for k, v in _DECODED_WRAPPERS.items()}
# Wrappers whose payload is not decoded here (packed, command-encoded, parallel arrays, or nesting callback bundles inside opaque
# bytes as Morpho Bundler3 does): never signed under allow_any_call; signed only when (to, selector) is exactly in allowed_calls,
# and then their payload is NOT checked.
OPAQUE_WRAPPER_SELECTORS: FrozenSet[str] = frozenset(_selector(sig) for sig in (
    "multiSend(bytes)", "execute(bytes,bytes[],uint256)", "execute(bytes,bytes[])", "execute(address,uint256,bytes)",
    "execTransaction(address,uint256,bytes,uint8,uint256,uint256,uint256,address,address,bytes)",
    "multicall((address,bytes,uint256,bool,bytes32)[])", "executeBatch(address[],uint256[],bytes[])",
    "executeBatch(address[],bytes[])"))
# DEFI_SIGNATURES argument paths that name who receives the funds or the position: the signer itself, or an allowlisted beneficiary.
DEFI_BENEFICIARY_PATHS: Dict[str, Tuple[Tuple[int, ...], ...]] = {
    "aave_v3_supply": ((2,),), "aave_v3_withdraw": ((2,),), "aave_v3_repay": ((3,),), "erc4626_deposit": ((1,),),
    "erc4626_redeem": ((1,),), "univ3_mint": ((0, 9),), "univ3_collect": ((0, 1),),
}
_BENEFICIARY_BY_SELECTOR = {DEFI_SELECTORS[n]: (_abi_types(DEFI_SIGNATURES[n]), p) for n, p in DEFI_BENEFICIARY_PATHS.items()}
# Calls outside the Stage 7 encoders that pay or credit an address: that address must be the signer or an allowlisted beneficiary.
_PAYMENT_SIGNATURES: Dict[str, Tuple[Tuple[int, ...], ...]] = {
    "transfer(address,uint256)": ((0,),),                         # ERC-20 transfer: the recipient
    "withdraw(uint256,address,address)": ((1,),),                 # ERC-4626 withdraw: the receiver (the owner's shares are burnt)
    "mint(uint256,address)": ((1,),),                             # ERC-4626 mint: the receiver of the shares
}
_BENEFICIARY_BY_SELECTOR.update({_selector(sig): (_abi_types(sig), p) for sig, p in _PAYMENT_SIGNATURES.items()})


def _word_address(data: bytes, start: int) -> str:
    from eth_utils import to_checksum_address
    word = data[start:start + 32]
    if len(word) != 32 or any(word[:12]):
        raise SignerRefusal("APPROVE_CALLDATA_MALFORMED")
    return to_checksum_address(word[12:])


@dataclass(frozen=True)
class EvmCallPolicy:
    """Per-signer S5 policy (fail closed, W62 B3 review). Layer 1: every call, decoded inner calls included, must be a listed
    (checksummed to, 8-hex selector) pair in allowed_calls ("" = no selector: a plain value transfer); the default is empty, so
    nothing is signed. allow_any_call=True skips layer 1 for benches and tests; it is never set by live wiring, and opaque wrappers
    stay refused under it. Layer 2, always: a non-zero approval needs an allowlisted spender and an amount at or below
    max_approval_amount; a beneficiary / recipient must be the signer or in beneficiaries; operator grants are refused."""
    allowed_calls: FrozenSet[Tuple[str, str]] = frozenset()
    approval_spenders: FrozenSet[str] = frozenset()
    max_approval_amount: int = DEFAULT_MAX_APPROVAL_AMOUNT
    beneficiaries: FrozenSet[str] = frozenset()
    allow_any_call: bool = False


def make_evm_call_policy(*, allowed_calls: Optional[Mapping[str, Iterable[str]]] = None, approval_spenders: Iterable[str] = (),
                         max_approval_amount: Any = DEFAULT_MAX_APPROVAL_AMOUNT, beneficiaries: Iterable[str] = (),
                         allow_any_call: bool = False) -> EvmCallPolicy:
    def addrs(xs: Iterable[str], name: str) -> FrozenSet[str]:
        if isinstance(xs, (str, bytes)):
            raise SignerConfigError("EVM_POLICY_INVALID", name)
        return frozenset(_address(x, name, allow_zero=False) for x in xs)
    if allow_any_call is not True and allow_any_call is not False:
        raise SignerConfigError("EVM_POLICY_INVALID", "allow_any_call must be True or False")
    if allow_any_call and allowed_calls is not None:
        raise SignerConfigError("EVM_POLICY_INVALID", "allow_any_call and allowed_calls are exclusive")
    calls: set = set()
    if allowed_calls is not None:
        if not isinstance(allowed_calls, Mapping):
            raise SignerConfigError("EVM_POLICY_INVALID", "allowed_calls")
        for to, sels in allowed_calls.items():
            if isinstance(sels, (str, bytes)):
                raise SignerConfigError("EVM_POLICY_INVALID", "allowed_calls selectors")
            for sel in sels:
                sel = sel.removeprefix("0x").lower() if isinstance(sel, str) else None
                if sel is None or not re.fullmatch(r"(?:[0-9a-f]{8})?", sel):
                    raise SignerConfigError("EVM_POLICY_INVALID", "allowed_calls selector")
                calls.add((_address(to, "allowed_calls", allow_zero=False), sel))
    cap = _int_strict(max_approval_amount, "max_approval_amount", 1, UNLIMITED_APPROVAL_THRESHOLD - 1)
    return EvmCallPolicy(frozenset(calls), addrs(approval_spenders, "approval_spenders"), cap, addrs(beneficiaries, "beneficiaries"),
                         allow_any_call)


STRICT_EVM_CALL_POLICY = EvmCallPolicy()          # nothing is allowlisted: every call is refused


def _check_recipient(who: Any, sender: Optional[str], policy: EvmCallPolicy, sel: str) -> None:
    who = _address(who, "beneficiary")
    if who != sender and who not in policy.beneficiaries:
        raise SignerRefusal("BENEFICIARY_NOT_SELF", f"selector 0x{sel}")


def check_calldata_not_forbidden(data: bytes, *, to: Optional[str] = None, sender: Optional[str] = None,
                                 policy: EvmCallPolicy = STRICT_EVM_CALL_POLICY, value: int = 0, _depth: int = 0) -> None:
    """S5 (see the module docstring), in order: layer 1, (to, selector) must be in policy.allowed_calls unless
    policy.allow_any_call; an opaque wrapper under allow_any_call is refused; a decoded wrapper (CALL_WRAPPERS) has every inner call
    checked by these same rules, against the inner target and value; then layer 2, the block-list: unlimited (>=
    UNLIMITED_APPROVAL_THRESHOLD) or above-cap approve / increaseAllowance / increaseApproval / Permit2 approve, a non-zero approval
    to a spender outside policy.approval_spenders, an (operator, true) grant (OPERATOR_BOOL_SELECTORS, Balancer
    setRelayerApproval), ERC-777 authorizeOperator, Maker hope, Aave approveDelegation, and a payment (Stage 7 DeFi call, ERC-4626
    withdraw / mint, ERC-20 transfer, or a value transfer with under 4 bytes of calldata) whose recipient is not the sender or in
    policy.beneficiaries. A revoke (0 / false) is allowed. An allowlisted OPAQUE wrapper's payload is not inspected: it signs
    anything inside it."""
    sel = data[:4].hex()
    if not policy.allow_any_call and (to, sel) not in policy.allowed_calls:
        raise SignerRefusal("EVM_CALL_NOT_ALLOWLISTED", f"selector 0x{sel}")
    if len(data) < 4:
        if value:                                   # a plain value transfer (or a fallback call): it pays `to`
            _check_recipient(to, sender, policy, sel)
        return
    if sel in CALL_WRAPPERS:
        if _depth >= CALL_WRAPPER_MAX_DEPTH:
            raise SignerRefusal("CALL_WRAPPER_TOO_DEEP")
        from eth_abi import decode
        types, arr, field, vfield = CALL_WRAPPERS[sel]
        try:
            items = decode(types, data[4:])[arr]
            inner = [(to, bytes(x), 0) if field is None else
                     (_address(x[0], "inner.to"), bytes(x[field]), 0 if vfield is None else int(x[vfield])) for x in items]
        except Exception as e:
            raise SignerRefusal("CALL_WRAPPER_MALFORMED", type(e).__name__) from None
        for inner_to, inner_data, inner_value in inner:
            check_calldata_not_forbidden(inner_data, to=inner_to, sender=sender, policy=policy, value=inner_value, _depth=_depth + 1)
        return
    if sel in OPAQUE_WRAPPER_SELECTORS and policy.allow_any_call:
        raise SignerRefusal("CALL_WRAPPER_REFUSED", f"selector 0x{sel} needs an exact allowed_calls entry")
    if sel in APPROVE_SELECTORS:
        off = 32 if sel == SEL_PERMIT2_APPROVE else 0
        if len(data) < 4 + 64 + 2 * off:
            raise SignerRefusal("APPROVE_CALLDATA_MALFORMED")
        spender = _word_address(data, 4 + off)
        amount = int.from_bytes(data[36 + off:68 + off], "big")
        if amount >= UNLIMITED_APPROVAL_THRESHOLD:
            raise SignerRefusal("UNLIMITED_APPROVAL_FORBIDDEN", f"selector 0x{sel}")
        if amount > policy.max_approval_amount:
            raise SignerRefusal("APPROVAL_ABOVE_CAP", f"selector 0x{sel}")
        if amount and spender not in policy.approval_spenders:
            raise SignerRefusal("APPROVAL_SPENDER_NOT_ALLOWED", f"selector 0x{sel}")
    elif sel in OPERATOR_BOOL_SELECTORS or sel == SEL_APPROVE_DELEGATION:
        if len(data) < 4 + 64:
            raise SignerRefusal("APPROVE_CALLDATA_MALFORMED")
        if int.from_bytes(data[36:68], "big") != 0:
            code = ("SET_APPROVAL_FOR_ALL_FORBIDDEN" if sel == SEL_SET_APPROVAL_FOR_ALL else
                    "CREDIT_DELEGATION_FORBIDDEN" if sel == SEL_APPROVE_DELEGATION else "OPERATOR_APPROVAL_FORBIDDEN")
            raise SignerRefusal(code, f"selector 0x{sel}")
    elif sel == SEL_BALANCER_SET_RELAYER_APPROVAL:
        if len(data) < 4 + 96:
            raise SignerRefusal("APPROVE_CALLDATA_MALFORMED")
        if int.from_bytes(data[68:100], "big") != 0:
            raise SignerRefusal("OPERATOR_APPROVAL_FORBIDDEN", f"selector 0x{sel}")
    elif sel in (SEL_AUTHORIZE_OPERATOR, SEL_MAKER_HOPE):
        raise SignerRefusal("OPERATOR_APPROVAL_FORBIDDEN", f"selector 0x{sel}")
    elif sel in _BENEFICIARY_BY_SELECTOR:
        from eth_abi import decode
        types, paths = _BENEFICIARY_BY_SELECTOR[sel]
        try:
            args = decode(types, data[4:])
        except Exception as e:
            raise SignerRefusal("DEFI_CALLDATA_MALFORMED", type(e).__name__) from None
        for path in paths:
            who = args
            for k in path:
                who = who[k]
            _check_recipient(who, sender, policy, sel)


@dataclass(frozen=True)
class SignedEvmTx:
    raw_tx: str          # 0x02... ready for a private relay bundle (onchain_relay_transports.validate_evm_raw_tx)
    tx_hash: str
    sender: str
    chain_id: int
    nonce: int

    def __repr__(self) -> str:
        return f"SignedEvmTx(chain_id={self.chain_id}, nonce={self.nonce}, sender={mask_address(self.sender)}, tx_hash={self.tx_hash})"


class EvmEip1559Signer(_NoCopy):
    """EIP-1559 (type 2) transaction signer pinned to ONE mainnet chain id. sign_transaction(tx) validates every field (integers only,
    maxFeePerGas >= maxPriorityFeePerGas > 0, 21000 <= gas <= EVM_MAX_GAS, value >= 0, nonce >= 0, a real `to`: no contract creation)
    and applies the S5 call policy before signing. It never broadcasts: the raw bytes go to a private relay bundle.

    Fail closed (W62 B3 review): allowed_calls ({to: [selector hex, "" for a plain value transfer]}) defaults to empty, so a signer
    built with no policy signs nothing. allow_any_call=True is the loud opt-out for benches and tests only; the block-list (S5 layer
    2) still applies under it and opaque wrappers stay refused. An exactly allowlisted opaque wrapper signs anything inside it."""

    def __init__(self, private_key: Union[str, bytes], chain_id: int, *, expected_address: Optional[str] = None,
                 max_fee_cap_wei: Optional[int] = None, allowed_calls: Optional[Mapping[str, Iterable[str]]] = None,
                 approval_spenders: Iterable[str] = (), max_approval_amount: Any = DEFAULT_MAX_APPROVAL_AMOUNT,
                 beneficiaries: Iterable[str] = (), allow_any_call: bool = False) -> None:
        if type(chain_id) is not int or chain_id not in MAINNET_EVM_CHAIN_IDS:
            raise SignerConfigError("EVM_CHAIN_NOT_MAINNET", str(chain_id)[:20])
        self.call_policy = make_evm_call_policy(allowed_calls=allowed_calls, approval_spenders=approval_spenders,
                                                max_approval_amount=max_approval_amount, beneficiaries=beneficiaries,
                                                allow_any_call=allow_any_call)
        self._acct = _load_eth_account(private_key)
        _check_expected(self._acct, expected_address)
        self.chain_id = chain_id
        self.max_fee_cap_wei = None if max_fee_cap_wei is None else _int_strict(max_fee_cap_wei, "max_fee_cap_wei", 1)
        self._sk = _signing_key(self._acct)           # built once (P4)

    @classmethod
    def from_env(cls, chain_id: int, env: Optional[Mapping[str, str]] = None, *, var: str = EVM_PRIVATE_KEY_ENV,
                 **kw: Any) -> "EvmEip1559Signer":
        return cls(_env_value(var, env), chain_id, **kw)

    @property
    def address(self) -> str:
        return self._acct.address

    def __repr__(self) -> str:
        mode = "ANY_CALL" if self.call_policy.allow_any_call else f"{len(self.call_policy.allowed_calls)} calls"
        return f"EvmEip1559Signer(address={mask_address(self.address)}, chain_id={self.chain_id}, policy={mode})"

    __str__ = __repr__

    def build_transaction(self, tx: Mapping[str, Any]) -> Dict[str, Any]:
        """The validated eth_account transaction dict (type 2). Raises SignerRefusal."""
        if not isinstance(tx, Mapping):
            raise SignerRefusal("EVM_TX_NOT_A_MAPPING")
        allowed = {"type", "chainId", "nonce", "to", "value", "data", "gas", "maxFeePerGas", "maxPriorityFeePerGas", "accessList", "from"}
        extra = set(tx) - allowed
        if extra:
            raise SignerRefusal("EVM_TX_FIELD_REFUSED", ",".join(sorted(str(k) for k in extra))[:80])
        if tx.get("type", 2) not in (2, "0x2", "0x02"):
            raise SignerRefusal("EVM_TX_TYPE_NOT_1559")
        chain_id = _int_strict(tx.get("chainId", self.chain_id), "chainId", 1, 2 ** 64)
        if chain_id != self.chain_id or chain_id not in MAINNET_EVM_CHAIN_IDS:
            raise SignerRefusal("EVM_CHAIN_MISMATCH", str(chain_id))
        if "from" in tx and _address(tx["from"], "from") != self.address:
            raise SignerRefusal("EVM_FROM_NOT_THIS_KEY")
        if tx.get("to") is None:
            raise SignerRefusal("EVM_CONTRACT_CREATION_REFUSED")
        to = _address(tx["to"], "to", allow_zero=False)
        nonce = _int_strict(tx.get("nonce"), "nonce", 0, 2 ** 64 - 2)
        gas = _int_strict(tx.get("gas"), "gas", EVM_MIN_GAS, EVM_MAX_GAS)
        max_fee = _int_strict(tx.get("maxFeePerGas"), "maxFeePerGas", 1)
        prio = _int_strict(tx.get("maxPriorityFeePerGas"), "maxPriorityFeePerGas", 1)
        if max_fee < prio:
            raise SignerRefusal("EVM_FEE_INVERTED", "maxFeePerGas must be >= maxPriorityFeePerGas")
        if self.max_fee_cap_wei is not None and max_fee > self.max_fee_cap_wei:
            raise SignerRefusal("EVM_MAX_FEE_ABOVE_CAP")
        value = _int_strict(tx.get("value", 0), "value", 0)
        data = _hex_bytes(tx.get("data"), "data", EVM_MAX_CALLDATA_BYTES)
        check_calldata_not_forbidden(data, to=to, sender=self.address, policy=self.call_policy, value=value)
        access = tx.get("accessList", ())
        if not isinstance(access, (list, tuple)):
            raise SignerRefusal("EVM_ACCESS_LIST_INVALID")
        access_list = []
        for entry in access:
            if not isinstance(entry, Mapping) or set(entry) != {"address", "storageKeys"} or not isinstance(entry["storageKeys"], (list, tuple)):
                raise SignerRefusal("EVM_ACCESS_LIST_INVALID")
            keys = []
            for k in entry["storageKeys"]:
                kb = _hex_bytes(k, "storageKey", 32)
                if len(kb) != 32:
                    raise SignerRefusal("EVM_ACCESS_LIST_INVALID")
                keys.append("0x" + kb.hex())
            access_list.append({"address": _address(entry["address"], "accessList.address"), "storageKeys": keys})
        return {"type": 2, "chainId": chain_id, "nonce": nonce, "to": to, "value": value, "data": "0x" + data.hex(), "gas": gas,
                "maxFeePerGas": max_fee, "maxPriorityFeePerGas": prio, "accessList": access_list}

    def sign_transaction(self, tx: Mapping[str, Any]) -> SignedEvmTx:
        from eth_hash.auto import keccak
        built = self.build_transaction(tx)
        failed = ""
        try:
            # EIP-1559 envelope, as eth_account serializes it: sign keccak(0x02 || rlp(fields)), then emit
            # 0x02 || rlp(fields + [yParity, r, s]) (integers minimal big-endian, zero as empty) and tx_hash = keccak(raw).
            fields: List[Any] = [
                _rlp_uint(built["chainId"]), _rlp_uint(built["nonce"]), _rlp_uint(built["maxPriorityFeePerGas"]),
                _rlp_uint(built["maxFeePerGas"]), _rlp_uint(built["gas"]), bytes.fromhex(built["to"][2:]), _rlp_uint(built["value"]),
                bytes.fromhex(built["data"][2:]),
                [[bytes.fromhex(e["address"][2:]), [bytes.fromhex(k[2:]) for k in e["storageKeys"]]] for e in built["accessList"]],
            ]
            y_parity, r, s = self._sk.sign(keccak(b"\x02" + _rlp(fields)))
            raw_b = b"\x02" + _rlp(fields + [_rlp_uint(y_parity), _rlp_uint(r), _rlp_uint(s)])
            tx_hash = keccak(raw_b)
        except Exception as e:
            failed = type(e).__name__
        if failed:                                    # raised outside the handler: no __context__ is kept (S1)
            raise SignerError("EVM_SIGN_FAILED", failed)
        raw = "0x" + raw_b.hex()
        if not raw.startswith("0x02"):
            raise SignerError("EVM_SIGNED_NOT_TYPE2")
        return SignedEvmTx(raw, "0x" + tx_hash.hex(), self.address, built["chainId"], built["nonce"])

    def sign_defi_call(self, action: str, *, to: str, nonce: int, gas: int, max_fee_per_gas: int, max_priority_fee_per_gas: int,
                       value: int = 0, **params: Any) -> SignedEvmTx:
        """encode_defi_calldata(action, **params) signed as one type 2 transaction to the protocol contract `to`."""
        return self.sign_transaction({"to": to, "nonce": nonce, "gas": gas, "maxFeePerGas": max_fee_per_gas,
                                      "maxPriorityFeePerGas": max_priority_fee_per_gas, "value": value,
                                      "data": encode_defi_calldata(action, **params)})

    def __call__(self, tx: Mapping[str, Any]) -> SignedEvmTx:
        return self.sign_transaction(tx)


def build_evm_eip1559_signer(chain_id: int, private_key: Optional[Union[str, bytes]] = None, *,
                             env: Optional[Mapping[str, str]] = None, **kw: Any) -> EvmEip1559Signer:
    return EvmEip1559Signer(private_key, chain_id, **kw) if private_key is not None else EvmEip1559Signer.from_env(chain_id, env, **kw)


# ================================================================================================ Signer 5: Coinbase CDP JWT
def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _load_cdp_key(secret: Union[str, bytes]) -> Tuple[Any, str]:
    """(private key, alg) from a CDP secret: an EC P-256 PEM (ES256), an Ed25519 PEM, or a base64 Ed25519 secret of 64 bytes (seed ||
    public key, as the CDP portal issues it) or 32 bytes (seed) -> EdDSA."""
    from cryptography.hazmat.primitives.asymmetric import ec, ed25519
    if isinstance(secret, (bytes, bytearray)):
        if not bytes(secret).isascii():           # never let a UnicodeDecodeError carry the secret
            raise SignerConfigError("CDP_SECRET_NOT_ASCII")
        text = bytes(secret).decode("ascii")
    else:
        text = secret
    if isinstance(text, str) and not text.isascii():
        raise SignerConfigError("CDP_SECRET_NOT_ASCII")
    if not isinstance(text, str) or not text.strip():
        raise SignerConfigError("CDP_SECRET_MISSING")
    text = text.strip().replace("\\n", "\n")
    if text.startswith("-----BEGIN"):
        key = _load_pem_private_key(text)
        if isinstance(key, ec.EllipticCurvePrivateKey):
            if not isinstance(key.curve, ec.SECP256R1):
                raise SignerConfigError("CDP_EC_CURVE_NOT_P256", key.curve.name)
            return key, "ES256"
        if isinstance(key, ed25519.Ed25519PrivateKey):
            return key, "EdDSA"
        raise SignerConfigError("CDP_KEY_TYPE_REFUSED", type(key).__name__)
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        raise SignerConfigError("CDP_SECRET_MALFORMED") from None
    if len(raw) == 64:
        key = ed25519.Ed25519PrivateKey.from_private_bytes(raw[:32])
        from cryptography.hazmat.primitives import serialization
        pub = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        if pub != raw[32:]:
            raise SignerConfigError("CDP_ED25519_PUBLIC_MISMATCH")
        return key, "EdDSA"
    if len(raw) == 32:
        return ed25519.Ed25519PrivateKey.from_private_bytes(raw), "EdDSA"
    raise SignerConfigError("CDP_SECRET_MALFORMED", f"{len(raw)} bytes")


class CoinbaseCdpJwtSigner(_NoCopy):
    """Coinbase Advanced Trade CDP API key JWTs (RFC 7519 / RFC 7515 compact JWS), ES256 or EdDSA by key type.
    rest_jwt(method, path, host="api.coinbase.com") -> token for "Authorization: Bearer <token>" (uri claim "METHOD host/path");
    ws_jwt() -> token for the WebSocket subscribe message (no uri claim). Lifetime <= 120 s, a fresh random nonce every token."""

    def __init__(self, key_name: str, private_key: Union[str, bytes], *, lifetime_s: int = COINBASE_MAX_LIFETIME_S,
                 clock_s: Optional[Callable[[], float]] = None, nonce_source: Optional[Callable[[], str]] = None) -> None:
        if not isinstance(key_name, str) or not key_name.strip() or len(key_name) > 256 or any(ord(c) < 33 or ord(c) > 126 for c in key_name):
            raise SignerConfigError("CDP_KEY_NAME_INVALID")
        if type(lifetime_s) is not int or not 1 <= lifetime_s <= COINBASE_MAX_LIFETIME_S:
            raise SignerConfigError("CDP_LIFETIME_INVALID", "1..120 s")
        self.key_name = key_name
        self._key, self.alg = _load_cdp_key(private_key)
        self.lifetime_s = lifetime_s
        self._clock = clock_s or time.time
        self._nonce = nonce_source or (lambda: _secrets.token_hex(16))

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None, *, name_var: str = COINBASE_KEY_NAME_ENV,
                 secret_var: str = COINBASE_SECRET_ENV, **kw: Any) -> "CoinbaseCdpJwtSigner":
        return cls(_env_value(name_var, env), _env_value(secret_var, env), **kw)

    def public_key(self) -> Any:
        return self._key.public_key()

    def __repr__(self) -> str:
        tail = self.key_name.rsplit("/", 1)[-1]
        return f"CoinbaseCdpJwtSigner(alg={self.alg}, key=...{tail[-4:]}, lifetime_s={self.lifetime_s})"

    __str__ = __repr__

    @staticmethod
    def _host_ok(host: Any, allowed: FrozenSet[str]) -> str:
        if not isinstance(host, str) or host.lower() != host or host not in allowed or any(m in host for m in _TESTNET_MARKERS):
            raise SignerRefusal("CDP_HOST_REFUSED", str(host)[:60])
        return host

    def _sign_jws(self, header: Dict[str, Any], claims: Dict[str, Any]) -> str:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
        signing_input = (b64url(json.dumps(header, separators=(",", ":")).encode()) + "." +
                         b64url(json.dumps(claims, separators=(",", ":")).encode())).encode("ascii")
        try:
            if self.alg == "ES256":
                r, s = decode_dss_signature(self._key.sign(signing_input, ec.ECDSA(hashes.SHA256())))
                sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")       # JWS ES256 is raw r || s, never DER (RFC 7518 3.4)
            else:
                sig = self._key.sign(signing_input)
        except Exception as e:
            raise SignerError("CDP_SIGN_FAILED", type(e).__name__) from None
        return signing_input.decode("ascii") + "." + b64url(sig)

    def _token(self, uri: Optional[str]) -> str:
        now = int(self._clock())
        nonce = self._nonce()
        if not isinstance(nonce, str) or not re.fullmatch(r"[0-9a-fA-F]{16,64}", nonce):
            raise SignerError("CDP_NONCE_INVALID")
        header = {"alg": self.alg, "kid": self.key_name, "nonce": nonce, "typ": "JWT"}
        claims: Dict[str, Any] = {"sub": self.key_name, "iss": "cdp", "nbf": now, "exp": now + self.lifetime_s}
        if uri is not None:
            claims["uri"] = uri
        return self._sign_jws(header, claims)

    def rest_jwt(self, method: str, path: str, host: str = COINBASE_REST_HOST) -> str:
        if not isinstance(method, str) or method.upper() not in _HTTP_METHODS:
            raise SignerRefusal("CDP_METHOD_INVALID")
        if not isinstance(path, str) or not _PATH_RE.fullmatch(path.split("?", 1)[0]) or len(path) > 2048:
            raise SignerRefusal("CDP_PATH_INVALID")
        return self._token(f"{method.upper()} {self._host_ok(host, COINBASE_REST_HOSTS)}{path.split('?', 1)[0]}")

    def ws_jwt(self) -> str:
        return self._token(None)

    def rest_headers(self, method: str, path: str, host: str = COINBASE_REST_HOST) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self.rest_jwt(method, path, host)}"}

    def __call__(self, method: str, path: str) -> str:
        return self.rest_jwt(method, path)


def build_coinbase_cdp_jwt_signer(key_name: Optional[str] = None, private_key: Optional[Union[str, bytes]] = None, *,
                                  env: Optional[Mapping[str, str]] = None, **kw: Any) -> CoinbaseCdpJwtSigner:
    if key_name is not None and private_key is not None:
        return CoinbaseCdpJwtSigner(key_name, private_key, **kw)
    return CoinbaseCdpJwtSigner.from_env(env, **kw)


def verify_jwt(token: str, public_key: Any) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """(header, claims) of a compact JWS signed by public_key (ES256 or EdDSA); raises SignerError when the signature does not verify."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    try:
        h64, c64, s64 = token.split(".")
        header, claims, sig = json.loads(b64url_decode(h64)), json.loads(b64url_decode(c64)), b64url_decode(s64)
        signing_input = f"{h64}.{c64}".encode("ascii")
        if header.get("alg") == "ES256":
            if len(sig) != 64:
                raise ValueError("ES256 signature length")
            public_key.verify(encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big")), signing_input,
                              ec.ECDSA(hashes.SHA256()))
        elif header.get("alg") == "EdDSA":
            public_key.verify(sig, signing_input)
        else:
            raise ValueError("alg")
    except Exception as e:
        raise SignerError("JWT_VERIFY_FAILED", type(e).__name__) from None
    return header, claims


__all__ = [
    "LIVE_ORDER_CAPABLE", "STRICT_MAINNET_ONLY", "MAINNET_EVM_CHAIN_IDS", "SignerError", "SignerRefusal", "SignerConfigError",
    "canonical_msgpack", "hl_action_hash", "hl_phantom_agent", "hl_l1_typed_data", "HyperliquidL1Signer", "build_hl_l1_signer",
    "recover_hl_l1_signer", "polymarket_typed_data", "polymarket_order_hash", "PolymarketEip712Signer", "build_polymarket_eip712_signer",
    "recover_polymarket_signer", "KalshiRsaPssSigner", "build_kalshi_rsa_pss_signer", "EvmEip1559Signer", "SignedEvmTx",
    "build_evm_eip1559_signer", "encode_defi_calldata", "check_calldata_not_forbidden", "DEFI_SELECTORS", "CoinbaseCdpJwtSigner",
    "build_coinbase_cdp_jwt_signer", "verify_jwt",
]

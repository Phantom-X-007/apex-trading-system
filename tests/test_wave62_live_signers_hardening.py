"""W62 B3 / B5 / B6 regressions for apex.live.live_signers (Lane B): the S5 approval / beneficiary / wrapper policy and the HL vault wiring.

Every test here fails on origin @ f5701cf5: approve(spender, 2**128 - 1), approveDelegation(MAX), multicall([approve MAX]) and an
Aave supply on behalf of a stranger were all signed, and an HL signer built with a vault signed for that vault while the transport
posted vaultAddress null. Throwaway keys only.
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any, Dict, List

import pytest
from eth_abi import encode
from eth_account import Account
from eth_utils import keccak

from apex.live import live_signers as L
from apex.live.hl_universal_transport import HLMarket, HLUniversalTransport

KEY_A = "0x" + "11" * 32
KEY_B = "0x" + "22" * 32
ADDR_A = Account.from_key(KEY_A).address
ADDR_B = Account.from_key(KEY_B).address
USDC = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
POOL = "0x87870Bca3F3fD6335C3F4ce8392D69350B4fA4E2"
MC3 = "0xcA11bde05977b3631167028862bE2a173976CA11"
STRANGER = "0x" + "5a" * 20


def _tx(**kw: Any) -> Dict[str, Any]:
    t = {"to": POOL, "nonce": 7, "gas": 300_000, "maxFeePerGas": 40 * 10 ** 9, "maxPriorityFeePerGas": 2 * 10 ** 9, "value": 0,
         "data": "0x"}
    t.update(kw)
    return t


def _call(sig: str, types: List[str], args: List[Any]) -> bytes:
    return keccak(text=sig)[:4] + encode(types, args)


def approve(spender: str, amount: int) -> bytes:
    return _call("approve(address,uint256)", ["address", "uint256"], [spender, amount])


def multicall(calls: List[bytes]) -> bytes:
    return _call("multicall(bytes[])", ["bytes[]"], [calls])


def aggregate3(calls: List[tuple]) -> bytes:
    return _call("aggregate3((address,bool,bytes)[])", ["(address,bool,bytes)[]"], [[(to, True, d) for to, d in calls]])


def _hex(b: bytes) -> str:
    return "0x" + b.hex()


def _ok(signer: L.EvmEip1559Signer, **kw: Any) -> None:
    assert signer.sign_transaction(_tx(**kw)).raw_tx.startswith("0x02")


def _refused(signer: L.EvmEip1559Signer, code: str, **kw: Any) -> None:
    with pytest.raises(L.SignerRefusal, match=code):
        signer.sign_transaction(_tx(**kw))


# ------------------------------------------------------------------------------------------------ B3 approvals
def test_selectors_are_the_real_ones() -> None:
    assert keccak(text="approveDelegation(address,uint256)")[:4].hex() == L.SEL_APPROVE_DELEGATION == "c04a8a10"
    assert keccak(text="authorizeOperator(address)")[:4].hex() == L.SEL_AUTHORIZE_OPERATOR
    assert {"ac9650d8", "5ae401dc", "252dba42", "82ad56cb", "174dea71"} <= set(L.CALL_WRAPPERS)
    assert {"8d80ff0a", "3593564c"} <= L.OPAQUE_WRAPPER_SELECTORS          # Safe multiSend, Universal Router execute


def test_just_below_threshold_approval_is_refused_by_the_absolute_cap() -> None:
    signer = L.EvmEip1559Signer(KEY_A, 1, approval_spenders=[POOL])
    _refused(signer, "APPROVAL_ABOVE_CAP", to=USDC, data=_hex(approve(POOL, 2 ** 128 - 1)))       # signed on f5701cf5
    _refused(signer, "APPROVAL_ABOVE_CAP", to=USDC, data=_hex(approve(POOL, L.DEFAULT_MAX_APPROVAL_AMOUNT + 1)))
    _ok(signer, to=USDC, data=_hex(approve(POOL, L.DEFAULT_MAX_APPROVAL_AMOUNT)))
    inc = _call("increaseAllowance(address,uint256)", ["address", "uint256"], [POOL, 2 ** 127])
    _refused(signer, "APPROVAL_ABOVE_CAP", to=USDC, data=_hex(inc))
    p2 = _call("approve(address,address,uint160,uint48)", ["address", "address", "uint160", "uint48"], [USDC, POOL, 2 ** 100, 1])
    _refused(signer, "APPROVAL_ABOVE_CAP", to=USDC, data=_hex(p2))
    tight = L.EvmEip1559Signer(KEY_A, 1, approval_spenders=[POOL], max_approval_amount=Decimal("5000000"))
    _ok(tight, to=USDC, data=_hex(approve(POOL, 5_000_000)))
    _refused(tight, "APPROVAL_ABOVE_CAP", to=USDC, data=_hex(approve(POOL, 5_000_001)))
    for bad in (0, 1.5, Decimal("1.5"), True, 2 ** 128, -1, "lots"):
        with pytest.raises(L.SignerRefusal):
            L.EvmEip1559Signer(KEY_A, 1, max_approval_amount=bad)


def test_approval_spender_allowlist() -> None:
    signer = L.EvmEip1559Signer(KEY_A, 1, approval_spenders=[POOL])
    _refused(signer, "APPROVAL_SPENDER_NOT_ALLOWED", to=USDC, data=_hex(approve(STRANGER, 1)))
    _refused(L.EvmEip1559Signer(KEY_A, 1), "APPROVAL_SPENDER_NOT_ALLOWED", to=USDC, data=_hex(approve(POOL, 1)))   # default: none
    _ok(signer, to=USDC, data=_hex(approve(STRANGER, 0)))                                       # a revoke is always fine
    p2 = _call("approve(address,address,uint160,uint48)", ["address", "address", "uint160", "uint48"], [USDC, STRANGER, 10, 1])
    _refused(signer, "APPROVAL_SPENDER_NOT_ALLOWED", to=USDC, data=_hex(p2))
    dirty = bytearray(approve(POOL, 1))
    dirty[4] = 1                                                                                # high bytes of the address word
    _refused(signer, "APPROVE_CALLDATA_MALFORMED", to=USDC, data=_hex(bytes(dirty)))


def test_credit_delegation_and_operator_approvals_are_refused() -> None:
    signer = L.EvmEip1559Signer(KEY_A, 1, approval_spenders=[POOL, STRANGER])
    deleg = lambda amt: _call("approveDelegation(address,uint256)", ["address", "uint256"], [STRANGER, amt])
    _refused(signer, "CREDIT_DELEGATION_FORBIDDEN", to=USDC, data=_hex(deleg(L.MAX_UINT256)))  # signed on f5701cf5
    _refused(signer, "CREDIT_DELEGATION_FORBIDDEN", to=USDC, data=_hex(deleg(1)))
    _ok(signer, to=USDC, data=_hex(deleg(0)))
    _refused(signer, "OPERATOR_APPROVAL_FORBIDDEN", to=USDC,
             data=_hex(_call("authorizeOperator(address)", ["address"], [STRANGER])))


# ------------------------------------------------------------------------------------------------ B3 wrappers
def test_wrapped_approvals_are_decoded_and_refused() -> None:
    signer = L.EvmEip1559Signer(KEY_A, 1, approval_spenders=[POOL])
    _refused(signer, "UNLIMITED_APPROVAL_FORBIDDEN", to=USDC, data=_hex(multicall([approve(POOL, L.MAX_UINT256)])))  # f5701cf5 signed
    _refused(signer, "APPROVAL_SPENDER_NOT_ALLOWED", to=USDC, data=_hex(multicall([b"", approve(STRANGER, 5)])))
    deadline_mc = _call("multicall(uint256,bytes[])", ["uint256", "bytes[]"], [2 ** 40, [approve(POOL, 2 ** 128 - 1)]])
    _refused(signer, "APPROVAL_ABOVE_CAP", to=USDC, data=_hex(deadline_mc))
    _refused(signer, "UNLIMITED_APPROVAL_FORBIDDEN", to=MC3, data=_hex(aggregate3([(USDC, approve(POOL, L.MAX_UINT256))])))
    agg = _call("aggregate((address,bytes)[])", ["(address,bytes)[]"], [[(USDC, b""), (USDC, approve(STRANGER, 1))]])
    _refused(signer, "APPROVAL_SPENDER_NOT_ALLOWED", to=MC3, data=_hex(agg))
    nested = aggregate3([(USDC, multicall([multicall([approve(POOL, L.MAX_UINT256)])]))])
    _refused(signer, "UNLIMITED_APPROVAL_FORBIDDEN", to=MC3, data=_hex(nested))
    deleg = _call("approveDelegation(address,uint256)", ["address", "uint256"], [STRANGER, L.MAX_UINT256])
    _refused(signer, "CREDIT_DELEGATION_FORBIDDEN", to=MC3, data=_hex(aggregate3([(USDC, deleg)])))
    deep = approve(POOL, 1)
    for _ in range(L.CALL_WRAPPER_MAX_DEPTH + 1):
        deep = multicall([deep])
    _refused(signer, "CALL_WRAPPER_TOO_DEEP", to=USDC, data=_hex(deep))
    _refused(signer, "CALL_WRAPPER_MALFORMED", to=USDC, data=_hex(multicall([b"x"])[:40]))
    _ok(signer, to=USDC, data=_hex(multicall([approve(POOL, 5), approve(STRANGER, 0)])))
    _ok(signer, to=MC3, data=_hex(aggregate3([(USDC, approve(POOL, 5))])))


def test_opaque_wrappers_need_an_explicit_allowlist() -> None:
    multisend = _call("multiSend(bytes)", ["bytes"], [b"\x00" + bytes(20) + bytes(64)])
    _refused(L.EvmEip1559Signer(KEY_A, 1), "CALL_WRAPPER_REFUSED", to=MC3, data=_hex(multisend))
    ur = _call("execute(bytes,bytes[],uint256)", ["bytes", "bytes[]", "uint256"], [b"\x0a", [b""], 1])
    _refused(L.EvmEip1559Signer(KEY_A, 1), "CALL_WRAPPER_REFUSED", to=MC3, data=_hex(ur))
    listed = L.EvmEip1559Signer(KEY_A, 1, allowed_calls={MC3: ["0x" + multisend[:4].hex()]})
    _ok(listed, to=MC3, data=_hex(multisend))


def test_allowed_calls_cover_outer_and_inner_calls() -> None:
    sel_approve, sel_agg3 = L.SEL_APPROVE, aggregate3([])[:4].hex()
    signer = L.EvmEip1559Signer(KEY_A, 1, approval_spenders=[POOL], allowed_calls={USDC: [sel_approve, ""], MC3: [sel_agg3]})
    _ok(signer, to=USDC, data=_hex(approve(POOL, 5)))
    _ok(signer, to=USDC, data="0x", value=1)
    _refused(signer, "EVM_CALL_NOT_ALLOWLISTED", to=POOL, data=_hex(approve(POOL, 5)))
    _refused(signer, "EVM_CALL_NOT_ALLOWLISTED", to=USDC, data="0xdeadbeef")
    _refused(signer, "EVM_CALL_NOT_ALLOWLISTED", to=POOL, data="0x", value=1)
    _ok(signer, to=MC3, data=_hex(aggregate3([(USDC, approve(POOL, 5))])))
    _refused(signer, "EVM_CALL_NOT_ALLOWLISTED", to=MC3, data=_hex(aggregate3([(POOL, approve(POOL, 5))])))
    for bad in ({USDC: "095ea7b3"}, {USDC: ["095ea7"]}, {USDC: [1]}, [(USDC, "095ea7b3")]):
        with pytest.raises(L.SignerError):
            L.EvmEip1559Signer(KEY_A, 1, allowed_calls=bad)


# ------------------------------------------------------------------------------------------------ DeFi beneficiary guard
def test_aave_supply_on_behalf_of_a_stranger_is_refused() -> None:
    signer = L.EvmEip1559Signer(KEY_A, 1)
    gas = dict(to=POOL, nonce=0, gas=300_000, max_fee_per_gas=10 ** 9, max_priority_fee_per_gas=10 ** 8)
    with pytest.raises(L.SignerRefusal, match="BENEFICIARY_NOT_SELF"):                         # signed on f5701cf5
        signer.sign_defi_call("aave_v3_supply", asset=USDC, amount=10 ** 6, on_behalf_of=STRANGER, **gas)
    assert signer.sign_defi_call("aave_v3_supply", asset=USDC, amount=10 ** 6, on_behalf_of=ADDR_A, **gas).sender == ADDR_A
    raw = L.aave_v3_supply(USDC, 10 ** 6, STRANGER)
    _refused(signer, "BENEFICIARY_NOT_SELF", to=POOL, data=raw)                                 # the raw path, too
    _refused(signer, "BENEFICIARY_NOT_SELF", to=MC3, data=_hex(aggregate3([(POOL, bytes.fromhex(raw[2:]))])))
    for action, params in (("aave_v3_withdraw", dict(asset=USDC, amount=1, to=STRANGER)),
                           ("aave_v3_repay", dict(asset=USDC, amount=1, on_behalf_of=STRANGER)),
                           ("erc4626_deposit", dict(assets=1, receiver=STRANGER)),
                           ("erc4626_redeem", dict(shares=1, receiver=STRANGER, owner=ADDR_A)),
                           ("univ3_collect", dict(token_id=1, recipient=STRANGER)),
                           ("univ3_mint", dict(token0=USDC.lower().replace("a0b8", "00b8"), token1=USDC, fee=500, tick_lower=-10,
                                               tick_upper=10, amount0_desired=1, amount1_desired=1, amount0_min=0, amount1_min=0,
                                               recipient=STRANGER, deadline=1))):
        _refused(signer, "BENEFICIARY_NOT_SELF", to=POOL, data=L.encode_defi_calldata(action, **params))
    allowed = L.EvmEip1559Signer(KEY_A, 1, beneficiaries=[STRANGER])
    assert allowed.sign_defi_call("aave_v3_supply", asset=USDC, amount=10 ** 6, on_behalf_of=STRANGER, **gas).sender == ADDR_A
    _refused(signer, "DEFI_CALLDATA_MALFORMED", to=POOL, data=raw[:40])


# ------------------------------------------------------------------------------------------------ B6 HL vault wiring
VAULT = "0x" + "ab" * 20


def _transport(signer: Any, posted: List[Dict[str, Any]], **kw: Any) -> HLUniversalTransport:
    def http_post(url: str, headers: Any, body: str) -> Any:
        posted.append(json.loads(body))
        return 200, json.dumps({"status": "ok", "response": {"type": "order", "data": {"statuses": [{"resting": {"oid": 7}}]}}})
    return HLUniversalTransport([HLMarket("BTC", 0, 5)], sign_action=signer, http_post=http_post, allow_network=True, armed=True,
                                **kw)


def _submit(tr: HLUniversalTransport) -> None:
    tr.submit({"venue": "hyperliquid", "symbol": "BTC", "side": "buy", "qty": Decimal("0.001"), "price": Decimal("97000"),
               "cloid": "0x" + "cd" * 16, "kind": "order", "tif": "Alo"})


def test_hl_vault_signer_needs_explicit_wiring() -> None:
    with pytest.raises(L.SignerConfigError, match="HL_VAULT_NOT_WIRED"):                       # built fine on f5701cf5
        L.HyperliquidL1Signer(KEY_A, vault_address=VAULT)
    with pytest.raises(L.SignerConfigError, match="HL_VAULT_NOT_WIRED"):
        L.HyperliquidL1Signer(KEY_A, vault_address=VAULT, vault_wired=1)
    signer = L.HyperliquidL1Signer(KEY_A, vault_address=VAULT, vault_wired=True)
    for sign in (signer, signer.__call__, signer.sign_l1_action):                              # transport posted null: rejected
        with pytest.raises(ValueError, match="different vault"):
            _transport(sign, [], user_address=VAULT)
    with pytest.raises(ValueError, match="different vault"):
        _transport(L.HyperliquidL1Signer(KEY_A), [], user_address=VAULT, vault_address=VAULT)
    with pytest.raises(ValueError, match="equal user_address"):
        _transport(signer, [], user_address=ADDR_A, vault_address=VAULT)


def test_hl_vault_wired_on_both_sides_posts_the_signed_vault() -> None:
    posted: List[Dict[str, Any]] = []
    signer = L.HyperliquidL1Signer(KEY_A, vault_address=VAULT, vault_wired=True)
    _submit(_transport(signer, posted, user_address=VAULT, vault_address=VAULT.upper().replace("0X", "0x")))
    body = posted[-1]
    assert body["vaultAddress"] == VAULT
    assert L.recover_hl_l1_signer(body["action"], body["nonce"], body["signature"], vault_address=body["vaultAddress"]) == ADDR_A
    plain: List[Dict[str, Any]] = []
    _submit(_transport(L.HyperliquidL1Signer(KEY_A), plain, user_address=ADDR_A))
    assert plain[-1]["vaultAddress"] is None
    assert L.recover_hl_l1_signer(plain[-1]["action"], plain[-1]["nonce"], plain[-1]["signature"]) == ADDR_A


# ------------------------------------------------------------------------------------------------ B5 key-file checks
def _st(mode: int, uid: int = 1000) -> Any:
    import os
    return os.stat_result((mode, 1, 1, 1, uid, uid, 100, 0, 0, 0))


def test_key_file_stat_rule() -> None:
    import stat
    reg = stat.S_IFREG
    L.check_key_file_stat(_st(reg | 0o600), posix=True, uid=1000)
    L.check_key_file_stat(_st(reg | 0o400), posix=True, uid=1000)
    for st, code in ((_st(stat.S_IFLNK | 0o777), "KEY_FILE_SYMLINK_REFUSED"), (_st(stat.S_IFDIR | 0o700), "KEY_FILE_NOT_REGULAR"),
                     (_st(reg | 0o640), "KEY_FILE_MODE_TOO_OPEN"), (_st(reg | 0o604), "KEY_FILE_MODE_TOO_OPEN"),
                     (_st(reg | 0o600, uid=0), "KEY_FILE_OWNER_MISMATCH")):
        with pytest.raises(L.SignerConfigError, match=code):
            L.check_key_file_stat(st, posix=True, uid=1000)
    L.check_key_file_stat(_st(reg | 0o666, uid=0), posix=False)                  # Windows: no POSIX owner / mode bits to check
    with pytest.raises(L.SignerConfigError, match="KEY_FILE_SYMLINK_REFUSED"):
        L.check_key_file_stat(_st(stat.S_IFLNK | 0o777), posix=False)


def test_read_key_file_refuses_symlinks_and_reads_regular_files(tmp_path: Any) -> None:
    import os
    key = tmp_path / "k.pem"
    key.write_bytes(b"-----BEGIN PRIVATE KEY-----\n")
    if os.name == "posix":
        os.chmod(key, 0o600)
    assert L._read_key_file(key).startswith(b"-----BEGIN")
    with pytest.raises(L.SignerConfigError, match="KEY_FILE_NOT_REGULAR"):
        L._read_key_file(tmp_path)
    link = tmp_path / "link.pem"
    try:
        os.symlink(key, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks need privileges on this host")
    with pytest.raises(L.SignerConfigError, match="KEY_FILE_SYMLINK_REFUSED"):
        L._read_key_file(link)
    if os.name == "posix":
        os.chmod(key, 0o644)
        with pytest.raises(L.SignerConfigError, match="KEY_FILE_MODE_TOO_OPEN"):
            L._read_key_file(key)

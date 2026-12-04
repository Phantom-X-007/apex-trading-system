"""W62 B3 / B5 / B6 regressions for apex.live.live_signers (Lane B): the S5 approval / beneficiary / wrapper policy and the HL vault wiring.

Every test here fails on origin @ f5701cf5: approve(spender, 2**128 - 1), approveDelegation(MAX), multicall([approve MAX]) and an
Aave supply on behalf of a stranger were all signed, and an HL signer built with a vault signed for that vault while the transport
posted vaultAddress null. The "review" tests below fail on d47118c9 (the PR #574 head the Opus review probed): a default
EvmEip1559Signer(KEY, 1) signed increaseApproval(stranger, MAX), Compound III allow / Morpho setAuthorization / ERC-6909 setOperator /
Balancer setRelayerApproval grants, Maker hope, BoringBatchable / Bundler3 / 4337 batches around approve(MAX), payments to a
stranger (ERC-4626 withdraw / mint receiver, ERC-20 transfer, plain ETH), and a vault-bound HL signer wrapped in a lambda or
functools.partial wrapped into a transport that posted vaultAddress null. Throwaway keys only.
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


def _any(**kw: Any) -> L.EvmEip1559Signer:
    """A signer with S5 layer 1 skipped (allow_any_call, benches / tests only): exercises the block-list on its own."""
    return L.EvmEip1559Signer(KEY_A, 1, allow_any_call=True, **kw)


# ------------------------------------------------------------------------------------------------ B3 approvals
def test_selectors_are_the_real_ones() -> None:
    assert keccak(text="approveDelegation(address,uint256)")[:4].hex() == L.SEL_APPROVE_DELEGATION == "c04a8a10"
    assert keccak(text="authorizeOperator(address)")[:4].hex() == L.SEL_AUTHORIZE_OPERATOR
    assert {"ac9650d8", "5ae401dc", "252dba42", "82ad56cb", "174dea71"} <= set(L.CALL_WRAPPERS)
    assert {"8d80ff0a", "3593564c"} <= L.OPAQUE_WRAPPER_SELECTORS          # Safe multiSend, Universal Router execute
    assert {"d2423b51", "34fcd5be"} <= set(L.CALL_WRAPPERS)                 # BoringBatchable batch, 4337 executeBatch(Call[])
    assert "374f435d" in L.OPAQUE_WRAPPER_SELECTORS                         # Morpho Bundler3 multicall(Call[])
    for sig, sel in (("increaseApproval(address,uint256)", L.SEL_INCREASE_APPROVAL), ("allow(address,bool)", L.SEL_COMET_ALLOW),
                     ("setAuthorization(address,bool)", L.SEL_MORPHO_SET_AUTHORIZATION),
                     ("setOperator(address,bool)", L.SEL_ERC6909_SET_OPERATOR),
                     ("setRelayerApproval(address,address,bool)", L.SEL_BALANCER_SET_RELAYER_APPROVAL),
                     ("hope(address)", L.SEL_MAKER_HOPE), ("transfer(address,uint256)", L.SEL_ERC20_TRANSFER),
                     ("withdraw(uint256,address,address)", L.SEL_ERC4626_WITHDRAW), ("mint(uint256,address)", L.SEL_ERC4626_MINT)):
        assert keccak(text=sig)[:4].hex() == sel
    assert (L.SEL_INCREASE_APPROVAL, L.SEL_COMET_ALLOW, L.SEL_MORPHO_SET_AUTHORIZATION, L.SEL_ERC6909_SET_OPERATOR,
            L.SEL_BALANCER_SET_RELAYER_APPROVAL, L.SEL_MAKER_HOPE) == ("d73dd623", "110496e5", "eecea000", "558a7297", "fa6e671d",
                                                                      "a3b22fc4")


def test_just_below_threshold_approval_is_refused_by_the_absolute_cap() -> None:
    signer = _any(approval_spenders=[POOL])
    _refused(signer, "APPROVAL_ABOVE_CAP", to=USDC, data=_hex(approve(POOL, 2 ** 128 - 1)))       # signed on f5701cf5
    _refused(signer, "APPROVAL_ABOVE_CAP", to=USDC, data=_hex(approve(POOL, L.DEFAULT_MAX_APPROVAL_AMOUNT + 1)))
    _ok(signer, to=USDC, data=_hex(approve(POOL, L.DEFAULT_MAX_APPROVAL_AMOUNT)))
    inc = _call("increaseAllowance(address,uint256)", ["address", "uint256"], [POOL, 2 ** 127])
    _refused(signer, "APPROVAL_ABOVE_CAP", to=USDC, data=_hex(inc))
    p2 = _call("approve(address,address,uint160,uint48)", ["address", "address", "uint160", "uint48"], [USDC, POOL, 2 ** 100, 1])
    _refused(signer, "APPROVAL_ABOVE_CAP", to=USDC, data=_hex(p2))
    tight = _any(approval_spenders=[POOL], max_approval_amount=Decimal("5000000"))
    _ok(tight, to=USDC, data=_hex(approve(POOL, 5_000_000)))
    _refused(tight, "APPROVAL_ABOVE_CAP", to=USDC, data=_hex(approve(POOL, 5_000_001)))
    for bad in (0, 1.5, Decimal("1.5"), True, 2 ** 128, -1, "lots"):
        with pytest.raises(L.SignerRefusal):
            L.EvmEip1559Signer(KEY_A, 1, max_approval_amount=bad)


def test_approval_spender_allowlist() -> None:
    signer = _any(approval_spenders=[POOL])
    _refused(signer, "APPROVAL_SPENDER_NOT_ALLOWED", to=USDC, data=_hex(approve(STRANGER, 1)))
    _refused(_any(), "APPROVAL_SPENDER_NOT_ALLOWED", to=USDC, data=_hex(approve(POOL, 1)))   # default: none
    _ok(signer, to=USDC, data=_hex(approve(STRANGER, 0)))                                       # a revoke is always fine
    p2 = _call("approve(address,address,uint160,uint48)", ["address", "address", "uint160", "uint48"], [USDC, STRANGER, 10, 1])
    _refused(signer, "APPROVAL_SPENDER_NOT_ALLOWED", to=USDC, data=_hex(p2))
    dirty = bytearray(approve(POOL, 1))
    dirty[4] = 1                                                                                # high bytes of the address word
    _refused(signer, "APPROVE_CALLDATA_MALFORMED", to=USDC, data=_hex(bytes(dirty)))


def test_credit_delegation_and_operator_approvals_are_refused() -> None:
    signer = _any(approval_spenders=[POOL, STRANGER])
    deleg = lambda amt: _call("approveDelegation(address,uint256)", ["address", "uint256"], [STRANGER, amt])
    _refused(signer, "CREDIT_DELEGATION_FORBIDDEN", to=USDC, data=_hex(deleg(L.MAX_UINT256)))  # signed on f5701cf5
    _refused(signer, "CREDIT_DELEGATION_FORBIDDEN", to=USDC, data=_hex(deleg(1)))
    _ok(signer, to=USDC, data=_hex(deleg(0)))
    _refused(signer, "OPERATOR_APPROVAL_FORBIDDEN", to=USDC,
             data=_hex(_call("authorizeOperator(address)", ["address"], [STRANGER])))


# ------------------------------------------------------------------------------------------------ B3 wrappers
def test_wrapped_approvals_are_decoded_and_refused() -> None:
    signer = _any(approval_spenders=[POOL])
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
    _refused(_any(), "CALL_WRAPPER_REFUSED", to=MC3, data=_hex(multisend))
    ur = _call("execute(bytes,bytes[],uint256)", ["bytes", "bytes[]", "uint256"], [b"\x0a", [b""], 1])
    _refused(_any(), "CALL_WRAPPER_REFUSED", to=MC3, data=_hex(ur))
    listed = L.EvmEip1559Signer(KEY_A, 1, allowed_calls={MC3: ["0x" + multisend[:4].hex()]})
    _ok(listed, to=MC3, data=_hex(multisend))


def test_allowed_calls_cover_outer_and_inner_calls() -> None:
    sel_approve, sel_agg3 = L.SEL_APPROVE, aggregate3([])[:4].hex()
    signer = L.EvmEip1559Signer(KEY_A, 1, approval_spenders=[POOL], allowed_calls={USDC: [sel_approve, ""], MC3: [sel_agg3]},
                                beneficiaries=[USDC])
    _ok(signer, to=USDC, data=_hex(approve(POOL, 5)))
    _ok(signer, to=USDC, data="0x", value=1)                                                   # listed AND a listed beneficiary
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
    signer = _any()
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
    allowed = _any(beneficiaries=[STRANGER])
    assert allowed.sign_defi_call("aave_v3_supply", asset=USDC, amount=10 ** 6, on_behalf_of=STRANGER, **gas).sender == ADDR_A
    _refused(signer, "DEFI_CALLDATA_MALFORMED", to=POOL, data=raw[:40])


# ------------------------------------------------------------------------------------------------ review P1-1: fail closed
MAX = L.MAX_UINT256
VAULT4626 = "0x" + "46" * 20


def _batch(calls: List[bytes]) -> bytes:
    return _call("batch(bytes[],bool)", ["bytes[]", "bool"], [calls, True])


def _bundler3(calls: List[tuple]) -> bytes:
    return _call("multicall((address,bytes,uint256,bool,bytes32)[])", ["(address,bytes,uint256,bool,bytes32)[]"],
                 [[(to, d, v, False, b"\x00" * 32) for to, d, v in calls]])


def _exec_batch(calls: List[tuple]) -> bytes:
    return _call("executeBatch((address,uint256,bytes)[])", ["(address,uint256,bytes)[]"], [[(to, v, d) for to, d, v in calls]])


# (name, tx kwargs, block-list code under allow_any_call / an exact (to, selector) listing). Each was SIGNED by the default
# EvmEip1559Signer(KEY_A, 1) on d47118c9.
REVIEW_BYPASSES = [
    ("increaseApproval(stranger, MAX)",
     dict(to=USDC, data=_hex(_call("increaseApproval(address,uint256)", ["address", "uint256"], [STRANGER, MAX]))),
     "UNLIMITED_APPROVAL_FORBIDDEN"),
    ("increaseApproval(stranger, 5)",
     dict(to=USDC, data=_hex(_call("increaseApproval(address,uint256)", ["address", "uint256"], [STRANGER, 5]))),
     "APPROVAL_SPENDER_NOT_ALLOWED"),
    ("Compound III allow(stranger, true)",
     dict(to=POOL, data=_hex(_call("allow(address,bool)", ["address", "bool"], [STRANGER, True]))), "OPERATOR_APPROVAL_FORBIDDEN"),
    ("Morpho setAuthorization(stranger, true)",
     dict(to=POOL, data=_hex(_call("setAuthorization(address,bool)", ["address", "bool"], [STRANGER, True]))),
     "OPERATOR_APPROVAL_FORBIDDEN"),
    ("ERC-6909 setOperator(stranger, true)",
     dict(to=POOL, data=_hex(_call("setOperator(address,bool)", ["address", "bool"], [STRANGER, True]))),
     "OPERATOR_APPROVAL_FORBIDDEN"),
    ("Balancer setRelayerApproval(self, stranger, true)",
     dict(to=POOL, data=_hex(_call("setRelayerApproval(address,address,bool)", ["address", "address", "bool"],
                                   [ADDR_A, STRANGER, True]))), "OPERATOR_APPROVAL_FORBIDDEN"),
    ("Maker hope(stranger)", dict(to=POOL, data=_hex(_call("hope(address)", ["address"], [STRANGER]))), "OPERATOR_APPROVAL_FORBIDDEN"),
    ("BoringBatchable batch([approve MAX])", dict(to=USDC, data=_hex(_batch([approve(STRANGER, MAX)]))),
     "UNLIMITED_APPROVAL_FORBIDDEN"),
    ("Morpho Bundler3 multicall([approve MAX])", dict(to=MC3, data=_hex(_bundler3([(USDC, approve(STRANGER, MAX), 0)]))),
     "CALL_WRAPPER_REFUSED"),
    ("4337 executeBatch([approve MAX])", dict(to=MC3, data=_hex(_exec_batch([(USDC, approve(STRANGER, MAX), 0)]))),
     "UNLIMITED_APPROVAL_FORBIDDEN"),
    ("4337 executeBatch([1 ETH to stranger])", dict(to=MC3, data=_hex(_exec_batch([(STRANGER, b"", 10 ** 18)]))),
     "BENEFICIARY_NOT_SELF"),
    ("aggregate3Value([1 ETH to stranger])",
     dict(to=MC3, data=_hex(_call("aggregate3Value((address,bool,uint256,bytes)[])", ["(address,bool,uint256,bytes)[]"],
                                  [[(STRANGER, False, 10 ** 18, b"")]])), value=10 ** 18), "BENEFICIARY_NOT_SELF"),
    ("ERC-4626 withdraw(assets, receiver=stranger, owner=self)",
     dict(to=VAULT4626, data=_hex(_call("withdraw(uint256,address,address)", ["uint256", "address", "address"],
                                        [10 ** 6, STRANGER, ADDR_A]))), "BENEFICIARY_NOT_SELF"),
    ("ERC-4626 mint(shares, receiver=stranger)",
     dict(to=VAULT4626, data=_hex(_call("mint(uint256,address)", ["uint256", "address"], [1, STRANGER]))), "BENEFICIARY_NOT_SELF"),
    ("ERC-20 transfer(stranger, 1e30)",
     dict(to=USDC, data=_hex(_call("transfer(address,uint256)", ["address", "uint256"], [STRANGER, 10 ** 30]))),
     "BENEFICIARY_NOT_SELF"),
    ("plain 1 ETH to stranger", dict(to=STRANGER, data="0x", value=10 ** 18), "BENEFICIARY_NOT_SELF"),
    ("1 ETH to stranger with 3 bytes of calldata", dict(to=STRANGER, data="0x010203", value=10 ** 18), "BENEFICIARY_NOT_SELF"),
]


@pytest.mark.parametrize("name,kw,code", REVIEW_BYPASSES, ids=[r[0] for r in REVIEW_BYPASSES])
def test_review_bypasses_are_refused_by_both_layers(name: str, kw: Dict[str, Any], code: str) -> None:
    _refused(L.EvmEip1559Signer(KEY_A, 1), "EVM_CALL_NOT_ALLOWLISTED", **kw)                    # layer 1: the default signs nothing
    _refused(_any(approval_spenders=[POOL]), code, **kw)                                       # layer 2 on its own
    data = bytes.fromhex(kw["data"][2:])
    if code != "CALL_WRAPPER_REFUSED" and not 0 < len(data) < 4:                                # an exact listing still hits layer 2
        listed = {kw["to"]: ["0x" + data[:4].hex()]}
        for inner in (USDC, STRANGER):                                                          # the inner targets of the batches
            listed.setdefault(inner, []).extend([L.SEL_APPROVE, ""])
        _refused(L.EvmEip1559Signer(KEY_A, 1, allowed_calls=listed, approval_spenders=[POOL]), code, **kw)


def test_default_evm_signer_fails_closed_and_the_opt_out_is_explicit() -> None:
    default = L.EvmEip1559Signer(KEY_A, 1)
    assert default.call_policy == L.STRICT_EVM_CALL_POLICY and not default.call_policy.allow_any_call
    _refused(default, "EVM_CALL_NOT_ALLOWLISTED", to=POOL, data=L.aave_v3_supply(USDC, 10 ** 6, ADDR_A))   # even a self supply
    _refused(default, "EVM_CALL_NOT_ALLOWLISTED", to=ADDR_A, data="0x", value=1)                # even a self transfer
    _refused(default, "EVM_CALL_NOT_ALLOWLISTED", to=POOL, data="0x")
    with pytest.raises(L.SignerRefusal, match="EVM_CALL_NOT_ALLOWLISTED"):
        L.check_calldata_not_forbidden(approve(POOL, 0), to=USDC, sender=ADDR_A)                # the bare check's default policy
    assert "policy=0 calls" in repr(default) and "policy=ANY_CALL" in repr(_any())
    for bad in (1, "yes", None):
        with pytest.raises(L.SignerConfigError, match="EVM_POLICY_INVALID"):
            L.EvmEip1559Signer(KEY_A, 1, allow_any_call=bad)
    with pytest.raises(L.SignerConfigError, match="exclusive"):
        L.EvmEip1559Signer(KEY_A, 1, allow_any_call=True, allowed_calls={USDC: [L.SEL_APPROVE]})
    assert L.STAGE7_SIGNER_REQUIRED_KWARGS == ("allowed_calls", "approval_spenders", "max_approval_amount")


def test_block_list_lets_revocations_and_self_payments_through() -> None:
    signer = _any(beneficiaries=[POOL])
    for sig in ("allow(address,bool)", "setAuthorization(address,bool)", "setOperator(address,bool)"):
        _ok(signer, to=POOL, data=_hex(_call(sig, ["address", "bool"], [STRANGER, False])))
    _ok(signer, to=POOL, data=_hex(_call("setRelayerApproval(address,address,bool)", ["address", "address", "bool"],
                                         [ADDR_A, STRANGER, False])))
    dirty = bytearray(_call("allow(address,bool)", ["address", "bool"], [STRANGER, False]))
    dirty[-1] = 2                                                                               # a non-canonical "true"
    _refused(signer, "OPERATOR_APPROVAL_FORBIDDEN", to=POOL, data=_hex(bytes(dirty)))
    _refused(signer, "APPROVE_CALLDATA_MALFORMED", to=POOL, data=_hex(_call("setRelayerApproval(address,address,bool)",
                                                                             ["address", "address", "bool"],
                                                                             [ADDR_A, STRANGER, True])[:80]))
    _ok(signer, to=VAULT4626, data=_hex(_call("withdraw(uint256,address,address)", ["uint256", "address", "address"],
                                              [10 ** 6, ADDR_A, ADDR_A])))
    _ok(signer, to=VAULT4626, data=_hex(_call("mint(uint256,address)", ["uint256", "address"], [1, ADDR_A])))
    _ok(signer, to=USDC, data=_hex(_call("transfer(address,uint256)", ["address", "uint256"], [POOL, 5])))  # listed beneficiary
    _ok(signer, to=POOL, data="0x", value=10 ** 18)                                             # value to a listed beneficiary
    _ok(signer, to=STRANGER, data="0x", value=0)                                                # no value: pays nobody
    _ok(signer, to=MC3, data=_hex(_exec_batch([(USDC, approve(STRANGER, 0), 0), (ADDR_A, b"", 10 ** 18)])))
    _ok(signer, to=USDC, data=_hex(_batch([approve(STRANGER, 0)])))
    _refused(signer, "CALL_WRAPPER_REFUSED", to=MC3,
             data=_hex(_call("executeBatch(address[],uint256[],bytes[])", ["address[]", "uint256[]", "bytes[]"],
                             [[USDC], [0], [approve(STRANGER, MAX)]])))


def test_an_allowlisted_opaque_wrapper_signs_anything_inside_it() -> None:
    """Documented S5 limit: an exactly listed opaque wrapper's payload is not inspected."""
    payload = _bundler3([(USDC, approve(STRANGER, MAX), 0)])
    listed = L.EvmEip1559Signer(KEY_A, 1, allowed_calls={MC3: ["0x" + payload[:4].hex()]})
    _ok(listed, to=MC3, data=_hex(payload))
    _refused(_any(), "CALL_WRAPPER_REFUSED", to=MC3, data=_hex(payload))


def test_stage7_shape_signs_with_an_explicit_policy() -> None:
    """The Stage 7 deleverage shape (approve, then repay) with the wiring STAGE7_SIGNER_REQUIRED_KWARGS names."""
    repay = L.aave_v3_repay(USDC, MAX, ADDR_A)
    signer = L.EvmEip1559Signer(KEY_A, 1, allowed_calls={USDC: [L.SEL_APPROVE], POOL: [repay[2:10]]}, approval_spenders=[POOL],
                                max_approval_amount=2 * 10 ** 24)
    _ok(signer, to=USDC, data=_hex(approve(POOL, 2 * 10 ** 24)))
    _ok(signer, to=POOL, data=repay)
    _refused(L.EvmEip1559Signer(KEY_A, 1, allowed_calls={USDC: [L.SEL_APPROVE]}, approval_spenders=[POOL]), "APPROVAL_ABOVE_CAP",
             to=USDC, data=_hex(approve(POOL, 2 * 10 ** 24)))                                    # default cap: refused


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


def _wrapped_vault_signers() -> List[Any]:
    import functools
    vs = L.HyperliquidL1Signer(KEY_A, vault_address=VAULT, vault_wired=True)
    return [("lambda", lambda a, n: vs(a, n)), ("partial(vault.sign_l1_action)", functools.partial(vs.sign_l1_action)),
            ("partial(plain.sign_l1_action, vault_address=VAULT)",
             functools.partial(L.HyperliquidL1Signer(KEY_A).sign_l1_action, vault_address=VAULT))]


@pytest.mark.parametrize("idx", range(3), ids=["lambda", "partial_vault_method", "partial_plain_with_vault"])
def test_review_wrapped_vault_signer_never_posts_a_null_vault(idx: int) -> None:
    """d47118c9 read the vault off sign_action.__self__, which a wrapper hides: the transport posted vaultAddress null over an action
    signed for the vault, and the venue rejects every such action, cancels included. Now the vault is part of the signing call."""
    _, wrapped = _wrapped_vault_signers()[idx]
    posted: List[Dict[str, Any]] = []
    tr = _transport(wrapped, posted, user_address=ADDR_A)
    r = tr.submit({"venue": "hyperliquid", "symbol": "BTC", "side": "buy", "qty": Decimal("0.001"), "price": Decimal("97000"),
                   "cloid": "0x" + "cd" * 16, "kind": "order", "tif": "Alo"})
    assert r["status"] == "rejected" and r["sent"] is False and "SIGNER_FAILED" in r["reason"]
    assert posted == []                                                                         # nothing reached the venue


def test_hl_signer_vault_is_checked_at_the_call() -> None:
    a = {"type": "order", "orders": [{"a": 0, "b": True, "p": "97000", "s": "0.001", "r": False, "t": {"limit": {"tif": "Alo"}}}],
         "grouping": "na"}
    vs = L.HyperliquidL1Signer(KEY_A, vault_address=VAULT, vault_wired=True)
    plain = L.HyperliquidL1Signer(KEY_A)
    for call in (lambda: vs(a, 1), lambda: vs(a, 1, None), lambda: vs(a, 1, ADDR_B), lambda: plain(a, 1, VAULT),
                 lambda: vs.sign_l1_action(a, 1, None), lambda: vs.sign_l1_action(a, 1, ADDR_B)):
        with pytest.raises(L.SignerRefusal, match="HL_VAULT_MISMATCH"):
            call()
    sig = vs(a, 1, VAULT.upper().replace("0X", "0x"))
    assert sig == vs.sign_l1_action(a, 1) == vs.sign_l1_action(a, 1, VAULT)
    assert L.recover_hl_l1_signer(a, 1, sig, vault_address=VAULT) == ADDR_A
    assert plain(a, 1) == plain(a, 1, None) == plain.sign_l1_action(a, 1)
    assert plain.sign_l1_action(a, 1, VAULT) == vs(a, 1, VAULT)                                 # the SDK call shape stays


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

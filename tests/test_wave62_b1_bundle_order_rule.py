"""Wave 62 B1 (Lane B): I11 backrun-order rule on the private-relay transports.

A bundle's legs are classed from the signed bytes (EVM sender recovery, Solana required signers), never from a caller flag.
Every non-ours tx must lead; ours may never precede a non-ours tx (front-run), and the shared-pool case is named a sandwich.
All network I/O is absent: build_bundle is pure.
"""
from __future__ import annotations

import base64
import sys

import pytest
from eth_account import Account
from eth_utils import to_checksum_address as cs

from apex.live import onchain_relay_transports as T
from tests.test_wave52_onchain_relay_and_fleet_launcher import EVM_RPC, EVM_RPC_HOST, FB_SIG, FLASHBOTS, b58encode, jito

OUR_KEY = "0x" + "11" * 32
VICTIM_KEY = "0x" + "22" * 32
OUR_ADDR = Account.from_key(OUR_KEY).address.lower()
POOL = "0x" + "aa" * 20
ROUTER = "0x" + "bb" * 20
OTHER_POOL = "0x" + "cc" * 20


def evm_tx(key, nonce, to, *, kind=2, access=None, chain_id=1):
    tx = {"nonce": nonce, "gas": 200_000, "to": cs(to), "value": 0, "data": b"", "chainId": chain_id}
    if kind == 2:
        tx.update(type=2, maxFeePerGas=30 * 10 ** 9, maxPriorityFeePerGas=10 ** 9)
    else:
        tx["gasPrice"] = 20 * 10 ** 9
        if kind == 1:
            tx["type"] = 1
    if access is not None:
        tx["accessList"] = [{"address": cs(a), "storageKeys": []} for a in access]
    return "0x" + Account.sign_transaction(tx, key).raw_transaction.hex().removeprefix("0x")


def evm(**kw):
    params = dict(chain="ethereum", relay_url=FLASHBOTS, balance_rpc_url=EVM_RPC, sender_address=OUR_ADDR,
                  min_gas_balance_wei=10 ** 17, balance_rpc_allowed_hosts=[EVM_RPC_HOST], auth_signer=lambda body: FB_SIG,
                  env={}, allow_network=False)
    params.update(kw)
    return T.EvmPrivateRelayTransport(**params)


def build(t, txs, block=100):
    return t.build_bundle(txs, target_block=block, min_timestamp=0, max_timestamp=60)


def code(excinfo):
    return excinfo.value.code


@pytest.mark.parametrize("kind", [0, 1, 2])
def test_sender_recovery_matches_eth_account_for_every_supported_type(kind):
    raw = evm_tx(OUR_KEY, 3, POOL, kind=kind, access=[OTHER_POOL] if kind else None)
    sender, touched = T.evm_tx_sender_and_touched(raw)
    assert sender == Account.recover_transaction(raw).lower() == OUR_ADDR
    assert touched == (frozenset({POOL, OTHER_POOL}) if kind else frozenset({POOL}))


def test_pre_eip155_legacy_signature_recovers():
    acct = Account.from_key(OUR_KEY)
    tx = {"nonce": 0, "gas": 21000, "to": cs(POOL), "value": 0, "data": b"", "gasPrice": 10 ** 9}
    raw = "0x" + acct.sign_transaction(tx).raw_transaction.hex().removeprefix("0x")
    assert T.evm_tx_sender_and_touched(raw)[0] == OUR_ADDR


def test_set_code_7702_names_the_delegate():
    acct = Account.from_key(OUR_KEY)
    if not hasattr(acct, "sign_authorization"):
        pytest.skip("eth_account without EIP-7702 signing")
    auth = acct.sign_authorization({"chainId": 1, "address": cs(OTHER_POOL), "nonce": 1})
    tx = {"type": 4, "chainId": 1, "nonce": 0, "gas": 100_000, "maxFeePerGas": 10 ** 10, "maxPriorityFeePerGas": 10 ** 9,
          "to": cs(POOL), "value": 0, "data": b"", "accessList": [], "authorizationList": [auth]}
    raw = "0x" + acct.sign_transaction(tx).raw_transaction.hex().removeprefix("0x")
    sender, touched = T.evm_tx_sender_and_touched(raw)
    assert sender == OUR_ADDR and touched == frozenset({POOL, OTHER_POOL})


def test_garbage_bytes_have_no_signer():
    assert T.evm_tx_sender_and_touched("0x02" + "ab" * 100) == (None, frozenset())
    assert T.evm_tx_sender_and_touched("0xf8" + "cd" * 90) == (None, frozenset())


def test_backrun_after_victim_passes():
    victim = evm_tx(VICTIM_KEY, 0, ROUTER)
    ours = evm_tx(OUR_KEY, 0, POOL)
    tip = evm_tx(OUR_KEY, 1, OTHER_POOL)
    b = build(evm(), [victim, ours, tip])
    assert b.txs == (victim.lower(), ours.lower(), tip.lower())


def test_all_ours_bundle_passes():
    build(evm(), [evm_tx(OUR_KEY, 0, POOL), evm_tx(OUR_KEY, 1, POOL)])


def test_liquidation_after_foreign_oracle_update_passes():
    oracle_push = evm_tx(VICTIM_KEY, 7, OTHER_POOL)
    liquidation = evm_tx(OUR_KEY, 0, OTHER_POOL)
    build(evm(), [oracle_push, liquidation])


def test_front_run_is_refused():
    with pytest.raises(T.TransportBlocked) as e:
        build(evm(), [evm_tx(OUR_KEY, 0, POOL), evm_tx(VICTIM_KEY, 0, ROUTER)])
    assert code(e) == "BUNDLE_FOREIGN_TX_AFTER_OURS"


def test_sandwich_on_shared_pool_is_refused():
    front = evm_tx(OUR_KEY, 0, POOL)
    victim = evm_tx(VICTIM_KEY, 0, POOL)
    back = evm_tx(OUR_KEY, 1, POOL)
    with pytest.raises(T.TransportBlocked) as e:
        build(evm(), [front, victim, back])
    assert code(e) == "BUNDLE_SANDWICH_SHAPE_REFUSED"


def test_sandwich_through_router_seen_via_access_list():
    front = evm_tx(OUR_KEY, 0, ROUTER, access=[POOL])
    victim = evm_tx(VICTIM_KEY, 0, ROUTER, access=[POOL])
    with pytest.raises(T.TransportBlocked) as e:
        build(evm(), [front, victim])
    assert code(e) == "BUNDLE_SANDWICH_SHAPE_REFUSED"


def test_unreadable_tx_next_to_ours_is_refused_either_side():
    ours = evm_tx(OUR_KEY, 0, POOL)
    for txs in ([ours, "0x02" + "ab" * 100], ["0x02" + "ab" * 100, ours]):
        with pytest.raises(T.TransportBlocked) as e:
            build(evm(), txs)
        assert code(e) == "BUNDLE_SIGNER_UNRECOVERABLE"


def test_refusal_registers_nothing():
    t = evm()
    with pytest.raises(T.TransportBlocked):
        build(t, [evm_tx(OUR_KEY, 0, POOL), evm_tx(VICTIM_KEY, 0, POOL), evm_tx(OUR_KEY, 1, POOL)])
    assert t._records == {}


def test_fanout_applies_the_rule_on_every_leg():
    fan = T.MultiBuilderRelayFanout.for_ethereum_builders(
        balance_rpc_url=EVM_RPC, balance_rpc_allowed_hosts=[EVM_RPC_HOST], sender_address=OUR_ADDR, min_gas_balance_wei=0,
        auth_signer=lambda body: FB_SIG, env={}, allow_network=False)
    with pytest.raises(T.TransportBlocked) as e:
        fan.build_bundle([evm_tx(OUR_KEY, 0, POOL), evm_tx(VICTIM_KEY, 0, POOL)], target_block=5, min_timestamp=0,
                         max_timestamp=60)
    assert code(e) == "BUNDLE_SANDWICH_SHAPE_REFUSED"


def test_check_bundle_order_counts():
    legs = [(T.LEG_FOREIGN, frozenset({"p"})), (T.LEG_OURS, frozenset({"p"})), (T.LEG_OURS, frozenset())]
    assert T.check_bundle_order(legs) == {"OURS": 2, "FOREIGN": 1, "UNKNOWN": 0}
    with pytest.raises(T.TransportBlocked) as e:                 # an all-UNKNOWN bundle is refused, never counted
        T.check_bundle_order([(T.LEG_UNKNOWN, frozenset())] * 2)
    assert code(e) == "BUNDLE_SIGNER_UNRECOVERABLE"


# ------------------------------------------------------------------- review fixes: third key, no-ours, fail-closed UNKNOWN
THIRD_KEY = "0x" + "33" * 32
ORACLE_KEY = "0x" + "44" * 32
ORACLE_ADDR = Account.from_key(ORACLE_KEY).address.lower()


def test_front_run_from_a_fresh_key_before_the_victim_is_refused():
    front = evm_tx(THIRD_KEY, 0, POOL)                            # our front-run, signed by a key that is not sender_address
    victim = evm_tx(VICTIM_KEY, 0, POOL)
    back = evm_tx(OUR_KEY, 0, POOL)
    with pytest.raises(T.TransportBlocked) as e:
        build(evm(), [front, victim, back])
    assert code(e) == "BUNDLE_TOO_MANY_FOREIGN_LEGS"


def test_bundle_with_no_ours_leg_is_refused():
    for txs in ([evm_tx(VICTIM_KEY, 0, POOL)], [evm_tx(VICTIM_KEY, 0, POOL), evm_tx(THIRD_KEY, 0, POOL)]):
        with pytest.raises(T.TransportBlocked) as e:
            build(evm(), txs)
        assert code(e) == "BUNDLE_HAS_NO_OURS_LEG"


def test_all_unknown_bundle_is_refused():
    with pytest.raises(T.TransportBlocked) as e:
        build(evm(), ["0x02" + "ab" * 100, "0x02" + "cd" * 100])
    assert code(e) == "BUNDLE_SIGNER_UNRECOVERABLE"


def test_missing_decoder_fails_closed_on_a_sandwich(monkeypatch):
    sandwich = [evm_tx(OUR_KEY, 0, POOL), evm_tx(VICTIM_KEY, 0, POOL), evm_tx(OUR_KEY, 1, POOL)]
    monkeypatch.setitem(sys.modules, "rlp", None)                 # `import rlp` raises: every leg is UNKNOWN
    assert T.evm_tx_sender_and_touched(sandwich[0]) == (None, frozenset())
    with pytest.raises(T.TransportBlocked) as e:
        build(evm(), sandwich)
    assert code(e) == "BUNDLE_SIGNER_UNRECOVERABLE"


def test_allowlisted_oracle_updater_may_lead_a_liquidation_with_the_victim():
    oracle = evm_tx(ORACLE_KEY, 0, OTHER_POOL)
    victim = evm_tx(VICTIM_KEY, 0, OTHER_POOL)
    ours = evm_tx(OUR_KEY, 0, OTHER_POOL)
    with pytest.raises(T.TransportBlocked) as e:
        build(evm(), [oracle, victim, ours])
    assert code(e) == "BUNDLE_TOO_MANY_FOREIGN_LEGS"
    build(evm(foreign_signer_allowlist=[ORACLE_ADDR.upper().replace("0X", "0x")]), [oracle, victim, ours])
    with pytest.raises(T.TransportBlocked) as e:                  # a listed signer must still lead
        build(evm(foreign_signer_allowlist=[ORACLE_ADDR]), [victim, ours, oracle])
    assert code(e) == "BUNDLE_SANDWICH_SHAPE_REFUSED"


@pytest.mark.parametrize("bad", ["0x12", [123], ["0x" + "zz" * 20], ["0x" + "aa" * 20] * 33])
def test_foreign_signer_allowlist_is_validated(bad):
    with pytest.raises(T.TransportBlocked) as e:
        evm(foreign_signer_allowlist=bad)
    assert code(e) == "FOREIGN_SIGNER_ALLOWLIST_INVALID"


def test_fanout_refuses_mixed_allowlists_and_passes_one_through():
    kw = dict(balance_rpc_url=EVM_RPC, balance_rpc_allowed_hosts=[EVM_RPC_HOST], sender_address=OUR_ADDR, min_gas_balance_wei=0,
              auth_signer=lambda body: FB_SIG, env={}, allow_network=False)
    fan = T.MultiBuilderRelayFanout.for_ethereum_builders(foreign_signer_allowlist=[ORACLE_ADDR], **kw)
    fan.build_bundle([evm_tx(ORACLE_KEY, 0, POOL), evm_tx(VICTIM_KEY, 0, POOL), evm_tx(OUR_KEY, 0, POOL)], target_block=5,
                     min_timestamp=0, max_timestamp=60)
    a = evm(relay_url=FLASHBOTS)
    b = evm(relay_url="https://rpc.titanbuilder.xyz", relay_allowed_hosts=["rpc.titanbuilder.xyz"],
            foreign_signer_allowlist=[ORACLE_ADDR])
    with pytest.raises(T.TransportBlocked) as e:
        T.MultiBuilderRelayFanout([("flashbots", a), ("titan", b)])
    assert code(e) == "FANOUT_MIXED_SENDERS"


# ------------------------------------------------------------------------------------------------------------------ Solana
FEE_PAYER_KEY = bytes(range(1, 33))
VICTIM_SOL = bytes(range(101, 133))
POOL_SOL = b"\x77" * 32
OTHER_SOL = b"\x88" * 32
PROGRAM = b"\x99" * 32


def sol_tx(signer, writable, tag, *, v0=False):
    """One-signer message: [signer, *writable, PROGRAM]; PROGRAM is the one readonly unsigned key."""
    keys = [signer] + list(writable) + [PROGRAM]
    sig = bytes((tag + i) % 255 + 1 for i in range(64))
    msg = (b"\x80" if v0 else b"") + b"\x01\x00\x01" + bytes([len(keys)]) + b"".join(keys) + bytes([tag]) * 33
    return base64.b64encode(b"\x01" + sig + msg).decode()


def test_solana_signers_and_writable_parse():
    raw = base64.b64decode(sol_tx(FEE_PAYER_KEY, [POOL_SOL], 1, v0=True))
    signers, writable = T.solana_tx_signers_and_writable(raw)
    assert signers == frozenset({FEE_PAYER_KEY}) and writable == frozenset({FEE_PAYER_KEY, POOL_SOL})
    assert T.solana_tx_signers_and_writable(b"\x01" + b"\x05" * 64 + b"\x81\x01\x00\x00\x01" + b"\x00" * 32) is None


def test_jito_backrun_passes_and_sandwich_refused():
    t = jito(fee_payer=b58encode(FEE_PAYER_KEY))
    victim = sol_tx(VICTIM_SOL, [POOL_SOL], 1)
    ours = sol_tx(FEE_PAYER_KEY, [POOL_SOL], 2)
    t.build_bundle([victim, ours], tip_lamports=10_000)
    with pytest.raises(T.TransportBlocked) as e:
        t.build_bundle([sol_tx(FEE_PAYER_KEY, [POOL_SOL], 3), victim, sol_tx(FEE_PAYER_KEY, [POOL_SOL], 4)], tip_lamports=10_000)
    assert code(e) == "BUNDLE_SANDWICH_SHAPE_REFUSED"
    with pytest.raises(T.TransportBlocked) as e:
        t.build_bundle([sol_tx(FEE_PAYER_KEY, [OTHER_SOL], 5), victim], tip_lamports=10_000)
    assert code(e) == "BUNDLE_FOREIGN_TX_AFTER_OURS"


def test_jito_unreadable_next_to_ours_refused():
    t = jito(fee_payer=b58encode(FEE_PAYER_KEY))
    junk = base64.b64encode(b"\x01" + b"\x05" * 64 + b"\x01\x00\x01\x09" + b"\x00" * 40).decode()
    with pytest.raises(T.TransportBlocked) as e:
        t.build_bundle([junk, sol_tx(FEE_PAYER_KEY, [POOL_SOL], 2)], tip_lamports=10_000)
    assert code(e) == "BUNDLE_SIGNER_UNRECOVERABLE"


THIRD_SOL = bytes(range(201, 233))
TIP_ACCOUNT = b"\x66" * 32


def sol_multi(signers, writable, tag):
    """Several required signers (signers[0] pays); then writable unsigned keys, then PROGRAM (readonly unsigned)."""
    keys = list(signers) + list(writable) + [PROGRAM]
    n = len(signers)
    sigs = b"".join(bytes((tag + k + i) % 255 + 1 for i in range(64)) for k in range(n))
    msg = bytes([n, 0, 1, len(keys)]) + b"".join(keys) + bytes([tag]) * 33
    return base64.b64encode(bytes([n]) + sigs + msg).decode()


def test_jito_backrun_with_tip_by_our_fee_payer_and_cosigned_tx_passes():
    t = jito(fee_payer=b58encode(FEE_PAYER_KEY))
    victim = sol_tx(VICTIM_SOL, [POOL_SOL], 1)
    cosigned = sol_multi([THIRD_SOL, FEE_PAYER_KEY], [POOL_SOL], 2)   # we sign, someone else pays: still OURS
    tip = sol_tx(FEE_PAYER_KEY, [TIP_ACCOUNT], 3)
    t.build_bundle([victim, cosigned, tip], tip_lamports=10_000)
    t.build_bundle([sol_tx(FEE_PAYER_KEY, [POOL_SOL], 4), tip], tip_lamports=10_000)


def test_jito_front_run_from_a_fresh_key_and_no_ours_refused():
    t = jito(fee_payer=b58encode(FEE_PAYER_KEY))
    front, victim = sol_tx(THIRD_SOL, [POOL_SOL], 5), sol_tx(VICTIM_SOL, [POOL_SOL], 6)
    with pytest.raises(T.TransportBlocked) as e:
        t.build_bundle([front, victim, sol_tx(FEE_PAYER_KEY, [POOL_SOL], 7)], tip_lamports=10_000)
    assert code(e) == "BUNDLE_TOO_MANY_FOREIGN_LEGS"
    with pytest.raises(T.TransportBlocked) as e:
        t.build_bundle([victim], tip_lamports=10_000)
    assert code(e) == "BUNDLE_HAS_NO_OURS_LEG"
    listed = jito(fee_payer=b58encode(FEE_PAYER_KEY), foreign_signer_allowlist=[b58encode(THIRD_SOL)])
    listed.build_bundle([front, victim, sol_tx(FEE_PAYER_KEY, [POOL_SOL], 7)], tip_lamports=10_000)
    with pytest.raises(T.TransportBlocked) as e:                  # a tx is listed only when EVERY signer is listed
        listed.build_bundle([sol_multi([THIRD_SOL, VICTIM_SOL], [POOL_SOL], 8), sol_tx(b"\x55" * 32, [POOL_SOL], 9),
                             sol_tx(FEE_PAYER_KEY, [POOL_SOL], 10)], tip_lamports=10_000)
    assert code(e) == "BUNDLE_TOO_MANY_FOREIGN_LEGS"


def test_jito_all_unknown_refused():
    t = jito(fee_payer=b58encode(FEE_PAYER_KEY))
    junk = base64.b64encode(b"\x01" + b"\x05" * 64 + b"\x01\x00\x01\x09" + b"\x00" * 40).decode()
    with pytest.raises(T.TransportBlocked) as e:
        t.build_bundle([junk], tip_lamports=10_000)
    assert code(e) == "BUNDLE_SIGNER_UNRECOVERABLE"

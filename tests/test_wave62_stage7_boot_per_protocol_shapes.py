"""W62 (Lane B): the Stage 7 executor's boot check (_reduction_self_check, #606) samples each pinned contract with the deleverage
calls OF ITS PROTOCOL. Before this it sampled Aave repay / withdraw for every pinned lending contract, so a Morpho Blue pool passed or
failed on the wrong shapes, and a pendle / hlp_vault pin (no reduction shape at all) passed whenever the relay listed it as a pool.
Fakes only: no network, test-only keys, nothing armed outside a test's own env."""
from __future__ import annotations

import pytest

from apex.live import onchain_relay_transports as T
from tests import test_wave60_b5_stage5_7_live_executors as S

X = S.X
MORPHO, HLEND, PENDLE, HLP = "0x" + "a7" * 20, "0x" + "a8" * 20, "0x" + "a9" * 20, "0x" + "aa" * 20
OWNER_SEL = "0x2dad97d4"                                         # no built-in relay rule: provable only on the owner's allowlist
AAVE = {T.SEL_AAVE_REPAY, T.SEL_AAVE_WITHDRAW}
MORPHO_SELS = {T.SEL_MORPHO_REPAY, T.SEL_MORPHO_WITHDRAW_COLLATERAL}


def relay(pools, npms=(), allowlist=None, refuse=frozenset()):
    """A real EvmPrivateRelayTransport (relay I9 proves from the bytes); `refuse` stands in for a relay whose proof is bound to a
    protocol: those selectors are refused. Every sampled call is recorded per contract."""
    r = S.make_relay(S.FakeRelay(), reduction_allowlist=allowlist,
                     reduction_targets={"pools": list(pools), "position_managers": list(npms), "tokens": [S.TOKEN]})
    real, r.seen = r.reduction_problem, {}

    def problem(calls):
        for to, _v, data in calls:
            r.seen.setdefault(to.lower(), set()).add(data[:10].lower())
        bad = [data[:10] for _to, _v, data in calls if data[:10].lower() in refuse]
        return f"PROTOCOL_BOUND_REFUSED:{bad[0]}" if bad else real(calls)
    r.reduction_problem = problem
    return r


def boot(tmp_path, rly, pins=None):
    rail = S.defi.DefiYieldClmmRail(tmp_path / "defi.json", env={}, halt_path=tmp_path / "GLOBAL_HALT",
                                    max_action_notional_usd=S.D("100000"), clock_ms=S.Clock(), contract_allowlist=pins)
    return rail, X.DefiClmmYieldLiveExecutor(rail, rly, tx_signer=S.Signer(), eth_call_simulator=S.Simulator(), clock_ms=S.Clock())


def test_morpho_blue_pool_is_sampled_with_morpho_shapes_not_aave(tmp_path):
    # a relay that proves only Morpho calls: the old Aave samples failed a correctly configured Morpho rail
    r = relay([MORPHO], refuse=frozenset(AAVE))
    _rail, ex = boot(tmp_path, r, {"morpho_blue": [MORPHO]})
    assert ex.signer_address == S.SENDER
    assert r.seen[MORPHO] == MORPHO_SELS and r.seen[S.TOKEN] == {X.SEL_APPROVE}


def test_morpho_blue_pool_whose_morpho_shapes_cannot_be_proven_fails_boot(tmp_path):
    # the converse: the old check passed on Aave shapes while the Morpho deleverage would be refused in an emergency
    r = relay([MORPHO], refuse=frozenset(MORPHO_SELS))
    with pytest.raises(X.ExecutorConfigError, match="cannot prove the deleverage for " + MORPHO):
        boot(tmp_path, r, {"morpho_blue": [MORPHO]})


def test_aave_and_hyperlend_get_aave_shapes_and_a_mixed_rail_gets_each_protocols_own(tmp_path):
    r = relay([S.POOL, HLEND, MORPHO], [S.NPM])
    boot(tmp_path, r, {"aave_v3": [S.POOL], "hyperlend": [HLEND], "morpho_blue": [MORPHO], "hyperswap_v3": [S.NPM]})
    assert r.seen[S.POOL] == AAVE and r.seen[HLEND] == AAVE and r.seen[MORPHO] == MORPHO_SELS
    assert r.seen[S.NPM] == {X.SEL_DECREASE_LIQUIDITY, X.SEL_COLLECT}


@pytest.mark.parametrize("proto, addr", [("pendle", PENDLE), ("hlp_vault", HLP)])
def test_pendle_and_hlp_vault_without_a_proven_shape_fail_boot_with_a_named_code(tmp_path, proto, addr):
    # even a relay listing the contract as a "pool" (so Aave-shaped samples would pass) cannot make that position reducible
    r = relay([S.POOL, addr])
    with pytest.raises(X.ExecutorConfigError, match=f"NO_PROVEN_REDUCTION_SHAPE: {proto}"):
        boot(tmp_path, r, {"aave_v3": [S.POOL], proto: [addr]})
    assert addr not in r.seen                                                         # never sampled with another protocol's calls


@pytest.mark.parametrize("proto, addr", [("pendle", PENDLE), ("hlp_vault", HLP)])
def test_pendle_and_hlp_vault_with_the_owners_relay_allowlist_shape_boot(tmp_path, proto, addr):
    r = relay([S.POOL], allowlist=[(addr, OWNER_SEL)])
    rail, ex = boot(tmp_path, r, {"aave_v3": [S.POOL], proto: [addr]})
    assert r.seen[addr] == {OWNER_SEL} and r.seen[S.POOL] == AAVE
    assert not isinstance(rail.transport, S.defi.DisarmedNoopTransport)               # booted: the bridge is bound
    other = relay([S.POOL], allowlist=[(S.POOL, OWNER_SEL)])                          # an allowlist entry for ANOTHER contract
    with pytest.raises(X.ExecutorConfigError, match="NO_PROVEN_REDUCTION_SHAPE"):
        boot(tmp_path / "o", other, {"aave_v3": [S.POOL], proto: [addr]})


def test_no_lending_pin_samples_the_relays_pools_with_every_lending_shape(tmp_path):
    # the rail pins nothing (any contract is allowed there): the pool's protocol is unknown, so both families must be proven
    r = relay([S.POOL], [S.NPM])
    boot(tmp_path, r)
    assert r.seen[S.POOL] == AAVE | MORPHO_SELS and r.seen[S.NPM] == {X.SEL_DECREASE_LIQUIDITY, X.SEL_COLLECT}
    with pytest.raises(X.ExecutorConfigError, match="cannot prove the deleverage"):
        boot(tmp_path / "m", relay([S.POOL], [S.NPM], refuse=frozenset(MORPHO_SELS)))


def test_a_refused_boot_binds_nothing(tmp_path):
    rail = S.defi.DefiYieldClmmRail(tmp_path / "defi.json", env={}, halt_path=tmp_path / "GLOBAL_HALT",
                                    max_action_notional_usd=S.D("100000"), clock_ms=S.Clock(), contract_allowlist={"pendle": [PENDLE]})
    with pytest.raises(X.ExecutorConfigError, match="NO_PROVEN_REDUCTION_SHAPE"):
        X.DefiClmmYieldLiveExecutor(rail, relay([S.POOL]), tx_signer=S.Signer(), eth_call_simulator=S.Simulator(), clock_ms=S.Clock())
    assert isinstance(rail.transport, S.defi.DisarmedNoopTransport)

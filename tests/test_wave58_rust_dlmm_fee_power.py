"""Cross the Python/native boundary with both legacy and extended DLMM pools."""
from types import SimpleNamespace

import pytest

from apex import core_bridge as cb


Q64 = 1 << 64
U64_MAX = (1 << 64) - 1
POOL = dict(
    active_id=0, bin_step=20, bins=[(0, Q64, 0, 2_000_000)], swap_for_y=True,
    clock_unix_ts=0, base_factor=1_000, filter_period=0, decay_period=0,
    reduction_factor=0, variable_fee_control=0, max_volatility_accumulator=0,
    volatility_accumulator=0, volatility_reference=0, index_reference=0, last_update_timestamp=0,
)


def test_stale_pyo3_pool_parser_preserves_legacy_route_and_powered_fallback(monkeypatch):
    sizes = []

    def legacy_quote(amount, pool):
        sizes.append(len(pool))
        if len(pool) != 19:
            raise ValueError("a DLMM pool: 20 items, at most 19")
        return cb._dlmm_quote_py(amount, pool)

    monkeypatch.setenv(cb.SWITCH, "auto")
    monkeypatch.setattr(cb, "_core", SimpleNamespace(
        solana_amm_contract=cb.solana_amm_contract, solana_dlmm_quote=legacy_quote,
    ))
    assert cb.fast_dlmm_bin_quote(1_000_000, **POOL)["fee"] == 200
    assert cb.fast_dlmm_bin_quote(1_000_000, **POOL, base_fee_power_factor=1)["fee"] == 2_000
    assert sizes == [19, 20]


@pytest.fixture
def native_quote():
    if not hasattr(cb._core, "solana_dlmm_quote"):
        pytest.skip("PyO3 Solana AMM extension is unavailable")
    return cb._core.solana_dlmm_quote


@pytest.mark.parametrize("power, fee", [(0, 200), (1, 2_000), (2, 20_000), (9, 100_000)])
def test_pyo3_direct_fee_power(native_quote, power, fee):
    legacy = cb._dlmm_pool(**POOL)
    assert native_quote(1_000_000, legacy)[2] == 200
    extended = legacy + (power,)
    assert native_quote(1_000_000, extended)[2] == fee
    assert native_quote(1_000_000, extended) == cb._dlmm_quote_py(1_000_000, extended)


@pytest.mark.parametrize("power", [-1, 10, 39, 256, 1 << 128, True, 1.0])
def test_pyo3_direct_rejects_invalid_power(native_quote, power):
    with pytest.raises((ValueError, OverflowError, TypeError)):
        native_quote(0, cb._dlmm_pool(**dict(POOL, bins=[])) + (power,))


def test_scaled_capacity_overflow_refused_by_both_engines(native_quote, monkeypatch):
    pool = dict(POOL, bins=[(0, Q64, 0, U64_MAX)], base_fee_power_factor=1)
    with pytest.raises(ValueError, match="overflow"):
        native_quote(1, cb._dlmm_pool(**pool))
    monkeypatch.setenv(cb.SWITCH, "0")
    with pytest.raises(ValueError, match="overflow"):
        cb.fast_dlmm_bin_quote(1, **pool)


@pytest.mark.parametrize("mode", ["0", "auto"])
def test_cycle_borrow_applies_dlmm_power_to_every_hop(monkeypatch, mode):
    monkeypatch.setenv(cb.SWITCH, mode)
    if mode == "auto" and hasattr(cb._core, "solana_optimal_cycle_borrow"):
        def fail_if_fallback(*_):
            pytest.fail("cycle quote unexpectedly fell back from native")

        monkeypatch.setattr(cb, "_optimal_borrow_py", fail_if_fallback)
    hop = dict(POOL, kind="dlmm", base_fee_power_factor=1)
    quote = cb.fast_optimal_cycle_borrow([hop, hop], 0, 1, 1_000_000, borrow_min=1_000_000)
    assert quote["amount_out"] == 996_004
    assert quote["profit"] == -3_996

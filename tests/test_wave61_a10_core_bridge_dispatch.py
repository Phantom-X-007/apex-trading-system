"""W61 A10 (P11): apex/core_bridge.py resolves each kernel's route once and binds it, with every answer unchanged.

- A route is resolved once per (_core object, APEX_RUST_CORE "0" or not) and re-resolved when either changes or any attribute of
  the module is written (a rule constant, _core): counted through _resolve_route.
- A stale build whose stage contract is stage_kernels/1 (PR #517 moved it to /2) still falls back to the twin for exactly the 5
  stage kernels, never for the 16 core kernels.
- TWIN_FASTER ships empty (a twin default would fail the 13-native-kernel readiness gates), so hot_path_status() reports
  "rust" for every kernel the native build registers; populated, its kernels take the twin by default, the Rust in strict mode,
  and _speed_route/_amm_route still hand out the compiled function.
- A module write that races a resolve leaves nothing stale cached (_ROUTES_GEN).
- Native, twin, default and the old uncached dispatch give identical results (or the same refusal) over seeded random inputs.
- hot_path_status() keeps its shape.
Fake cores only, except the native leg of the parity test, which runs where the installed apex_core registers the kernel.
"""
from __future__ import annotations

import os
import random
from types import SimpleNamespace

import pytest

from apex import core_bridge as CB

FAMILIES = {                                          # family -> (kernel table, contract function name, contract check)
    "speed": (CB.SPEED_STACK_KERNELS, "speed_stack_contract", "_contract_matches"),
    "solana_amm": (CB.SOLANA_AMM_KERNELS, "solana_amm_contract", "_amm_contract_matches"),
    "multichain_amm": (CB.MULTICHAIN_AMM_KERNELS, "multichain_amm_contract", "_mc_contract_matches"),
    "fleet_kernels": (CB.FLEET_KERNELS, "fleet_kernels_contract", "_fk_contract_matches"),
    "stage_kernels": (CB.STAGE_KERNELS, "stage_kernels_contract", "_sk_contract_matches"),
}
ROUTE_FN = {"speed": "_speed_route", "solana_amm": "_amm_route", "multichain_amm": "_mc_route", "fleet_kernels": "_fk_route",
            "stage_kernels": "_sk_route"}
CORE_FAMILIES = ("speed", "solana_amm", "multichain_amm", "fleet_kernels")
STALE = "python: this build's rules differ from the Python's (stale wheel, or a rule changed here)"


def _fake_core(stage_contract=None, kernel=None):
    """Every kernel of every family registered (each a distinct refusing callable unless `kernel` is given), every contract the
    Python's own, the stage contract replaced when asked."""
    ns = {}
    for table, contract_name, _ in FAMILIES.values():
        ns[contract_name] = lambda _text=getattr(CB, contract_name)(): _text     # fixed at build time, as a compiled wheel's
        for native in table.values():
            ns[native] = kernel or (lambda *a, _n=native: (_ for _ in ()).throw(RuntimeError(f"{_n} is a fake")))
    if stage_contract is not None:
        ns["stage_kernels_contract"] = lambda: stage_contract
    return SimpleNamespace(**ns)


@pytest.fixture
def counted(monkeypatch):
    calls = []
    real = CB._resolve_route

    def counting(core, off, kernels, kernel, matches):
        calls.append(kernel)
        return real(core, off, kernels, kernel, matches)

    monkeypatch.setattr(CB, "_resolve_route", counting)
    return calls


# ------------------------------------------------------------------------------------------------ resolved once
def test_each_route_resolves_once_then_on_core_switch_or_module_write(monkeypatch, counted):
    monkeypatch.delenv(CB.SWITCH, raising=False)
    monkeypatch.setattr(CB, "_core", _fake_core())
    for _ in range(50):
        assert CB.fast_jito_ev_lamports(10, 1, 2, 3, 0) == (True, 4)
        assert CB.fast_meme_shield_eval(True, True, True, 1, 2, 3, 200_000, 0, False, False) == (True, 0)
        for family in FAMILIES:
            for kernel in FAMILIES[family][0]:
                getattr(CB, ROUTE_FN[family])(kernel)
    total = sum(len(t) for t, _, _ in FAMILIES.values())
    assert total == 21 and len(counted) == total                         # 21 kernels, each resolved exactly once in 50 rounds
    counted.clear()
    monkeypatch.setenv(CB.SWITCH, "0")                                   # the switch flips: re-resolved, once
    for _ in range(5):
        assert CB._speed_route("jito_ev") == (None, f"python: switched off ({CB.SWITCH}=0)")
    assert counted == ["jito_ev"]
    monkeypatch.setenv(CB.SWITCH, "1")
    counted.clear()
    CB._speed_route("jito_ev")
    assert counted == ["jito_ev"]
    counted.clear()
    monkeypatch.setattr(CB, "_core", _fake_core())                       # a different module object: re-resolved
    CB._speed_route("jito_ev"), CB._speed_route("jito_ev")
    assert counted == ["jito_ev"]
    counted.clear()
    monkeypatch.setattr(CB, "MAX_TOP10_BPS", CB.MAX_TOP10_BPS + 1)       # a rule changed here: the build no longer matches
    assert CB._speed_route("meme_shield") == (None, STALE) and counted == ["meme_shield"]


def test_strict_mode_and_require_rust_still_raise_without_a_route(monkeypatch):
    monkeypatch.setattr(CB, "_core", None)
    monkeypatch.setenv(CB.SWITCH, "strict")
    for _ in range(3):
        with pytest.raises(CB.RustCoreMissing, match="eval_jito_ev_lamports: the Rust core is not built"):
            CB.fast_jito_ev_lamports(10, 1, 2, 3, 0)
    monkeypatch.setenv(CB.SWITCH, "1")
    assert CB.fast_jito_ev_lamports(10, 1, 2, 3, 0) == (True, 4)
    with pytest.raises(CB.RustCoreMissing):
        CB.fast_jito_ev_lamports(10, 1, 2, 3, 0, require_rust=True)
    monkeypatch.setenv(CB.SWITCH, "strict")
    with pytest.raises(CB.RustCoreMissing, match="solana_cpmm_quote"):
        CB.fast_cpmm_quote(10 ** 9, 5 * 10 ** 12, 7 * 10 ** 12, 25, 10_000)


# ------------------------------------------------------------------------------------------------ stale stage contract (PR #517)
def test_stage_contract_v1_falls_back_for_exactly_the_five_stage_kernels(monkeypatch):
    monkeypatch.delenv(CB.SWITCH, raising=False)
    v1 = CB.stage_kernels_contract().replace(f"stage_kernels/{CB.STAGE_KERNELS_CONTRACT_VERSION}", "stage_kernels/1", 1)
    assert CB.STAGE_KERNELS_CONTRACT_VERSION >= 2 and v1 != CB.stage_kernels_contract()
    monkeypatch.setattr(CB, "_core", _fake_core(stage_contract=v1))
    core_routes = {(f, k): getattr(CB, ROUTE_FN[f])(k) for f in CORE_FAMILIES for k in FAMILIES[f][0]}
    assert len(core_routes) == 16
    assert all(fn is not None and why == "rust" for fn, why in core_routes.values())
    assert {k: CB._sk_route(k) for k in CB.STAGE_KERNELS} == {k: (None, STALE) for k in CB.STAGE_KERNELS}
    st = CB.hot_path_status()
    assert set(st["stage_kernels"]["kernels"].values()) == {"python"} and set(st["stage_kernels"]["reasons"].values()) == {STALE}
    for family in ("multichain_amm", "fleet_kernels"):
        assert set(st[family]["kernels"].values()) == {"rust"}
    # the stage wrappers answer from the twin (the fake natives would raise if called): the same as with the Rust switched off
    got = CB.fast_center_book_netting([(1, 5, 10, False), (2, 5, -4, True)])
    monkeypatch.setenv(CB.SWITCH, "0")
    assert got == CB.fast_center_book_netting([(1, 5, 10, False), (2, 5, -4, True)])


# ------------------------------------------------------------------------------------------------ twin default (deferred)
def test_twin_faster_ships_empty_and_status_reports_rust_when_native_is_available(monkeypatch):
    """Review P1: a twin default would make hot_path_status() say "python" for jito_ev / meme_shield / cpmm_quote and fail the
    13-native-kernel readiness gates (pre_account_readiness_verifier, zero_cap_4chain_deployment_harness). It ships empty."""
    assert CB.TWIN_FASTER == frozenset()
    seen = []

    def native(*args):
        seen.append(args)
        return (True, 4) if len(args) == 5 else (True, 0)

    monkeypatch.setattr(CB, "_core", _fake_core(kernel=native))
    monkeypatch.delenv(CB.SWITCH, raising=False)
    assert CB.fast_jito_ev_lamports(10, 1, 2, 3, 0) == (True, 4) and len(seen) == 1          # the Rust answers by default
    assert CB.fast_meme_shield_eval(True, True, True, 1, 2, 3, 200_000, 0, False, False) == (True, 0) and len(seen) == 2
    st = CB.hot_path_status()
    assert set(st["kernels"].values()) == {"rust"} and set(st["reasons"].values()) == {"rust"}
    for family in ("solana_amm", "multichain_amm", "fleet_kernels", "stage_kernels"):
        assert set(st[family]["kernels"].values()) == {"rust"}, family


def test_installed_native_core_reports_rust_for_the_three_measured_kernels(monkeypatch):
    monkeypatch.delenv(CB.SWITCH, raising=False)
    if CB._core is None or CB._speed_route("jito_ev")[0] is None or CB._amm_route("cpmm_quote")[0] is None:
        pytest.skip("no current native apex_core build on this host")
    st = CB.hot_path_status()
    assert st["kernels"]["jito_ev"] == st["kernels"]["meme_shield"] == "rust"
    assert st["solana_amm"]["kernels"]["cpmm_quote"] == "rust"


def test_twin_faster_mechanism_still_takes_the_twin_by_default_and_the_rust_in_strict_mode(monkeypatch):
    """The mechanism stays for the follow-up PR: populated, the wrappers take the twin, strict mode still runs the Rust."""
    seen = []

    def native(*args):
        seen.append(args)
        return (True, 4) if len(args) == 5 else (True, 0)

    monkeypatch.setattr(CB, "_core", _fake_core(kernel=native))
    monkeypatch.setattr(CB, "TWIN_FASTER", frozenset({("speed", "jito_ev"), ("speed", "meme_shield"), ("solana_amm", "cpmm_quote")}))
    monkeypatch.delenv(CB.SWITCH, raising=False)
    assert CB.fast_jito_ev_lamports(10, 1, 2, 3, 0) == (True, 4) and seen == []
    assert CB.fast_meme_shield_eval(True, True, True, 1, 2, 3, 200_000, 0, False, False) == (True, 0) and seen == []
    assert CB._speed_route("jito_ev")[0] is native and CB._amm_route("cpmm_quote")[0] is native   # callers still get the Rust
    st = CB.hot_path_status()
    assert st["kernels"] == {"meme_shield": "python", "jito_ev": "python", "hl_alo": "rust"}
    assert st["reasons"]["jito_ev"] == st["reasons"]["meme_shield"] == CB.TWIN_FASTER_REASON
    assert st["solana_amm"]["kernels"]["cpmm_quote"] == "python" and st["solana_amm"]["kernels"]["clmm_quote"] == "rust"
    assert CB.fast_jito_ev_lamports(10, 1, 2, 3, 0, require_rust=True) == (True, 4) and len(seen) == 1
    monkeypatch.setenv(CB.SWITCH, "strict")
    assert CB.fast_jito_ev_lamports(10, 1, 2, 3, 0) == (True, 4) and len(seen) == 2
    assert set(CB.hot_path_status()["kernels"].values()) == {"rust"}
    monkeypatch.setattr(CB, "TWIN_FASTER", frozenset())                  # emptied: the Rust decides by default again
    monkeypatch.setenv(CB.SWITCH, "1")
    assert CB.fast_jito_ev_lamports(10, 1, 2, 3, 0) == (True, 4) and len(seen) == 3
    assert set(CB.hot_path_status()["kernels"].values()) == {"rust"}


# ------------------------------------------------------------------------------------------------ resolve vs module write race
def test_a_module_write_during_a_resolve_leaves_no_stale_route_cached(monkeypatch):
    """Review: a resolve that started before a module write (here: _core swapped mid-resolve, as another thread would) must not
    store its route after the write cleared the cache."""
    old, new = _fake_core(), None
    monkeypatch.setattr(CB, "_core", old)
    monkeypatch.delenv(CB.SWITCH, raising=False)
    real = CB._resolve_route
    raced = []

    def racing(core, off, kernels, kernel, matches):
        out = real(core, off, kernels, kernel, matches)
        if not raced:
            raced.append(kernel)
            setattr(CB, "_core", new)                 # the concurrent write lands after this resolve read _core
        return out

    monkeypatch.setattr(CB, "_resolve_route", racing)
    fn, reason = CB._speed_route("hl_alo")
    assert reason == "rust" and fn is getattr(old, CB.SPEED_STACK_KERNELS["hl_alo"])      # this call answers as it started
    assert ("speed", "hl_alo") not in CB._ROUTES                       # ...but nothing stale is cached
    assert CB._speed_route("hl_alo") == (None, "python: the Rust core is not built")
    assert CB._ROUTES[("speed", "hl_alo")][0] is None


# ------------------------------------------------------------------------------------------------ identical results
def _old_route(kernels, matches):
    """The dispatch before W61 A10, verbatim in effect: every call reads the switch, getattr, and checks the contract."""
    def route(family, kernel, switch, _kernels, _matches, default=False):
        core = CB._core
        if core is None:
            return None, "python: the Rust core is not built"
        if os.environ.get(CB.SWITCH, "1") == "0":
            return None, f"python: switched off ({CB.SWITCH}=0)"
        fn = getattr(core, _kernels[kernel], None)
        if fn is None:
            return None, "python: this build does not register the kernel"
        if not _matches(core):
            return None, "python: this build's rules differ from the Python's (stale wheel, or a rule changed here)"
        return fn, "rust"
    return route


def _cases(rng: random.Random):
    big = (1 << 127) - 1
    for _ in range(60):
        yield "jito_ev", CB.fast_jito_ev_lamports, tuple(rng.choice([rng.randint(-10 ** 9, 10 ** 9), rng.randint(0, 50),
                                                                       big, -big - 1, 0]) for _ in range(5)), {}
        yield "meme_shield", CB.fast_meme_shield_eval, (
            *(rng.random() < 0.8 for _ in range(3)), *(rng.randint(0, 12_000) for _ in range(3)), rng.randint(0, 300_000),
            rng.randint(0, 800), rng.random() < 0.1, rng.random() < 0.1), {}
        yield "cpmm_quote", CB.fast_cpmm_quote, (rng.randint(0, 10 ** 12), rng.randint(0, 10 ** 13), rng.randint(1, 10 ** 13),
                                                rng.randint(0, 120), rng.choice([10_000, 1_000, 100])), {}
        bid = rng.randint(1, 10 ** 7)
        yield "hl_alo", CB.fast_hl_alo_maker_price, (f"{bid / 100:.2f}", f"{(bid + rng.randint(-1, 500)) / 100:.2f}",
                                                     rng.random() < 0.5, rng.choice(["0.01", "0.1", "1", "0.5"]),
                                                     rng.randint(1, 6), rng.randint(0, 6)), {}
        px = 10 ** 8 * rng.randint(50, 150)
        venues = [(v, px + rng.randint(-10 ** 6, 10 ** 6), rng.randint(1, 10 ** 9), rng.randint(0, 30), (1 << 128) - 1,
                   rng.choice([(1 << 128) - 1, rng.randint(0, 10 ** 12)])) for v in range(1, rng.randint(2, 5))]
        yield "sor_split", CB.fast_sor_optimal_split, (rng.randint(0, 3 * 10 ** 9), venues), {"is_buy": rng.random() < 0.5}
        intents = [(i, rng.randint(0, 3), rng.choice([-1, 1]) * rng.randint(1, 10 ** 9), rng.random() < 0.3)
                   for i in range(1, rng.randint(2, 9))]
        yield "netting", CB.fast_center_book_netting, (intents,), {}
        n = rng.randint(2, 4)
        yield "dutch_kelly", CB.fast_pred_dutch_book_kelly, ([rng.randint(100_000, 600_000) for _ in range(n)],
                                                            [rng.randint(0, 20_000) for _ in range(n)]), {
            "budget_micro": rng.randint(0, 10 ** 10),
            "kelly": {"p_model": rng.randint(1, 999_999), "p_mkt": rng.randint(1, 999_999), "fee": rng.randint(0, 20_000),
                      "max_frac": rng.randint(0, 1_000_000), "kelly_mult": 250_000, "bankroll": 10 ** 9}}


def _outcome(fn, args, kwargs):
    try:
        return "ok", fn(*args, **kwargs)
    except Exception as exc:                          # the same refusal, by type and text
        return type(exc).__name__, str(exc)


def test_native_twin_default_and_old_dispatch_agree_on_seeded_random_inputs(monkeypatch):
    rng = random.Random(61_011)
    cases = list(_cases(rng))
    assert len(cases) == 420
    native_ok = {k: CB._core is not None and getattr(CB, ROUTE_FN[f])(k)[0] is not None
                 for f in FAMILIES for k in FAMILIES[f][0]} if os.environ.get(CB.SWITCH) != "0" else {}
    runs = {}
    for label, switch in (("twin", "0"), ("default", "1"), ("strict", "strict")):
        monkeypatch.setenv(CB.SWITCH, switch)
        runs[label] = [None if label == "strict" and not native_ok.get(k) else _outcome(fn, a, kw) for k, fn, a, kw in cases]
    monkeypatch.setenv(CB.SWITCH, "1")
    monkeypatch.setattr(CB, "_route", _old_route(None, None))
    runs["old"] = [_outcome(fn, a, kw) for _, fn, a, kw in cases]
    assert sum(o[0] == "ok" for o in runs["twin"]) > 250                # mostly answers, some refusals
    for i, (kernel, _, args, _) in enumerate(cases):
        twin = runs["twin"][i]
        assert runs["default"][i] == twin, (kernel, args)
        assert runs["old"][i] == twin, (kernel, args)
        if runs["strict"][i] is not None:
            if kernel == "hl_alo" and twin[0] != "ok":
                assert runs["strict"][i][0] == twin[0], (kernel, args)  # native and twin word a refused book differently
            else:
                assert runs["strict"][i] == twin, (kernel, args)


# ------------------------------------------------------------------------------------------------ status shape
def test_hot_path_status_keeps_its_shape(monkeypatch):
    for core in (None, _fake_core(), CB._core):
        monkeypatch.setattr(CB, "_core", core)
        for switch in ("0", "1", "strict"):
            monkeypatch.setenv(CB.SWITCH, switch)
            st = CB.hot_path_status()
            assert list(st) == ["rust_built", "rust_enabled", "rust_version", "kernels", "reasons", "contract", "solana_amm",
                                "multichain_amm", "fleet_kernels", "stage_kernels"]
            for section, table in (("", CB.SPEED_STACK_KERNELS), ("solana_amm", CB.SOLANA_AMM_KERNELS),
                                   ("multichain_amm", CB.MULTICHAIN_AMM_KERNELS), ("fleet_kernels", CB.FLEET_KERNELS),
                                   ("stage_kernels", CB.STAGE_KERNELS)):
                sec = st if not section else st[section]
                if section:
                    assert list(sec) == ["kernels", "reasons", "contract"]
                assert list(sec["kernels"]) == list(table) and list(sec["reasons"]) == list(table)
                assert set(sec["kernels"].values()) <= {"rust", "python"}
                for k, engine in sec["kernels"].items():
                    assert (sec["reasons"][k] == "rust") == (engine == "rust")
                    assert engine == "rust" or sec["reasons"][k].startswith("python: ")

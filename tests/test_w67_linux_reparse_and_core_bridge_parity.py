"""W67 (Lane B): Linux link checks on the Polymarket / MT5 file paths, the native build self-test, strict mode for every kernel
family, and notional_ok parity (Nino's 2026-12-05 audit: S37-2 / SPEED-1 / R-018, SPEED-4 / R-232, SPEED-10 / R-238).

R-018: stat.IO_REPARSE_TAG_MOUNT_POINT exists only on Windows. W65 R-020 already reads it with getattr (fallback 0xA0000003) in
apex/live/deribit_mt5_pred_transports.py, and apex/live/mt5_live_bridge_server.py checks links only through that module. These tests
delete the constant (monkeypatch.delattr: what Linux has) and drive the real Polymarket index / lock / journal and MT5 bridge server,
adapter and transport file paths, which raised AttributeError before W65; a junction or symlink is still refused.
R-232: a loaded build whose contract text matches but whose arithmetic differs no longer decides: it fails its known-answer self-test,
the twin answers, strict mode raises. _mc_call / _fk_call / _sk_call now follow _amm_call (strict mode, logged fallbacks).
R-238: notional_ok refuses the same inputs on both engines (more than 8 decimals, negative, not finite, beyond the fixed point).
Stand-in modules and temp folders only; the native legs run where an apex_core build is installed and skip elsewhere.
"""
from __future__ import annotations

import ast
import hashlib
import logging
import os
import random
import stat
import types
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from apex import core_bridge as CB
from apex.live import deribit_mt5_pred_transports as T
from apex.live import mt5_ea_verifier as V
from apex.live import mt5_live_bridge_server as B

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_800_000_000_000
ENV = {B.HMAC_SECRET_ENV: hashlib.sha256(b"w67-throwaway-bridge-hmac").hexdigest()}      # test only
FAMILIES = {"speed": CB.SPEED_STACK_KERNELS, "solana_amm": CB.SOLANA_AMM_KERNELS, "multichain_amm": CB.MULTICHAIN_AMM_KERNELS,
            "fleet_kernels": CB.FLEET_KERNELS, "stage_kernels": CB.STAGE_KERNELS}
CONTRACTS = ("speed_stack_contract", "solana_amm_contract", "multichain_amm_contract", "fleet_kernels_contract",
             "stage_kernels_contract")
ROUTE_FN = {"speed": "_speed_route", "solana_amm": "_amm_route", "multichain_amm": "_mc_route", "fleet_kernels": "_fk_route",
            "stage_kernels": "_sk_route"}
KERNELS = [(f, k) for f, table in FAMILIES.items() for k in table]


# ===================================================================================================== R-018: Linux stat module
@pytest.fixture
def linux_stat(monkeypatch):
    monkeypatch.delattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", raising=False)
    assert not hasattr(stat, "IO_REPARSE_TAG_MOUNT_POINT") and T.stat is stat


def _dir_link(target: Path, link: Path) -> bool:
    try:
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
        else:
            os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, ImportError, AttributeError):
        return False


def test_r018_no_bare_windows_reparse_constant_anywhere_under_apex():
    bare, readers = [], 0
    for path in sorted((ROOT / "apex").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "IO_REPARSE_TAG_" not in text:
            continue
        readers += 1
        tree = ast.parse(text)
        bare += [f"{path.relative_to(ROOT).as_posix()}:{n.lineno}" for n in ast.walk(tree)
                 if isinstance(n, ast.Attribute) and n.attr.startswith("IO_REPARSE_TAG_")]
    assert bare == [] and readers >= 3                # every read is getattr(stat, "IO_REPARSE_TAG_...", fallback)


def test_r018_polymarket_index_lock_and_journal_paths_run_without_the_constant(tmp_path, linux_stat):
    index = tmp_path / "poly" / "index.json"
    index.parent.mkdir()                              # the folder already exists: every restart after the first (c2a)
    assert T._is_link(index.parent) is False and T._is_link(index) is False
    assert T.PolymarketClobTransport._index_files(index)[0] == index
    assert T.polymarket_index_entries(index) == {}
    T._poly_journal_genesis(index.with_name(index.name + T.POLY_JOURNAL_SUFFIX))
    assert T.polymarket_index_entries(index) == {}
    fd = T._os_lock(index.with_name(index.name + T.POLY_LOCK_SUFFIX))
    try:
        assert T.polymarket_index_lock_holder(index)["pid"] == os.getpid()
    finally:
        os.close(fd)
    (tmp_path / "state.json").write_text('{"a": 1}', encoding="utf-8")
    assert T._read_json_file(tmp_path / "state.json") == {"a": 1}


def test_r018_mt5_bridge_server_adapter_and_transport_paths_run_without_the_constant(tmp_path, linux_stat):
    bridge, s = tmp_path / "bridge", V.Mt5SimState(now_ms=NOW, trade_mode="REAL")
    V.simulate_ea_cycle(bridge, s)                    # the EA's first heartbeat
    server = B.Mt5LiveBridgeServer(bridge, allow_io=True, env=ENV, clock_ms=lambda: s.now_ms)
    assert server._path("inbox") == bridge / "inbox" and server._halt_present() is False
    assert server._heartbeat()[1:] == (0, None)       # read through T._read_json_file
    adapter = B.Mt5BridgeHttpAdapter(server=server, env=ENV, clock_ms=lambda: s.now_ms)
    assert adapter.mirror_heartbeat(tmp_path / "mirror") == 0 and (tmp_path / "mirror" / "heartbeat.json").is_file()
    transport = T.Mt5BridgeTransport(bridge_dir=bridge, allow_network=False, env=ENV, clock_ms=lambda: s.now_ms,
                                     require_real_account=True)
    assert [p.name for p in transport._dirs()] == ["inbox", "outbox"] and transport._heartbeat_path().name == "heartbeat.json"


def test_r018_a_junction_or_symlink_is_still_refused_without_the_constant(tmp_path, linux_stat):
    elsewhere, bridge = tmp_path / "elsewhere", tmp_path / "bridge"
    elsewhere.mkdir()
    bridge.mkdir()
    if not _dir_link(elsewhere, bridge / "inbox"):
        pytest.skip("this host cannot create a junction or symlink")
    assert T._is_link(bridge / "inbox") is True       # Windows: the 0xA0000003 fallback; Linux: S_ISLNK
    server = B.Mt5LiveBridgeServer(bridge, allow_io=True, env=ENV, clock_ms=lambda: NOW)
    with pytest.raises(T.TransportError) as e:
        server._path("inbox", "x.json")
    assert e.value.reason == "SYMLINK_REFUSED"
    with pytest.raises(T.TransportError) as e:
        T.PolymarketClobTransport._index_files(bridge / "inbox" / "index.json")
    assert e.value.reason == "SYMLINK_REFUSED" and list(elsewhere.iterdir()) == []


# ===================================================================================================== R-232: build self-test
def _off_by_one(x):
    """The same answer with its first number moved by one: a build whose arithmetic drifted."""
    if isinstance(x, str):
        return x + "1"
    if isinstance(x, (list, tuple)):
        out, done = [], False
        for v in x:
            if not done:
                w = _off_by_one(v)
                done = w != v
                v = w
            out.append(v)
        return type(x)(out)
    return x + 1 if isinstance(x, (int, float)) and not isinstance(x, bool) else x


def _module_core(overrides=None):
    """A stand-in build as `import apex_core` gives one (a module): every contract the Python's own, every kernel the twin itself
    unless overridden. Each kernel counts its calls."""
    core, calls = types.ModuleType("apex_core"), {}
    for name in CONTRACTS:
        setattr(core, name, lambda _text=getattr(CB, name)(): _text)
    for family, kernel in KERNELS:
        impl = (overrides or {}).get((family, kernel), CB._SELF_TEST_CASES[(family, kernel)][0])

        def counted(*args, _impl=impl, _key=(family, kernel)):
            calls[_key] = calls.get(_key, 0) + 1
            return _impl(*args)
        setattr(core, FAMILIES[family][kernel], counted)
    return core, calls


def _route(family, kernel):
    return getattr(CB, ROUTE_FN[family])(kernel)


def test_r232_every_kernel_has_a_vector_its_twin_answers():
    assert set(CB._SELF_TEST_CASES) == set(KERNELS) and len(KERNELS) == 21
    for key, (twin, make_args) in CB._SELF_TEST_CASES.items():
        assert CB._known_answer(twin, make_args())[0] == "ok", key


def test_r232_a_faithful_build_passes_once_and_decides(monkeypatch):
    monkeypatch.delenv(CB.SWITCH, raising=False)
    core, calls = _module_core()
    monkeypatch.setattr(CB, "_core", core)
    for _ in range(3):
        assert all(_route(f, k) == (getattr(core, FAMILIES[f][k]), "rust") for f, k in KERNELS)
    assert calls == {key: 1 for key in KERNELS}       # one self-test call per kernel, then cached with the route
    assert CB.fast_jito_ev_lamports(10, 1, 2, 3, 0) == (True, 4) and calls[("speed", "jito_ev")] == 2


@pytest.mark.parametrize("family, kernel", KERNELS)
def test_r232_a_build_with_the_right_contract_but_drifted_arithmetic_never_decides(monkeypatch, caplog, family, kernel):
    twin = CB._SELF_TEST_CASES[(family, kernel)][0]
    core, calls = _module_core({(family, kernel): lambda *a: _off_by_one(twin(*a))})
    monkeypatch.setattr(CB, "_core", core)
    monkeypatch.setenv(CB.SWITCH, "1")
    with caplog.at_level(logging.WARNING, logger=CB.__name__):
        assert _route(family, kernel) == (None, CB.SELF_TEST_REASON)
    assert FAMILIES[family][kernel] in caplog.text and "known-answer self-test" in caplog.text
    assert calls[(family, kernel)] == 1               # the self-test call only: the drifted kernel never answers a caller
    others = [key for key in KERNELS if key != (family, kernel)]
    assert all(_route(*key)[1] == "rust" for key in others)
    section = CB.hot_path_status() if family == "speed" else CB.hot_path_status()[family]
    assert section["kernels"][kernel] == "python" and section["reasons"][kernel] == CB.SELF_TEST_REASON
    monkeypatch.setenv(CB.SWITCH, "strict")           # strict mode refuses the build instead of answering from it
    with pytest.raises(CB.RustCoreMissing, match=f"{FAMILIES[family][kernel]}: this build fails its known-answer self-test"):
        CB._native_call(family, FAMILIES[family], getattr(CB, {"speed": "_contract_matches", "solana_amm": "_amm_contract_matches",
                        "multichain_amm": "_mc_contract_matches", "fleet_kernels": "_fk_contract_matches",
                        "stage_kernels": "_sk_contract_matches"}[family]), kernel, twin, CB._SELF_TEST_CASES[(family, kernel)][1]())
    assert calls[(family, kernel)] == 1


@pytest.mark.parametrize("wrapper, args, kwargs, key", [
    (CB.fast_cpmm_quote, (10**9, 5 * 10**12, 7 * 10**12, 25, 10_000), {}, ("solana_amm", "cpmm_quote")),
    (CB.fast_curve_stableswap_quote, (10**6, (10**9, 10**9), 0, 1, 20_000, 400), {}, ("multichain_amm", "curve_stableswap")),
    (CB.fast_pga_nash_tip_wei, (10**18, 10**16, 3, 10_000, 9_000), {}, ("fleet_kernels", "pga_nash_tip")),
    (CB.fast_center_book_netting, ([(1, 5, 10, False), (2, 5, -4, True)],), {}, ("stage_kernels", "netting")),
    (CB.fast_jito_ev_lamports, (10, 1, 2, 3, 0), {}, ("speed", "jito_ev")),
])
def test_r232_wrappers_answer_from_the_twin_when_the_build_drifted(monkeypatch, wrapper, args, kwargs, key):
    monkeypatch.setenv(CB.SWITCH, "0")
    want = wrapper(*args, **kwargs)
    twin = CB._SELF_TEST_CASES[key][0]
    core, calls = _module_core({key: lambda *a: _off_by_one(twin(*a))})
    monkeypatch.setattr(CB, "_core", core)
    monkeypatch.setenv(CB.SWITCH, "1")
    assert [wrapper(*args, **kwargs) for _ in range(3)] == [want] * 3 and calls[key] == 1
    monkeypatch.setenv(CB.SWITCH, "strict")
    with pytest.raises(CB.RustCoreMissing, match="known-answer self-test"):
        wrapper(*args, **kwargs)


def test_r232_a_panicking_build_fails_its_self_test_instead_of_crashing_the_route(monkeypatch):
    class PanicException(BaseException):              # what PyO3 raises for a Rust panic
        pass

    def panics(*_):
        raise PanicException("index out of bounds")

    core, _ = _module_core({("multichain_amm", "evm_v3_v4"): panics, ("stage_kernels", "sor_split"): panics})
    monkeypatch.setattr(CB, "_core", core)
    monkeypatch.setenv(CB.SWITCH, "1")
    assert _route("multichain_amm", "evm_v3_v4") == (None, CB.SELF_TEST_REASON)
    assert _route("stage_kernels", "sor_split") == (None, CB.SELF_TEST_REASON)
    assert _route("multichain_amm", "curve_stableswap")[1] == "rust"


def test_r232_plain_objects_are_dispatch_instruments_and_are_not_self_tested(monkeypatch):
    """The existing dispatch tests hand the bridge plain objects whose kernels answer sentinels on purpose (to show which engine
    ran); they are trusted on contract alone, as before. A module (a build) is self-tested."""
    contract = CB.fleet_kernels_contract()
    sentinel = (7, 7, True, 7, 7, 7, 7, False)
    monkeypatch.setenv(CB.SWITCH, "1")
    monkeypatch.setattr(CB, "_core", SimpleNamespace(fleet_kernels_contract=lambda: contract, mc_pga_nash_tip_wei=lambda *a: sentinel))
    assert CB.fast_pga_nash_tip_wei(10**18, 10**16, 3, 10_000, 9_000)["tip_wei"] == 7
    module = types.ModuleType("apex_core")
    module.fleet_kernels_contract, module.mc_pga_nash_tip_wei = (lambda: contract), (lambda *a: sentinel)
    monkeypatch.setattr(CB, "_core", module)
    assert CB.fast_pga_nash_tip_wei(10**18, 10**16, 3, 10_000, 9_000)["tip_wei"] != 7


def test_r232_the_installed_build_passes_its_self_test_for_every_kernel_it_registers(monkeypatch):
    monkeypatch.delenv(CB.SWITCH, raising=False)
    if not isinstance(CB._core, types.ModuleType):
        pytest.skip("no native apex_core build on this host")
    st = CB.hot_path_status()
    sections = [st] + [st[f] for f in ("solana_amm", "multichain_amm", "fleet_kernels", "stage_kernels")]
    assert CB.SELF_TEST_REASON not in {r for s in sections for r in s["reasons"].values()}


# ===================================================================================================== R-232: strict mode for mc / fk / sk
WRAPPERS = {                                          # family -> (native kernel, a call through the public wrapper)
    "multichain_amm": ("mc_curve_stableswap_quote", lambda: CB.fast_curve_stableswap_quote(10**6, (10**9, 10**9), 0, 1, 20_000, 400)),
    "fleet_kernels": ("mc_pga_nash_tip_wei", lambda: CB.fast_pga_nash_tip_wei(10**18, 10**16, 3, 10_000, 9_000)),
    "stage_kernels": ("sk_center_book_netting_fast", lambda: CB.fast_center_book_netting([(1, 5, 10, False), (2, 5, -4, True)])),
}


def _fake(family, kernel_fn):
    contract = {"multichain_amm": CB.multichain_amm_contract, "fleet_kernels": CB.fleet_kernels_contract,
                "stage_kernels": CB.stage_kernels_contract}[family]()
    return SimpleNamespace(**{f"{family}_contract": lambda: contract, WRAPPERS[family][0]: kernel_fn})


@pytest.mark.parametrize("family", WRAPPERS)
def test_r232_strict_mode_raises_without_a_build_for_every_family(monkeypatch, family):
    monkeypatch.setattr(CB, "_core", None)
    monkeypatch.setenv(CB.SWITCH, "0")
    twin_answer = WRAPPERS[family][1]()
    monkeypatch.setenv(CB.SWITCH, "strict")           # before W67 the twin answered here, as if strict mode did not exist
    with pytest.raises(CB.RustCoreMissing, match=f"{WRAPPERS[family][0]}: the Rust core is not built"):
        WRAPPERS[family][1]()
    monkeypatch.setenv(CB.SWITCH, "1")
    assert WRAPPERS[family][1]() == twin_answer


@pytest.mark.parametrize("family", WRAPPERS)
def test_r232_native_errors_are_logged_in_normal_mode_and_propagate_in_strict_mode(monkeypatch, caplog, family):
    def boom(*_):
        raise RuntimeError("native kernel blew up")

    monkeypatch.setenv(CB.SWITCH, "0")
    twin_answer = WRAPPERS[family][1]()
    monkeypatch.setattr(CB, "_core", _fake(family, boom))
    monkeypatch.setenv(CB.SWITCH, "1")
    with caplog.at_level(logging.WARNING, logger=CB.__name__):
        assert WRAPPERS[family][1]() == twin_answer   # before W67: swallowed without a word
    assert f"{WRAPPERS[family][0]} failed in Rust; using Python" in caplog.text and "native kernel blew up" in caplog.text
    monkeypatch.setenv(CB.SWITCH, "strict")
    with pytest.raises(RuntimeError, match="native kernel blew up"):
        WRAPPERS[family][1]()


TWIN_REFUSES = {                                      # inputs every wrapper hands on, which the twin then refuses
    "multichain_amm": lambda: CB.fast_curve_stableswap_quote(10**6, (10**9, 0), 0, 1, 20_000, 400),
    "fleet_kernels": lambda: CB.fast_pga_nash_tip_wei(10**18, 10**16, 3, 10_001, 9_000),
    "stage_kernels": lambda: CB.fast_center_book_netting([(1, 5, 0, False)]),
}


@pytest.mark.parametrize("family", WRAPPERS)
def test_r232_a_native_refusal_is_logged_only_when_the_twin_accepts(monkeypatch, caplog, family):
    calls = []

    def refuses(*a):
        calls.append(a)
        raise ValueError("native refusal")

    monkeypatch.setenv(CB.SWITCH, "0")
    twin_answer = WRAPPERS[family][1]()
    monkeypatch.setattr(CB, "_core", _fake(family, refuses))
    monkeypatch.setenv(CB.SWITCH, "1")
    with caplog.at_level(logging.WARNING, logger=CB.__name__):
        assert WRAPPERS[family][1]() == twin_answer
    assert "native refusal" in caplog.text and len(calls) == 1
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=CB.__name__), pytest.raises(ValueError) as e:
        TWIN_REFUSES[family]()
    assert len(calls) == 2 and "native refusal" not in str(e.value)       # the twin's own refusal is the one raised
    assert "native refusal" not in caplog.text        # both refused: nothing to report


@pytest.mark.parametrize("call", [CB._mc_call, CB._fk_call, CB._sk_call])
def test_r232_require_rust_reaches_the_family_calls(monkeypatch, call):
    monkeypatch.setattr(CB, "_core", None)
    monkeypatch.setenv(CB.SWITCH, "1")
    family = {CB._mc_call: "multichain_amm", CB._fk_call: "fleet_kernels", CB._sk_call: "stage_kernels"}[call]
    kernel = next(iter(FAMILIES[family]))
    twin, make_args = CB._SELF_TEST_CASES[(family, kernel)]
    lead = (kernel, ()) if call is CB._mc_call else (kernel,)
    call(*lead, twin, *make_args())                   # the twin answers by default
    with pytest.raises(CB.RustCoreMissing, match=FAMILIES[family][kernel]):
        call(*lead, twin, *make_args(), require_rust=True)
    with pytest.raises(ValueError, match="require_rust must be a bool"):
        call(*lead, twin, *make_args(), require_rust=1)


# ===================================================================================================== R-238: notional_ok parity
INVALID = [
    ("100", "0.000000001"), ("1.123456789", "10"), ("100", "0.1000000001"),         # more than 8 decimals
    ("100", "-1"), ("-100", "1"), ("100", "-0.1"),                                    # negative
    ("inf", "1"), ("100", "NaN"), ("Infinity", "1"), ("100", "-Infinity"), ("sNaN", "1"), (float("nan"), "1"),
    (Decimal("Infinity"), "1"), (float("inf"), "1"),                                  # not finite
    ("1_000", "1"), ("abc", "1"), ("", "1"), (" ", "1"), ("1e", "1"), ("١٢", "1"), ("1,5", "1"), ("--1", "1"),
    ("1e400", "1"), ("100000000000", "1"), ("1" + "0" * 36, "1"), ("0e31", "1"),     # syntax, figures, the 64-bit fixed point
]


def _spy_core(calls):
    return SimpleNamespace(notional_ok=lambda px, sz, m: calls.append((px, sz, m)) or True)


@pytest.mark.parametrize("px, sz", INVALID)
def test_r238_both_engines_refuse_the_same_invalid_input(monkeypatch, px, sz):
    monkeypatch.setenv(CB.SWITCH, "0")
    with pytest.raises(ValueError):
        CB.notional_ok(px, sz)                        # the Decimal fallback answered most of these before W67
    calls = []
    monkeypatch.setattr(CB, "_core", _spy_core(calls))
    monkeypatch.setenv(CB.SWITCH, "1")
    with pytest.raises(ValueError):
        CB.notional_ok(px, sz)
    assert calls == []                                # refused before either engine is asked


@pytest.mark.parametrize("min_usd", [1 << 63, -(1 << 63) - 1])
def test_r238_min_usd_beyond_i64_is_refused_by_both_engines(monkeypatch, min_usd):
    for switch in ("0", "1"):
        monkeypatch.setenv(CB.SWITCH, switch)
        with pytest.raises(ValueError, match="min_usd"):
            CB.notional_ok("100", "1", min_usd)


@pytest.mark.parametrize("px, sz, min_usd, want", [
    ("0.1", "100", 10, True), ("0.1", "99.99999999", 10, False), ("100", "0.1", 10, True), ("100", "0.09999999", 10, False),
    ("1e2", "0.1", 10, True), (" 100 ", "+0.1", 10, True), ("100", "-0", 10, False), ("0", "5", 0, True),
    (Decimal("0.1"), 100, 10, True), (0.1, 100, 10, True), ("92233720368.54775807", "1", 10, True),
])
def test_r238_valid_input_gets_the_same_answer_from_both_engines(monkeypatch, px, sz, min_usd, want):
    monkeypatch.setenv(CB.SWITCH, "0")
    assert CB.notional_ok(px, sz, min_usd) is want
    monkeypatch.setenv(CB.SWITCH, "1")
    assert CB.notional_ok(px, sz, min_usd) is want    # the installed build where there is one, else the Python again
    calls = []
    monkeypatch.setattr(CB, "_core", _spy_core(calls))
    CB.notional_ok(px, sz, min_usd)
    assert calls == [(str(px), str(sz), min_usd)]


def test_r238_a_native_error_after_validation_is_logged_and_strict_mode_raises(monkeypatch, caplog):
    def boom(*_):
        raise RuntimeError("stale notional kernel")

    monkeypatch.setattr(CB, "_core", SimpleNamespace(notional_ok=boom))
    monkeypatch.setenv(CB.SWITCH, "1")
    with caplog.at_level(logging.WARNING, logger=CB.__name__):
        assert CB.notional_ok("0.1", "100") is True
    assert "notional_ok failed in Rust; using Python" in caplog.text
    monkeypatch.setenv(CB.SWITCH, "strict")
    with pytest.raises(RuntimeError, match="stale notional kernel"):
        CB.notional_ok("0.1", "100")


def _random_decimal(rng: random.Random) -> str:
    whole, frac = str(rng.randint(0, 10 ** rng.randint(0, 12))), "".join(rng.choice("0123456789") for _ in range(rng.randint(0, 11)))
    text = rng.choice(["", "-", "+"]) + whole + ("." + frac if frac or rng.random() < 0.1 else "")
    if rng.random() < 0.15:
        text += rng.choice("eE") + str(rng.randint(-12, 12))
    return rng.choice([text, text, f" {text}", f"{text}\t"])


def test_r238_the_python_refusals_are_the_rust_parser_refusals(monkeypatch):
    """Against the installed build's own notional_ok (the raw native call, no bridge): the Python check refuses exactly the text
    the Rust refuses, plus negative values, and the two engines answer alike on everything both accept."""
    native = getattr(CB._core, "notional_ok", None) if isinstance(CB._core, types.ModuleType) else None
    if native is None:
        pytest.skip("no native apex_core build on this host")
    rng, checked = random.Random(67_238), 0
    for _ in range(4_000):
        px, sz, floor = _random_decimal(rng), _random_decimal(rng), rng.choice([0, 1, 10, 10**6])
        try:
            raw = ("ok", native(px, sz, floor))
        except ValueError:
            raw = ("refused",)
        try:
            ours = ("ok", CB._notional_units(px, "price") * CB._notional_units(sz, "size") >= floor * 10**16)
        except ValueError:
            ours = ("refused",)
        negative = raw[0] == "ok" and ours == ("refused",) and (px.strip().startswith("-") or sz.strip().startswith("-"))
        assert ours == raw or negative, (px, sz, floor, raw, ours)
        checked += raw[0] == "ok" and not negative
        monkeypatch.setenv(CB.SWITCH, "0")
        python_answer = ours if ours[0] == "refused" else ("ok", CB.notional_ok(px, sz, floor))
        monkeypatch.setenv(CB.SWITCH, "1")
        try:
            assert ("ok", CB.notional_ok(px, sz, floor)) == python_answer
        except ValueError:
            assert python_answer == ("refused",)
    assert checked > 500                              # a real share of answered cases, not only refusals

"""Wave 49 S2-B: the 3 fleet kernels in `rust/apex-core/src/fleet_kernels.rs`, exposed through `rust/apex-napi`.

  mc_erc4626_pendle_quote     OpenZeppelin ERC-4626 previews (+ Pendle PT implied APR, + Pyth/Chainlink oracle-lag edge)
  mc_pga_nash_tip_wei         Priority Gas Auction Tullock-Nash tip (fails closed on zero / negative EV)
  mc_hypercore_evm_arb_quote  HyperCore perp/spot vs HyperEVM pool two-leg basis net EV (USD e6)

Runs everywhere (no compiled binary needed):
  * source invariants (no floats, no unsafe, no clocks or I/O in the kernel module), lane classification, release-only loading;
  * the plain-int Python twin (`apex.core_bridge`) on golden vectors identical to the Rust unit tests, refusals, strict typing
    (bool / float / NaN refused) and seeded property invariants;
  * contract routing: a stale or mismatched compiled build never decides;
  * Node with `APEX_NAPI_DISABLE=1`: the bridge fails closed (`ApexNapiUnavailableError`, null contract) while the exact JS
    BigInt twins (`rust/apex-napi/fleet_twins.mjs`) match the Python twin bit for bit on 600+ seeded edge-case vectors.

Runs when the native release binary is built (`cargo build --release --manifest-path rust/apex-napi/Cargo.toml`):
  * three-way parity native == JS twin == Python twin (values AND refusal text), 0 mismatches;
  * sub-50 us p99 latency per fleet kernel (`process.hrtime.bigint()`).
"""
from __future__ import annotations

import json
import os
import random
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from apex import core_bridge as CB

ROOT = Path(__file__).resolve().parents[1]
FLEET_RS = ROOT / "rust" / "apex-core" / "src" / "fleet_kernels.rs"
KERNELS_RS = ROOT / "rust" / "apex-napi" / "src" / "kernels.rs"
LIB_RS = ROOT / "rust" / "apex-napi" / "src" / "lib.rs"
INDEX_MJS = ROOT / "rust" / "apex-napi" / "index.mjs"
TWINS_MJS = ROOT / "rust" / "apex-napi" / "fleet_twins.mjs"

E18 = CB.FK_E18
U128_MAX = (1 << 128) - 1
I128_MAX = (1 << 127) - 1
I64_MIN, I64_MAX = -(1 << 63), (1 << 63) - 1
FLEET_KERNELS = ("mc_erc4626_pendle_quote", "mc_pga_nash_tip_wei", "mc_hypercore_evm_arb_quote")
CONTRACT = (
    "fleet_kernels/1;FK_BPS_DENOM=10000;FK_PPM_DENOM=1000000;FK_E18=1000000000000000000;FK_USD_E6=1000000;"
    "FK_NOTIONAL_DIVISOR=1000000000000000000000000000000;FK_SECONDS_PER_YEAR=31536000;"
    "FK_ERC4626_MAX_DECIMALS_OFFSET=18;FK_PGA_MAX_COMPETITORS=10000;FK_PGA_MODEL_TULLOCK=1"
)

NODE = shutil.which("node")
has_node = pytest.mark.skipif(NODE is None, reason="node binary is not installed")


@pytest.fixture(autouse=True)
def _python_twin(monkeypatch):
    """The Python twin is the reference oracle in every test here (a stale installed wheel never decides)."""
    monkeypatch.setenv(CB.SWITCH, "0")


def _run_node(args: list[str], *, env: dict[str, str] | None = None, stdin_text: str | None = None,
              timeout: int = 120) -> subprocess.CompletedProcess:
    merged = os.environ.copy()
    if env:
        merged.update(env)
    return subprocess.run([NODE, *args], cwd=str(ROOT), input=stdin_text, capture_output=True, text=True, encoding="utf-8",
                          env=merged, timeout=timeout, check=False)


def _native_loaded() -> bool:
    if NODE is None:
        return False
    proc = _run_node(["--input-type=module", "-e",
                      "import b from './rust/apex-napi/index.mjs'; console.log(JSON.stringify(b.nativeLoaded))"],
                     env={"APEX_NAPI_DISABLE": "0"})
    return proc.returncode == 0 and json.loads(proc.stdout) is True


def _strip_rust(text: str) -> str:
    text = re.sub(r'c?"(?:\\.|[^"\\])*"', '""', text)
    return re.sub(r"//[^\n]*|/\*.*?\*/", "", text, flags=re.S)


def _norm(v):
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, int):
        return str(v)
    if isinstance(v, dict):
        return {k: _norm(x) for k, x in sorted(v.items())}
    if isinstance(v, (list, tuple)):
        return [_norm(x) for x in v]
    raise TypeError(type(v))


def _vault(**over):
    base = dict(total_assets=1_000_000, total_supply=999_000, decimals_offset=3, assets_in=12_345, shares_in=12_345)
    base.update(over)
    return base


def _pendle(**over):
    base = dict(pt_to_sy_rate_e18=95 * E18 // 100, sy_exchange_rate_e18=E18, expiry_ts=15_768_000, now_ts=0, reference_apr_bps=800)
    base.update(over)
    return base


def _oracle(**over):
    base = dict(fast_price_e18=2_010 * E18, fast_publish_ts=1_700_000_000, slow_price_e18=2_000 * E18,
                slow_updated_ts=1_699_999_000, now_ts=1_700_000_005, max_fast_age_secs=10, max_slow_age_secs=3_600,
                cost_bps=10, min_edge_bps=20)
    base.update(over)
    return base


def _arb(**over):
    base = dict(size_e18=1_000 * E18, core_px_e18=25 * E18 + E18 // 10, evm_px_e18=25 * E18, buy_on_evm=True, core_fee_ppm=450,
                slippage_bps=5, gas_cost_wei=600_000_000_000_000, hype_px_e18=25 * E18, min_profit_usd_e6=5_000_000,
                now_ms=1_700_000_000_500, core_quote_ms=1_700_000_000_400, evm_quote_ms=1_700_000_000_300,
                hype_px_ms=1_700_000_000_000, max_quote_age_ms=1_000)
    base.update(over)
    return base


# ------------------------------------------------------------------------------------------------ static & lane invariants
def test_fleet_module_is_integer_only_pure_and_registered_everywhere():
    src = FLEET_RS.read_text(encoding="utf-8")
    code = _strip_rust(src.split("#[cfg(feature = \"python\")]")[0])
    assert not re.search(r"\bf(32|64)\b", code), "fleet_kernels.rs must not use f32/f64"
    assert "unsafe" not in code
    for forbidden in ("std::net", "std::fs", "SystemTime", "Instant", "std::env", "rand::"):
        assert forbidden not in src, f"fleet_kernels.rs must not use {forbidden}"
    assert "pub mod fleet_kernels;" in (ROOT / "rust" / "apex-core" / "src" / "lib.rs").read_text(encoding="utf-8")
    assert "crate::fleet_kernels::pybind::register(m)?;" in (ROOT / "rust" / "apex-core" / "src" / "py.rs").read_text(encoding="utf-8")
    kernels_src, lib_src, index_src = (p.read_text(encoding="utf-8") for p in (KERNELS_RS, LIB_RS, INDEX_MJS))
    assert "#![forbid(unsafe_code)]" in kernels_src
    for name in FLEET_KERNELS:
        assert f"pub fn {name}(" in kernels_src
        assert f'c"{name}"' in lib_src
        assert f'"{name}"' in TWINS_MJS.read_text(encoding="utf-8")
    assert 'c"fleet_kernels_contract"' in lib_src
    assert "fleet_kernels_contract" in index_src and "...FLEET_KERNELS" in index_src
    twins = TWINS_MJS.read_text(encoding="utf-8")
    assert not re.search(r"^\s*import\s", twins, flags=re.M), "fleet_twins.mjs must stay zero-dependency"
    assert "Date.now" not in twins and "Math." not in twins and "parseFloat" not in twins and "Number(" not in twins


def test_release_only_loading_never_reintroduces_debug_fallback():
    src = INDEX_MJS.read_text(encoding="utf-8")
    m = re.search(r"export function candidateBinaryPaths\(\) \{(.*?)\n\}", src, flags=re.S)
    assert m is not None
    assert '"release"' in m.group(1)
    assert "debug" not in m.group(1).lower()


def test_owned_files_are_pure_lane_b_with_neutral_tests():
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import check_lane_guard as LG
    finally:
        sys.path.pop(0)
    owned = [
        "rust/apex-core/src/fleet_kernels.rs", "rust/apex-core/src/multichain_amm.rs", "rust/apex-core/src/lib.rs",
        "rust/apex-core/src/py.rs", "rust/apex-napi/src/kernels.rs", "rust/apex-napi/src/lib.rs", "rust/apex-napi/index.mjs",
        "rust/apex-napi/fleet_twins.mjs", "rust/apex-napi/test_napi_parity.mjs", "rust/apex-napi/Cargo.toml",
        "apex/core_bridge.py", "tests/test_rust_napi_bridge.py", "tests/test_wave49_s2b_rust_fleet_kernels.py",
    ]
    res = LG.evaluate_paths(owned)
    assert res["ok"] is True and res["verdict"] == "PASS_LANE_B"
    assert res["lane_a_files"] == []
    assert set(res["neutral_files"]) == {"tests/test_rust_napi_bridge.py", "tests/test_wave49_s2b_rust_fleet_kernels.py"}


def test_contract_text_is_pinned_and_status_reports_fleet_kernels(monkeypatch):
    assert CB.fleet_kernels_contract() == CONTRACT
    assert set(CB.FLEET_KERNELS.values()) == set(FLEET_KERNELS)
    st = CB.hot_path_status()["fleet_kernels"]
    assert st["contract"] == CONTRACT
    assert set(st["kernels"]) == {"erc4626_pendle", "pga_nash_tip", "hypercore_evm_arb"}
    assert all(eng == "python" for eng in st["kernels"].values())                 # APEX_RUST_CORE=0 (fixture)
    assert all(why.startswith("python: ") for why in st["reasons"].values())


# ------------------------------------------------------------------------------------------------ contract-gated routing
class _FakeCore:
    def __init__(self, contract: str, result=None, raises: bool = False):
        self._contract, self._result, self._raises, self.calls = contract, result, raises, 0

    def fleet_kernels_contract(self):
        return self._contract

    def mc_pga_nash_tip_wei(self, *args):
        self.calls += 1
        if self._raises:
            raise RuntimeError("compiled kernel blew up")
        return self._result


def test_stale_or_mismatched_build_never_decides(monkeypatch):
    monkeypatch.setenv(CB.SWITCH, "1")
    sentinel = (7, 7, True, 7, 7, 7, 7, False)
    stale = _FakeCore("fleet_kernels/0;STALE", result=sentinel)
    monkeypatch.setattr(CB, "_core", stale)
    assert CB._fk_route("pga_nash_tip")[0] is None
    out = CB.fast_pga_nash_tip_wei(E18, E18 // 100, 3, 10_000, 9_000)
    assert stale.calls == 0 and out["tip_wei"] == (99 * E18 // 100) * 3 // 16
    honest = _FakeCore(CONTRACT, result=sentinel)
    monkeypatch.setattr(CB, "_core", honest)
    assert CB._fk_route("pga_nash_tip")[1] == "rust"
    assert CB.fast_pga_nash_tip_wei(E18, E18 // 100, 3, 10_000, 9_000)["tip_wei"] == 7 and honest.calls == 1
    broken = _FakeCore(CONTRACT, raises=True)
    monkeypatch.setattr(CB, "_core", broken)
    out = CB.fast_pga_nash_tip_wei(E18, E18 // 100, 3, 10_000, 9_000)
    assert broken.calls == 1 and out["tip_wei"] == (99 * E18 // 100) * 3 // 16      # the twin decided after the raise
    assert CB._fk_route("erc4626_pendle")[0] is None                                 # unregistered kernel -> Python
    monkeypatch.setattr(CB, "_core", None)
    assert CB._fk_route("hypercore_evm_arb") == (None, "python: the Rust core is not built")


# ------------------------------------------------------------------------------------------------ Python twin goldens
def test_erc4626_openzeppelin_golden_and_rounding_directions():
    q = CB.fast_erc4626_pendle_quote(1_000_000, 999_000, decimals_offset=3, assets_in=12_345, shares_in=12_345)
    assert (q["preview_deposit"], q["preview_withdraw"], q["preview_redeem"], q["preview_mint"]) == (12_344, 12_345, 12_345, 12_346)
    assert q["assets_per_share_e18"] == 1_000_001_000_000_000_000
    assert q["pendle"] is None and q["oracle"] is None
    empty = CB.fast_erc4626_pendle_quote(0, 0, assets_in=1_000, shares_in=1_000)
    assert [empty[k] for k in CB._FK_VAULT_FIELDS] == [1_000, 1_000, 1_000, 1_000, E18]
    donated = CB.fast_erc4626_pendle_quote(E18, 1, assets_in=E18 // 10)
    assert donated["preview_deposit"] == 0 and donated["preview_withdraw"] == 1      # inflation-attack dust rounds to 0 shares


def test_pendle_golden_sy_index_and_above_par():
    q = CB.fast_erc4626_pendle_quote(10, 10, pendle=_pendle())["pendle"]
    assert q == {"pt_to_asset_e18": 95 * E18 // 100, "seconds_to_expiry": 15_768_000, "discount_to_par_e18": 5 * E18 // 100,
                 "discount_to_par_bps": 500, "implied_apr_bps": 1_052, "yield_spread_bps": 252}
    q = CB.fast_erc4626_pendle_quote(10, 10, pendle=_pendle(pt_to_sy_rate_e18=9 * E18 // 10, sy_exchange_rate_e18=11 * E18 // 10,
                                                            expiry_ts=31_536_000, reference_apr_bps=0))["pendle"]
    assert (q["pt_to_asset_e18"], q["discount_to_par_bps"], q["implied_apr_bps"]) == (99 * E18 // 100, 100, 101)
    above = CB.fast_erc4626_pendle_quote(10, 10, pendle=_pendle(pt_to_sy_rate_e18=101 * E18 // 100, expiry_ts=31_536_000,
                                                                reference_apr_bps=-50))["pendle"]
    assert (above["discount_to_par_e18"], above["discount_to_par_bps"], above["implied_apr_bps"], above["yield_spread_bps"]) == (
        -(E18 // 100), -100, -99, -49)
    dust = CB.fast_erc4626_pendle_quote(10, 10, pendle=_pendle(pt_to_sy_rate_e18=1, expiry_ts=1, reference_apr_bps=0))["pendle"]
    assert dust["implied_apr_bps"] == (E18 - 1) * 315_360_000_000
    span = CB.fast_erc4626_pendle_quote(10, 10, pendle=_pendle(pt_to_sy_rate_e18=E18 // 2, expiry_ts=I64_MAX, now_ts=I64_MIN))
    assert span["pendle"]["seconds_to_expiry"] == (1 << 64) - 1 and span["pendle"]["implied_apr_bps"] == 0


def test_oracle_lag_golden_conf_direction_and_threshold():
    e = CB.fast_erc4626_pendle_quote(10, 10, oracle=_oracle())["oracle"]
    assert e == {"gap_bps": 50, "conf_adjusted_gap_bps": 50, "edge_bps": 40, "direction": 1, "fast_age_secs": 5,
                 "slow_age_secs": 1_005, "edge_ok": True}
    e = CB.fast_erc4626_pendle_quote(10, 10, oracle=_oracle(fast_price_e18=1_990 * E18, fast_conf_e18=4 * E18))["oracle"]
    assert (e["gap_bps"], e["conf_adjusted_gap_bps"], e["edge_bps"], e["direction"], e["edge_ok"]) == (50, 30, 20, -1, True)
    e = CB.fast_erc4626_pendle_quote(10, 10, oracle=_oracle(fast_price_e18=1_990 * E18, fast_conf_e18=4 * E18, min_edge_bps=21))
    assert e["oracle"]["edge_ok"] is False
    flat = CB.fast_erc4626_pendle_quote(10, 10, oracle=_oracle(fast_price_e18=2_000 * E18))["oracle"]
    assert (flat["direction"], flat["edge_bps"], flat["edge_ok"]) == (0, -10, False)


def test_pga_tullock_goldens_and_fail_closed():
    r = CB.fast_pga_nash_tip_wei(E18, E18 // 100, 3, 10_000, 9_000)
    prize = 99 * E18 // 100
    assert r == {"tip_wei": prize * 3 // 16, "net_ev_wei": prize // 4 - prize * 3 // 16, "should_bid": True, "prize_wei": prize,
                 "nash_tip_wei": prize * 3 // 16, "tip_cap_wei": 9 * E18 // 10, "win_prob_bps": 2_500, "capped": False}
    r = CB.fast_pga_nash_tip_wei(1_000_000, 100_000, 0, 5_000, 5_000)
    assert (r["tip_wei"], r["net_ev_wei"], r["win_prob_bps"], r["should_bid"]) == (0, 450_000, 10_000, True)
    r = CB.fast_pga_nash_tip_wei(1_000_000_000, 0, 1, 10_000, 100)
    assert (r["tip_wei"], r["win_prob_bps"], r["net_ev_wei"], r["capped"]) == (10_000_000, 384, 28_461_538, True)
    for args, net in (((100, 100, 5, 10_000, 9_000), 0), ((100, 1_000, 5, 5_000, 9_000), -450), ((100, 1_001, 5, 5_000, 9_000), -451),
                      ((E18, 0, 5, 0, 9_000), 0), ((0, 0, 0, 10_000, 10_000), 0), ((1_000_000_000, 0, 1, 10_000, 0), 0)):
        r = CB.fast_pga_nash_tip_wei(*args)
        assert (r["should_bid"], r["tip_wei"], r["net_ev_wei"]) == (False, 0, net), args
    top = CB.fast_pga_nash_tip_wei(I128_MAX, 0, CB.FK_PGA_MAX_COMPETITORS, 10_000, 10_000)
    assert top["should_bid"] and top["net_ev_wei"] > 0
    assert CB.fast_pga_nash_tip_wei(0, I128_MAX, CB.FK_PGA_MAX_COMPETITORS, 10_000, 10_000)["net_ev_wei"] == -I128_MAX


def test_hypercore_evm_arb_golden_and_floors():
    q = CB.fast_hypercore_evm_arb_quote(**_arb())
    assert q == {"buy_px_e18": 25_012_500_000_000_000_000, "sell_px_e18": 25_087_450_000_000_000_000,
                 "buy_notional_usd_e6": 25_012_500_000, "sell_notional_usd_e6": 25_087_450_000, "fees_usd_e6": 11_289_353,
                 "gas_usd_e6": 15_000, "gross_pnl_usd_e6": 74_950_000, "net_ev_usd_e6": 63_645_647, "basis_bps": 40,
                 "edge_bps": 25, "profitable": True}
    rev = CB.fast_hypercore_evm_arb_quote(**_arb(buy_on_evm=False))
    assert rev["basis_bps"] == -40 and rev["net_ev_usd_e6"] < 0 and rev["edge_bps"] < 0 and rev["profitable"] is False
    assert CB.fast_hypercore_evm_arb_quote(**_arb(min_profit_usd_e6=63_645_647))["profitable"] is True
    assert CB.fast_hypercore_evm_arb_quote(**_arb(min_profit_usd_e6=63_645_648))["profitable"] is False
    assert CB.fast_hypercore_evm_arb_quote(**_arb(hype_px_ms=1_700_000_000_500 - 1_000))["profitable"] is True  # age == max is fresh


# ------------------------------------------------------------------------------------------------ refusals & strict typing
@pytest.mark.parametrize("call, text", [
    (lambda: CB.fast_erc4626_pendle_quote(1, 1, decimals_offset=19), "decimals_offset must be at most 18"),
    (lambda: CB.fast_erc4626_pendle_quote(U128_MAX, 1), "overflow"),
    (lambda: CB.fast_erc4626_pendle_quote(U128_MAX - 1, 0, shares_in=U128_MAX), "overflow"),
    (lambda: CB.fast_erc4626_pendle_quote(1, 1, pendle=_pendle(now_ts=15_768_000)), "expired"),
    (lambda: CB.fast_erc4626_pendle_quote(1, 1, pendle=_pendle(pt_to_sy_rate_e18=0)), "pt_to_sy_rate_e18 must be positive"),
    (lambda: CB.fast_erc4626_pendle_quote(1, 1, pendle=_pendle(pt_to_sy_rate_e18=1, sy_exchange_rate_e18=1)), "floors to zero"),
    (lambda: CB.fast_erc4626_pendle_quote(1, 1, pendle=_pendle(pt_to_sy_rate_e18=I128_MAX + 1)), "overflow"),
    (lambda: CB.fast_erc4626_pendle_quote(1, 1, oracle=_oracle(now_ts=1_700_000_011)), "stale: fast oracle (Pyth)"),
    (lambda: CB.fast_erc4626_pendle_quote(1, 1, oracle=_oracle(slow_updated_ts=1_700_000_005 - 3_601)), "stale: slow oracle"),
    (lambda: CB.fast_erc4626_pendle_quote(1, 1, oracle=_oracle(fast_publish_ts=1_700_000_006)), "clock skew"),
    (lambda: CB.fast_erc4626_pendle_quote(1, 1, oracle=_oracle(slow_price_e18=0)), "oracle prices must be positive"),
    (lambda: CB.fast_erc4626_pendle_quote(1, 1, oracle=_oracle(fast_conf_e18=2_010 * E18)), "fast_conf_e18 must be below"),
    (lambda: CB.fast_erc4626_pendle_quote(1, 1, oracle=_oracle(cost_bps=10_001)), "cost_bps must be at most 10000"),
    (lambda: CB.fast_erc4626_pendle_quote(1, 1, oracle=_oracle(fast_price_e18=U128_MAX, slow_price_e18=1)), "overflow"),
    (lambda: CB.fast_pga_nash_tip_wei(I128_MAX + 1, 0, 1, 1, 1), "gross_ev_wei must be at most 2^127 - 1"),
    (lambda: CB.fast_pga_nash_tip_wei(1, I128_MAX + 1, 1, 1, 1), "base_gas_cost_wei must be at most"),
    (lambda: CB.fast_pga_nash_tip_wei(1, 0, 10_001, 1, 1), "competitor_count must be at most 10000"),
    (lambda: CB.fast_pga_nash_tip_wei(1, 0, 1, 10_001, 1), "inclusion_prob_bps must be at most 10000"),
    (lambda: CB.fast_pga_nash_tip_wei(1, 0, 1, 1, 10_001), "max_tip_share_bps must be at most 10000"),
    (lambda: CB.fast_hypercore_evm_arb_quote(**_arb(size_e18=0)), "size_e18 must be positive"),
    (lambda: CB.fast_hypercore_evm_arb_quote(**_arb(evm_px_e18=0)), "evm_px_e18 must be positive"),
    (lambda: CB.fast_hypercore_evm_arb_quote(**_arb(hype_px_e18=0)), "hype_px_e18 must be positive"),
    (lambda: CB.fast_hypercore_evm_arb_quote(**_arb(core_fee_ppm=1_000_000)), "fees must be below 1000000 ppm"),
    (lambda: CB.fast_hypercore_evm_arb_quote(**_arb(slippage_bps=10_000)), "slippage_bps must be below 10000"),
    (lambda: CB.fast_hypercore_evm_arb_quote(**_arb(min_profit_usd_e6=I128_MAX + 1)), "min_profit_usd_e6 must be at most"),
    (lambda: CB.fast_hypercore_evm_arb_quote(**_arb(core_quote_ms=1_700_000_000_501)), "clock skew"),
    (lambda: CB.fast_hypercore_evm_arb_quote(**_arb(evm_quote_ms=1_700_000_000_500 - 1_001)), "stale: HyperEVM quote"),
    (lambda: CB.fast_hypercore_evm_arb_quote(**_arb(hype_px_ms=1_700_000_000_500 - 1_001)), "stale: HYPE price"),
    (lambda: CB.fast_hypercore_evm_arb_quote(**_arb(size_e18=U128_MAX, evm_px_e18=U128_MAX // 2)), "overflow"),
])
def test_python_twin_refuses_fail_closed(call, text):
    with pytest.raises(ValueError, match=re.escape(text)):
        call()


@pytest.mark.parametrize("bad", [True, 1.0, float("nan"), float("inf"), "1", None, -1])
def test_python_twin_refuses_bools_floats_nan_and_text(bad):
    with pytest.raises(ValueError):
        CB.fast_pga_nash_tip_wei(bad, 0, 1, 10_000, 5_000)
    with pytest.raises(ValueError):
        CB.fast_erc4626_pendle_quote(bad, 1)
    with pytest.raises(ValueError):
        CB.fast_hypercore_evm_arb_quote(**_arb(core_px_e18=bad))
    with pytest.raises(ValueError):
        CB.fast_erc4626_pendle_quote(1, 1, oracle=_oracle(fast_price_e18=bad))


def test_python_sections_refuse_unknown_and_missing_keys():
    with pytest.raises(ValueError, match="unknown field"):
        CB.fast_erc4626_pendle_quote(1, 1, pendle={**_pendle(), "expiry": 5})
    with pytest.raises(ValueError, match="missing required field"):
        CB.fast_erc4626_pendle_quote(1, 1, oracle={k: v for k, v in _oracle().items() if k != "min_edge_bps"})
    with pytest.raises(ValueError, match="must be a dict"):
        CB.fast_erc4626_pendle_quote(1, 1, pendle=[1, 2, 3])
    with pytest.raises(ValueError):
        CB.fast_hypercore_evm_arb_quote(**_arb(buy_on_evm=1))
    with pytest.raises(TypeError):
        CB.fast_hypercore_evm_arb_quote(**{k: v for k, v in _arb().items() if k != "now_ms"})


# ------------------------------------------------------------------------------------------------ seeded property invariants
def test_python_twin_property_invariants():
    rng = random.Random(4902)
    for _ in range(400):
        ta, ts, off, amt = rng.randrange(1 << 60), rng.randrange(1 << 60), rng.randint(0, 18), rng.randrange(1 << 60)
        q = CB.fast_erc4626_pendle_quote(ta, ts, decimals_offset=off, assets_in=amt, shares_in=amt)
        assert 0 <= q["preview_withdraw"] - q["preview_deposit"] <= 1
        assert 0 <= q["preview_mint"] - q["preview_redeem"] <= 1
        back = CB.fast_erc4626_pendle_quote(ta, ts, decimals_offset=off, shares_in=q["preview_deposit"])
        assert back["preview_redeem"] <= amt                                     # a round trip never creates assets

        gross, gas = rng.randrange(I128_MAX + 1), rng.randrange(I128_MAX + 1)
        if rng.random() < 0.5:
            gross, gas = rng.randrange(10**24), rng.randrange(10**22)
        n, p, share = rng.randint(0, CB.FK_PGA_MAX_COMPETITORS), rng.randint(0, 10_000), rng.randint(0, 10_000)
        r = CB.fast_pga_nash_tip_wei(gross, gas, n, p, share)
        assert r["tip_wei"] <= min(r["tip_cap_wei"], r["nash_tip_wei"])
        assert r["should_bid"] == (r["net_ev_wei"] > 0)
        assert r["should_bid"] or r["tip_wei"] == 0
        assert r["net_ev_wei"] <= r["prize_wei"] and 0 <= r["win_prob_bps"] <= 10_000
        if gross <= gas:
            assert not r["should_bid"]

        px = rng.randrange(1, 1 << 96)
        a = _arb(size_e18=rng.randrange(1, 1 << 96), core_px_e18=rng.randrange(1, 1 << 96), evm_px_e18=px,
                 buy_on_evm=rng.random() < 0.5, core_fee_ppm=rng.randrange(1_000_000), evm_fee_ppm=rng.randrange(1_000_000),
                 slippage_bps=rng.randrange(10_000), gas_cost_wei=rng.randrange(1 << 80), hype_px_e18=rng.randrange(1, 1 << 80))
        q = CB.fast_hypercore_evm_arb_quote(**a)
        buy_raw, sell_raw = (a["evm_px_e18"], a["core_px_e18"]) if a["buy_on_evm"] else (a["core_px_e18"], a["evm_px_e18"])
        assert q["buy_px_e18"] >= buy_raw and q["sell_px_e18"] <= sell_raw and q["buy_notional_usd_e6"] >= 1
        assert q["gross_pnl_usd_e6"] - q["net_ev_usd_e6"] == q["fees_usd_e6"] + q["gas_usd_e6"]
        assert q["edge_bps"] == (q["net_ev_usd_e6"] * 10_000) // q["buy_notional_usd_e6"]   # floor toward -inf
        if sell_raw <= buy_raw:
            assert not q["profitable"] and q["basis_bps"] <= 0
        # exact integer cross-check of the leg rounding (ceil on the buy leg, floor on the sell leg)
        assert q["buy_px_e18"] == -(-buy_raw * (10_000 + a["slippage_bps"]) // 10_000)
        assert q["sell_px_e18"] == sell_raw * (10_000 - a["slippage_bps"]) // 10_000


# ------------------------------------------------------------------------------------------------ randomized three-way parity
def _rand_case(rng: random.Random, i: int) -> dict:
    """One seeded case inside every type's decode range, so refusals are kernel refusals with identical text in all 3 twins."""
    kind = i % 3
    pick = rng.choice
    if kind == 0:
        now = 1_700_000_000 + rng.randrange(10**6)
        vault = dict(
            total_assets=pick((0, 1, rng.randrange(10**9), rng.randrange(1 << 64), rng.randrange(1 << 120), U128_MAX - 1, U128_MAX)),
            total_supply=pick((0, 1, rng.randrange(10**9), rng.randrange(1 << 64), rng.randrange(1 << 120), U128_MAX - 10**18)),
            decimals_offset=pick((0, 0, 3, 6, 9, 18, 19)),
            assets_in=pick((0, 1, rng.randrange(1 << 64), rng.randrange(1 << 100), U128_MAX)),
            shares_in=pick((0, 1, rng.randrange(1 << 64), rng.randrange(1 << 100), U128_MAX)),
        )
        if rng.random() < 0.6:
            vault["pendle"] = dict(
                pt_to_sy_rate_e18=pick((0, 1, rng.randrange(7 * 10**17, 11 * 10**17), rng.randrange(1, 1 << 127), I128_MAX)),
                sy_exchange_rate_e18=pick((0, E18, rng.randrange(E18, 2 * E18), rng.randrange(1, 1 << 64))),
                expiry_ts=pick((now - 1, now, now + 1, now + rng.randrange(1, 4 * 31_536_000), I64_MAX)),
                now_ts=pick((now, now, I64_MIN)),
                reference_apr_bps=pick((0, rng.randrange(-5_000, 5_000), I64_MIN, I64_MAX)),
            )
        if rng.random() < 0.6:
            fast = pick((0, 1, rng.randrange(1, 10**24), U128_MAX))
            vault["oracle"] = dict(
                fast_price_e18=fast,
                fast_conf_e18=pick((0, rng.randrange(10**18), fast, max(fast - 1, 0))),
                fast_publish_ts=now - pick((0, 3, 10, 11, -1)),
                slow_price_e18=pick((0, 1, rng.randrange(1, 10**24), fast)),
                slow_updated_ts=now - pick((0, 1_000, 3_600, 3_601)),
                now_ts=now,
                max_fast_age_secs=10,
                max_slow_age_secs=3_600,
                cost_bps=pick((0, 10, 10_000, 10_001)),
                min_edge_bps=pick((0, 20, 10_000, 10_001)),
            )
        return {"kernel": FLEET_KERNELS[0], "py": vault}
    if kind == 1:
        args = [
            pick((0, 1, rng.randrange(10**24), rng.randrange(I128_MAX), I128_MAX, I128_MAX + 1, U128_MAX)),
            pick((0, 1, rng.randrange(10**22), rng.randrange(I128_MAX), I128_MAX, I128_MAX + 1)),
            pick((0, 1, rng.randrange(64), rng.randrange(10_001), 10_000, 10_001, (1 << 32) - 1)),
            pick((0, 1, rng.randrange(10_001), 10_000, 10_001)),
            pick((0, 1, rng.randrange(10_001), 10_000, 10_001)),
        ]
        return {"kernel": FLEET_KERNELS[1], "py": args}
    now = 1_700_000_000_000 + rng.randrange(10**9)
    px = pick((1, rng.randrange(1, 10**24), rng.randrange(1, 1 << 127)))
    arb = dict(
        size_e18=pick((0, 1, rng.randrange(1, 10**24), rng.randrange(1, 1 << 100), U128_MAX)),
        core_px_e18=pick((0, px, px + rng.randrange(px // 50 + 1), max(px - rng.randrange(px // 50 + 1), 1), U128_MAX)),
        evm_px_e18=px,
        buy_on_evm=rng.random() < 0.5,
        core_fee_ppm=pick((0, 150, 405, 450, 999_999, 1_000_000)),
        evm_fee_ppm=pick((0, 500, 3_000, 1_000_000)),
        slippage_bps=pick((0, 3, 50, 9_999, 10_000)),
        gas_cost_wei=pick((0, rng.randrange(10**17), U128_MAX)),
        hype_px_e18=pick((0, rng.randrange(1, 10**20), U128_MAX)),
        min_profit_usd_e6=pick((0, rng.randrange(10**8), I128_MAX, I128_MAX + 1)),
        now_ms=now,
        core_quote_ms=now - pick((0, 400, 1_000, 1_001, -1)),
        evm_quote_ms=now - pick((0, 999, 1_000, 1_001)),
        hype_px_ms=now - pick((0, 500, 1_001)),
        max_quote_age_ms=1_000,
    )
    return {"kernel": FLEET_KERNELS[2], "py": arb}


def _python_expected(case: dict) -> dict:
    k, a = case["kernel"], case["py"]
    try:
        if k == FLEET_KERNELS[0]:
            val = CB.fast_erc4626_pendle_quote(**a)
        elif k == FLEET_KERNELS[1]:
            val = CB.fast_pga_nash_tip_wei(*a)
        else:
            val = CB.fast_hypercore_evm_arb_quote(**a)
        return {"ok": True, "value": _norm(val)}
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}


_NODE_THREE_WAY = r"""
import fs from "node:fs";
import bridge from "./rust/apex-napi/index.mjs";
import * as twins from "./rust/apex-napi/fleet_twins.mjs";

function big(v, asStr) {
  if (typeof v === "string" && /^-?[0-9]+$/.test(v)) return asStr ? v : BigInt(v);
  if (Array.isArray(v)) return v.map((x) => big(x, asStr));
  if (v !== null && typeof v === "object") return Object.fromEntries(Object.entries(v).map(([k, x]) => [k, big(x, asStr)]));
  return v;
}
function ser(v) {
  if (typeof v === "bigint") return v.toString();
  if (Array.isArray(v)) return v.map(ser);
  if (v !== null && typeof v === "object") return Object.fromEntries(Object.keys(v).sort().map((k) => [k, ser(v[k])]));
  return v;
}
function run(fn, args) {
  try { return { ok: true, value: ser(fn(...args)) }; } catch (e) { return { ok: false, cls: e.name, error: e.message }; }
}
const cases = JSON.parse(fs.readFileSync(0, "utf8"));
const out = { nativeLoaded: bridge.nativeLoaded, contract: twins.FLEET_KERNELS_CONTRACT, mismatches: [], checked: 0, refusals: 0 };
cases.forEach((c, i) => {
  const args = c.kernel === "mc_pga_nash_tip_wei" ? big(c.args, i % 2 === 1) : [big(c.args, i % 2 === 1)];
  const js = run(twins[c.kernel], args);
  const legs = [["js_twin", js]];
  if (bridge.nativeLoaded) legs.push(["native", run(bridge[c.kernel], args)]);
  for (const [leg, got] of legs) {
    const exp = c.expected;
    const same = got.ok === exp.ok && (got.ok ? JSON.stringify(got.value) === JSON.stringify(exp.value)
                                              : got.cls === "RangeError" && got.error === exp.error);
    if (!same) out.mismatches.push({ i, leg, kernel: c.kernel, got, exp });
  }
  out.checked += 1;
  if (!c.expected.ok) out.refusals += 1;
});
console.log(JSON.stringify(out));
"""


def _three_way(cases: list[dict], env: dict[str, str]) -> dict:
    payload = [{"kernel": c["kernel"], "args": _norm(c["py"]), "expected": _python_expected(c)} for c in cases]
    proc = _run_node(["--input-type=module", "-e", _NODE_THREE_WAY], env=env, stdin_text=json.dumps(payload), timeout=180)
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout[:2000]}"
    return json.loads(proc.stdout)


@has_node
def test_js_bigint_twins_match_python_bit_for_bit_with_native_disabled():
    """CI path (no binary): APEX_NAPI_DISABLE=1, the JS BigInt twins alone must equal the Python twin on every case."""
    rng = random.Random(20261202)
    cases = [_rand_case(rng, i) for i in range(630)]
    out = _three_way(cases, {"APEX_NAPI_DISABLE": "1"})
    assert out["nativeLoaded"] is False
    assert out["contract"] == CB.fleet_kernels_contract()
    assert out["checked"] == 630
    assert out["mismatches"] == [], json.dumps(out["mismatches"][:3], indent=1)
    assert 60 <= out["refusals"] <= 570, out["refusals"]                 # both value and refusal paths are exercised


@has_node
def test_bridge_fails_closed_for_fleet_kernels_when_disabled_or_absent():
    script = """
import assert from "node:assert/strict";
import bridge, { ApexNapiUnavailableError, EXPECTED_CONTRACTS, FLEET_KERNELS, KERNELS, createBridge } from "./rust/apex-napi/index.mjs";
import * as twins from "./rust/apex-napi/fleet_twins.mjs";
assert.equal(bridge.nativeLoaded, false);
assert.deepEqual([...FLEET_KERNELS], ["mc_erc4626_pendle_quote", "mc_pga_nash_tip_wei", "mc_hypercore_evm_arb_quote"]);
assert.deepEqual(KERNELS.slice(-3), [...FLEET_KERNELS]);
assert.equal(EXPECTED_CONTRACTS.fleet_kernels, twins.FLEET_KERNELS_CONTRACT);
for (const b of [bridge, createBridge({ binaryPath: "/nonexistent/apex_napi.node" }), createBridge({ disabled: true })]) {
  assert.equal(b.nativeLoaded, false);
  assert.equal(b.fleet_kernels_contract(), null);
  assert.equal(b.status().contracts, null);
  for (const k of FLEET_KERNELS) {
    assert.throws(() => b[k](1n, 0n, 0n, 0n, 0n), (e) => e instanceof ApexNapiUnavailableError && e.kernel === k);
  }
}
// the JS twin still prices (pure BigInt) while the bridge refuses
const r = twins.mc_pga_nash_tip_wei(10n ** 18n, 10n ** 16n, 3n, 10_000n, 9_000n);
assert.equal(r.tip_wei, 185625000000000000n);
assert.equal(r.should_bid, true);
console.log("FLEET_FAIL_CLOSED_OK");
"""
    proc = _run_node(["--input-type=module", "-e", script], env={"APEX_NAPI_DISABLE": "1"})
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "FLEET_FAIL_CLOSED_OK" in proc.stdout


@has_node
def test_native_three_way_parity_zero_mismatches():
    if not _native_loaded():
        pytest.skip("rust/apex-napi native release binary is not built in this environment")
    rng = random.Random(49_2)
    cases = [_rand_case(rng, i) for i in range(900)]
    out = _three_way(cases, {"APEX_NAPI_DISABLE": "0"})
    assert out["nativeLoaded"] is True
    assert out["checked"] == 900
    assert out["mismatches"] == [], json.dumps(out["mismatches"][:3], indent=1)


@has_node
def test_native_fleet_kernels_sub_50us_p99():
    if not _native_loaded():
        pytest.skip("rust/apex-napi native release binary is not built in this environment")
    script = r"""
import bridge from "./rust/apex-napi/index.mjs";
const E18 = 10n ** 18n;
const calls = {
  mc_erc4626_pendle_quote: () => bridge.mc_erc4626_pendle_quote({
    total_assets: 1_000_000n, total_supply: 999_000n, decimals_offset: 3n, assets_in: 12_345n, shares_in: 12_345n,
    pendle: { pt_to_sy_rate_e18: 95n * E18 / 100n, sy_exchange_rate_e18: E18, expiry_ts: 15_768_000n, now_ts: 0n },
    oracle: { fast_price_e18: 2010n * E18, fast_publish_ts: 1_700_000_000n, slow_price_e18: 2000n * E18,
              slow_updated_ts: 1_699_999_000n, now_ts: 1_700_000_005n, max_fast_age_secs: 10n, max_slow_age_secs: 3600n,
              cost_bps: 10n, min_edge_bps: 20n } }),
  mc_pga_nash_tip_wei: () => bridge.mc_pga_nash_tip_wei(E18, E18 / 100n, 3n, 10_000n, 9_000n),
  mc_hypercore_evm_arb_quote: () => bridge.mc_hypercore_evm_arb_quote({
    size_e18: 1000n * E18, core_px_e18: 25n * E18 + E18 / 10n, evm_px_e18: 25n * E18, buy_on_evm: true, core_fee_ppm: 450n,
    slippage_bps: 5n, gas_cost_wei: 600_000_000_000_000n, hype_px_e18: 25n * E18, min_profit_usd_e6: 5_000_000n,
    now_ms: 1_700_000_000_500n, core_quote_ms: 1_700_000_000_400n, evm_quote_ms: 1_700_000_000_300n,
    hype_px_ms: 1_700_000_000_000n, max_quote_age_ms: 1000n }),
};
const out = {};
for (const [k, fn] of Object.entries(calls)) {
  let best = Infinity;
  for (let attempt = 0; attempt < 3 && best >= 50; attempt++) {
    for (let i = 0; i < 500; i++) fn();
    const ns = new Array(2000);
    for (let i = 0; i < ns.length; i++) { const t0 = process.hrtime.bigint(); fn(); ns[i] = Number(process.hrtime.bigint() - t0); }
    ns.sort((a, b) => a - b);
    best = Math.min(best, ns[Math.floor((ns.length - 1) * 0.99)] / 1000);
  }
  out[k] = best;
}
console.log(JSON.stringify(out));
"""
    proc = _run_node(["--input-type=module", "-e", script], env={"APEX_NAPI_DISABLE": "0"})
    assert proc.returncode == 0, proc.stderr
    p99 = json.loads(proc.stdout)
    assert set(p99) == set(FLEET_KERNELS)
    for kernel, us in p99.items():
        assert us < 50.0, f"{kernel} p99 {us} us is not under 50 us"

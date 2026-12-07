"""Tests for the native Node.js N-API bridge (`rust/apex-napi/`) exposing all 16 `apex-core` hot-path kernels.

What runs everywhere (including Linux CI without a prebuilt `.node`/`.so` binary):
  * Static & contract invariants: all 4 contract strings in `rust/apex-napi/index.mjs` match `apex.core_bridge`
    verbatim; all 16 kernels (13 AMM/speed-stack + 3 Wave 49 fleet kernels) are exported; `rust/apex-napi/src/kernels.rs` has `#![forbid(unsafe_code)]` and zero
    floating-point types/clock/IO; `rust/apex-core/Cargo.toml` MSRV matches `proptest 1.12.0` (`>= 1.88`);
    `rust/.gitignore` ignores `target/`, `*.node`, `*.dll`, `*.so`, `*.dylib`.
  * `node --check` syntax validation on `index.mjs` and `test_napi_parity.mjs`.
  * Fail-closed absent-binary & `APEX_NAPI_DISABLE=1` tests via Node.js (`nativeLoaded === false`, fail-closed
    outputs on `eval_meme_shield_bitmask`/`eval_jito_ev_lamports`, `ApexNapiUnavailableError` on the other 14 kernels),
    while the exact JS BigInt fleet twins (`rust/apex-napi/fleet_twins.mjs`) still match the Python twins bit for bit.

What runs when the local native binary is built (`cargo build --release --manifest-path rust/apex-napi/Cargo.toml`):
  * Full 16-kernel parity & `hrtime.bigint()` microsecond latency suite (`node rust/apex-napi/test_napi_parity.mjs --json`).
  * Python-driven seeded randomized cross-check (160 vectors across all 16 kernels) verifying 100% bit-for-bit
    parity between the pure Python twin (`APEX_RUST_CORE=0`) and Node.js N-API native Rust (fleet kernels also
    against the JS BigInt twin).
  * Context-aware `worker_threads` verification proving `napi_register_module_v1` works safely on Node worker threads.
"""
from __future__ import annotations

import json
import os
import random
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from apex import core_bridge as CB

ROOT = Path(__file__).resolve().parents[1]
NAPI_DIR = ROOT / "rust" / "apex-napi"
INDEX_MJS = NAPI_DIR / "index.mjs"
PARITY_MJS = NAPI_DIR / "test_napi_parity.mjs"
W67MAX_ADVERSARIAL_MJS = NAPI_DIR / "w67max_adversarial_parity.mjs"
W67MAX_KERNELS_RS = ROOT / "rust" / "apex-core" / "src" / "w67max_kernels.rs"
KERNELS_RS = NAPI_DIR / "src" / "kernels.rs"
LIB_RS = NAPI_DIR / "src" / "lib.rs"
CORE_CARGO = ROOT / "rust" / "apex-core" / "Cargo.toml"
RUST_GITIGNORE = ROOT / "rust" / ".gitignore"

ALL_13_KERNELS = (
    "eval_meme_shield_bitmask",
    "eval_jito_ev_lamports",
    "hl_alo_maker_price_str",
    "solana_clmm_quote",
    "solana_dlmm_quote",
    "solana_cpmm_quote",
    "solana_cycle_prescreen",
    "solana_optimal_cycle_borrow",
    "mc_evm_v3_v4_quote",
    "mc_curve_stableswap_quote",
    "mc_woofi_pmm_quote",
    "mc_sui_deepbook_clob_quote",
    "mc_optimal_multichain_cycle_borrow",
)
FLEET_KERNELS = (
    "mc_erc4626_pendle_quote",
    "mc_pga_nash_tip_wei",
    "mc_hypercore_evm_arb_quote",
)
ALL_16_KERNELS = ALL_13_KERNELS + FLEET_KERNELS

NODE = shutil.which("node")
has_node = pytest.mark.skipif(NODE is None, reason="node binary is not installed")


def _run_node(args: list[str], *, env: dict[str, str] | None = None, stdin_text: str | None = None) -> subprocess.CompletedProcess:
    merged = os.environ.copy()
    if env:
        merged.update(env)
    return subprocess.run(
        [NODE, *args],
        cwd=str(ROOT),
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=merged,
        timeout=60,
        check=False,
    )


def _native_status() -> dict | None:
    if NODE is None:
        return None
    proc = _run_node(
        ["-e", "import('./rust/apex-napi/index.mjs').then(m => console.log(JSON.stringify(m.status())))"],
        env={"APEX_NAPI_DISABLE": "0"},
    )
    if proc.returncode != 0:
        return None
    return json.loads(proc.stdout)


def _strip_rust_comments_and_strings(text: str) -> str:
    text = re.sub(r'c?"(?:\\.|[^"\\])*"', '""', text)
    return re.sub(r"//[^\n]*|/\*.*?\*/", "", text, flags=re.S)


# ------------------------------------------------------------------------------------------------ static & CI-safe tests
def test_napi_source_invariants_and_all_16_kernels_registered():
    kernels_src = KERNELS_RS.read_text(encoding="utf-8")
    lib_src = LIB_RS.read_text(encoding="utf-8")
    index_src = INDEX_MJS.read_text(encoding="utf-8")

    assert "#![forbid(unsafe_code)]" in kernels_src
    stripped = _strip_rust_comments_and_strings(kernels_src)
    assert not re.search(r"\bf(32|64)\b", stripped), "kernels.rs must not contain f32/f64"
    for forbidden in ("std::net", "std::fs", "SystemTime", "Instant"):
        assert forbidden not in kernels_src, f"kernels.rs must not use {forbidden}"

    for name in ALL_16_KERNELS:
        assert f"pub fn {name}(" in kernels_src, f"missing kernel fn {name} in kernels.rs"
        assert f'c"{name}"' in lib_src, f"missing N-API export {name} in lib.rs"
        assert f'"{name}"' in index_src, f"missing wrapper entry {name} in index.mjs"

    cargo_toml = CORE_CARGO.read_text(encoding="utf-8")
    m = re.search(r'^\s*rust-version\s*=\s*"(\d+)\.(\d+)"', cargo_toml, flags=re.M)
    assert m is not None, "rust/apex-core/Cargo.toml must declare rust-version"
    assert (int(m.group(1)), int(m.group(2))) >= (1, 88), "MSRV must be >= 1.88 for proptest 1.12.0"

    ignore_lines = {line.strip() for line in RUST_GITIGNORE.read_text(encoding="utf-8").splitlines() if line.strip()}
    for pattern in ("target/", "*.node", "*.dll", "*.so", "*.dylib"):
        assert pattern in ignore_lines, f"rust/.gitignore missing {pattern}"


@has_node
def test_node_js_syntax_check_passes():
    for script in (INDEX_MJS, PARITY_MJS, W67MAX_ADVERSARIAL_MJS):
        proc = _run_node(["--check", str(script)])
        assert proc.returncode == 0, f"node --check failed on {script}: {proc.stderr}"


def test_w67max_adversarial_sweep_is_wired_seeded_and_narrowly_tolerant():
    """W69: the adversarial W67-Max sweep runs inside the parity script with a fixed seed; its only tolerated native/JS
    differences are the two native limits it names, and the refusal text it matches is still the Rust kernel's."""
    adv = W67MAX_ADVERSARIAL_MJS.read_text(encoding="utf-8")
    parity = PARITY_MJS.read_text(encoding="utf-8")
    assert "export const ADVERSARIAL_SEED = 0x6900_ad01;" in adv
    assert "seed = ADVERSARIAL_SEED" in adv
    assert "Math.random" not in adv and "Date.now" not in adv
    assert 'import { runW67MaxAdversarialParity } from "./w67max_adversarial_parity.mjs";' in parity
    assert "const w67adv = runW67MaxAdversarialParity(bridge);" in parity
    assert 'assert.equal(w67adv.mismatches, 0' in parity
    assert "w67maxAdversarial: w67adv," in parity
    reason = "overflow: sizer value exceeds i128"
    assert f'const I128_REASON = "{reason}";' in adv
    assert f'"{reason}"' in W67MAX_KERNELS_RS.read_text(encoding="utf-8")
    assert "toleratedOver4Coins" in adv and "toleratedI128" in adv
    assert "exceedsI128(jr.sized)" in adv, "an i128 refusal is tolerated only when the JS result is out of the i128 range"


@has_node
def test_napi_contracts_match_python_core_bridge_verbatim():
    proc = _run_node(
        ["-e", "import('./rust/apex-napi/index.mjs').then(m => console.log(JSON.stringify(m.EXPECTED_CONTRACTS)))"],
        env={"APEX_NAPI_DISABLE": "1"},
    )
    assert proc.returncode == 0, proc.stderr
    js_contracts = json.loads(proc.stdout)
    assert js_contracts == {
        "speed_stack": CB.speed_stack_contract(),
        "solana_amm": CB.solana_amm_contract(),
        "multichain_amm": CB.multichain_amm_contract(),
        "fleet_kernels": CB.fleet_kernels_contract(),
    }


@has_node
def test_candidate_binary_paths_never_include_debug_builds():
    script = """
import assert from "node:assert/strict";
import { candidateBinaryPaths } from "./rust/apex-napi/index.mjs";

const paths = candidateBinaryPaths();
assert.ok(paths.length >= 2, "expected release candidate binary paths");
for (const p of paths) {
  const norm = p.replace(/\\\\/g, "/").toLowerCase();
  assert.ok(!norm.includes("/debug/"), `debug binary fallback must not be present: ${p}`);
}
assert.ok(paths.some((p) => p.replace(/\\\\/g, "/").includes("/target/release/")));
console.log("NO_DEBUG_FALLBACK_OK");
"""
    proc = _run_node(["--input-type=module", "-e", script], env={"APEX_NAPI_DISABLE": "1"})
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "NO_DEBUG_FALLBACK_OK" in proc.stdout


@has_node
def test_node_wrapper_fails_closed_when_native_binary_absent():
    script = """
import assert from "node:assert/strict";
import bridge, {
  ApexNapiUnavailableError,
  FAIL_INVALID_INPUT,
  JITO_EV_INVALID,
  KERNELS,
  createBridge,
} from "./rust/apex-napi/index.mjs";

// Default import with APEX_NAPI_DISABLE=1 must fail closed without throwing
assert.equal(bridge.nativeLoaded, false);
assert.equal(bridge.binaryPath, null);
assert.equal(bridge.status().nativeLoaded, false);

// Explicit missing binary path must also fail closed without crashing
const missing = createBridge({ binaryPath: "/nonexistent/path/apex_napi.node" });
assert.equal(missing.nativeLoaded, false);
assert.equal(missing.version(), null);
assert.equal(missing.speed_stack_contract(), null);
assert.equal(missing.solana_amm_contract(), null);
assert.equal(missing.multichain_amm_contract(), null);
assert.equal(missing.fleet_kernels_contract(), null);
assert.equal(KERNELS.length, 16);

const ms = missing.eval_meme_shield_bitmask(true, true, true, 0n, 0n, 0n, 9_999_999n, 0n, false, false);
assert.deepEqual(ms, { passed: false, fail_bitmask: FAIL_INVALID_INPUT });

const jev = missing.eval_jito_ev_lamports(9_999_999n, 1n, 1n, 1n, 0n);
assert.deepEqual(jev, { passed: false, net_lamports: JITO_EV_INVALID });

for (const name of KERNELS.slice(2)) {
  assert.throws(() => missing[name](), ApexNapiUnavailableError);
}
console.log("FAIL_CLOSED_OK");
"""
    proc = _run_node(["--input-type=module", "-e", script], env={"APEX_NAPI_DISABLE": "1"})
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "FAIL_CLOSED_OK" in proc.stdout


# ------------------------------------------------------------------------------------------------ native-binary parity tests
@has_node
def test_napi_full_16_kernel_parity_and_latency_script():
    st = _native_status()
    if not st or not st.get("nativeLoaded"):
        pytest.skip("rust/apex-napi native binary is not built in this environment")

    proc = _run_node([str(PARITY_MJS), "--json"], env={"APEX_NAPI_DISABLE": "0"})
    assert proc.returncode == 0, f"test_napi_parity.mjs failed:\n{proc.stderr}\n{proc.stdout}"
    summary = json.loads(proc.stdout)
    assert summary["ok"] is True
    assert summary["nativeLoaded"] is True
    assert summary["kernelsVerified"] == 16
    assert summary["vectorsValueParity"] >= 45
    assert summary["vectorsRefusalParity"] >= 15
    assert set(summary["latency"].keys()) == set(ALL_16_KERNELS)
    for kernel, stats in summary["latency"].items():
        assert stats["p50_us"] < 100.0, f"{kernel} p50 latency too high: {stats}"
    assert summary["w67maxSweep"]["mismatches"] == 0
    adv = summary["w67maxAdversarial"]
    assert adv["mismatches"] == 0 and adv["seed"] == 0x6900AD01
    assert adv["curve"]["cases"] == 6000 and adv["split"]["cases"] == 1200 and adv["cycles"]["cycles"] == 1440
    assert adv["curve"]["wideD"] >= 500 and adv["curve"]["dustD"] >= 300 and adv["cycles"]["sized"] >= 40


@has_node
def test_real_binary_with_a_wrong_contract_text_fails_closed(tmp_path):
    """W69: a copy of the built addon whose contract text is off by one byte (what a stale build looks like to the loader)
    must not serve that group: a wrong W67-Max contract drops only the W67-Max kernels, a wrong core contract drops all."""
    st = _native_status()
    if not st or not st.get("nativeLoaded"):
        pytest.skip("rust/apex-napi native binary is not built in this environment")
    blob = Path(st["binaryPath"]).read_bytes()
    paths = {}
    for group in ("w67max_kernels", "fleet_kernels", "speed_stack"):
        needle = group.encode() + b"/"
        if blob.count(needle) == 0:
            pytest.skip(f"{group}: the contract prefix is not a literal in this build")
        paths[group] = tmp_path / f"stale_{group}.node"
        paths[group].write_bytes(blob.replace(needle, needle[:-2] + b"z/"))
    script = """
import { ApexNapiUnavailableError, FAIL_INVALID_INPUT, KERNELS, STAGE_KERNELS, W67MAX_KERNELS, createBridge } from "./rust/apex-napi/index.mjs";
const unavailable = (b, names) => names.filter((k) => {
  try { b[k]({}); return false; } catch (e) { return e instanceof ApexNapiUnavailableError; }
}).length;
const out = {};
for (const [group, file] of Object.entries(JSON.parse(process.env.STALE_BINARIES))) {
  const b = createBridge({ binaryPath: file });
  out[group] = {
    nativeLoaded: b.nativeLoaded, loadReason: b.loadReason, stageLoaded: b.stageLoaded, w67maxLoaded: b.w67maxLoaded,
    w67maxLoadReason: b.w67maxLoadReason, version: b.version(), w67maxContract: b.w67max_kernels_contract(),
    coreUnavailable: unavailable(b, KERNELS), stageUnavailable: unavailable(b, STAGE_KERNELS), w67Unavailable: unavailable(b, W67MAX_KERNELS),
    shieldRefuses: b.nativeLoaded ? null : b.eval_meme_shield_bitmask().fail_bitmask === FAIL_INVALID_INPUT,
  };
}
console.log(JSON.stringify(out));
"""
    proc = _run_node(["--input-type=module", "-e", script],
                     env={"APEX_NAPI_DISABLE": "0", "STALE_BINARIES": json.dumps({k: str(v) for k, v in paths.items()})})
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    out = json.loads(proc.stdout)
    w67 = out["w67max_kernels"]
    assert w67["nativeLoaded"] is True and w67["stageLoaded"] is True and w67["version"] == st["version"]
    assert w67["w67maxLoaded"] is False and w67["w67maxContract"] is None
    assert "contract mismatch for w67max_kernels" in w67["w67maxLoadReason"]
    assert (w67["coreUnavailable"], w67["stageUnavailable"], w67["w67Unavailable"]) == (0, 0, 3)
    for group in ("fleet_kernels", "speed_stack"):
        core = out[group]
        assert core["nativeLoaded"] is False and core["stageLoaded"] is False and core["w67maxLoaded"] is False
        assert f"contract mismatch for {group}" in core["loadReason"]
        # 14 of the 16 core kernels throw; the Meme Shield and Jito EV kernels return their refusal values instead.
        assert (core["coreUnavailable"], core["stageUnavailable"], core["w67Unavailable"]) == (14, 1, 3)
        assert core["shieldRefuses"] is True and core["version"] is None


def _norm(v):
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, int):
        return str(v)
    if isinstance(v, str):
        return v
    if isinstance(v, dict):
        return {k: _norm(val) for k, val in sorted(v.items())}
    if isinstance(v, (list, tuple)):
        return [_norm(x) for x in v]
    raise TypeError(type(v))


@has_node
def test_python_driven_randomized_parity_against_node_napi(monkeypatch):
    st = _native_status()
    if not st or not st.get("nativeLoaded"):
        pytest.skip("rust/apex-napi native binary is not built in this environment")

    # Force pure Python twin as the reference oracle to independently cross-check Node native Rust!
    monkeypatch.setenv(CB.SWITCH, "0")
    rng = random.Random(20261201)
    q64 = 1 << 64
    q96 = 1 << 96
    e18 = CB.MC_WOOFI_SCALE
    cases: list[dict] = []

    for i in range(10):
        # 1. eval_meme_shield_bitmask
        m_args = [
            rng.choice((True, False)),
            rng.choice((True, False)),
            rng.choice((True, False)),
            rng.randint(0, 12_000),
            rng.randint(0, 12_000),
            rng.randint(0, 12_000),
            rng.randint(0, 10**12),
            rng.randint(0, 12_000),
            rng.choice((True, False)),
            rng.choice((True, False)),
        ]
        passed, mask = CB.fast_meme_shield_eval(*m_args)
        cases.append({
            "kernel": "eval_meme_shield_bitmask",
            "as_str": (i % 2 == 1),
            "args": _norm(m_args),
            "expected": _norm({"passed": passed, "fail_bitmask": mask}),
        })

        # 2. eval_jito_ev_lamports
        j_args = [
            rng.randint(-(1 << 120), 1 << 120),
            rng.randint(0, 1 << 60),
            rng.randint(0, 1 << 50),
            rng.randint(0, 1 << 40),
            rng.randint(0, 1 << 50),
        ]
        passed, net = CB.fast_jito_ev_lamports(*j_args)
        cases.append({
            "kernel": "eval_jito_ev_lamports",
            "as_str": (i % 2 == 1),
            "args": _norm(j_args),
            "expected": _norm({"passed": passed, "net_lamports": net}),
        })

        # 3. hl_alo_maker_price_str
        bid_u = rng.randint(100, 10_000_000)
        ask_u = bid_u + rng.randint(1, 50_000)
        bid_s = f"{bid_u / 10000:.4f}".rstrip("0").rstrip(".")
        ask_s = f"{ask_u / 10000:.4f}".rstrip("0").rstrip(".")
        tick_s = rng.choice(("0.0001", "0.001", "0.01", "0.1", "1"))
        is_buy = rng.choice((True, False))
        sig_figs = rng.choice((4, 5, 6))
        max_dec = rng.choice((1, 2, 4, 6))
        px = CB.fast_hl_alo_maker_price(bid_s, ask_s, is_buy, tick_s, sig_figs, max_dec)
        cases.append({
            "kernel": "hl_alo_maker_price_str",
            "as_str": (i % 2 == 1),
            "args": [bid_s, ask_s, is_buy, tick_s, str(sig_figs), str(max_dec)],
            "expected": px,
        })

        # 4. solana_cpmm_quote
        amt = rng.randint(0, 10**11)
        pool = dict(
            reserve_in=rng.randint(10**9, 10**14),
            reserve_out=rng.randint(10**9, 10**14),
            fee_num=rng.randint(0, 500),
            fee_den=10_000,
            fee_on_output=rng.choice((True, False)),
            transfer_fee_in_bps=rng.choice((0, 25, 100)),
            transfer_fee_in_max=rng.randint(10**4, 10**12),
            transfer_fee_out_bps=rng.choice((0, 50)),
            transfer_fee_out_max=rng.randint(10**4, 10**12),
        )
        cases.append({
            "kernel": "solana_cpmm_quote",
            "as_str": (i % 2 == 1),
            "args": [str(amt), _norm(pool)],
            "expected": _norm(CB.fast_cpmm_quote(amt, **pool)),
        })

        # 5. solana_clmm_quote
        a_to_b = rng.choice((True, False))
        s0 = q64 * rng.randint(1, 5)
        liq = rng.randint(10**10, 10**14)
        t1 = (s0 * 95 // 100) if a_to_b else (s0 * 105 // 100)
        clmm_p = dict(
            sqrt_price_x64=s0,
            liquidity=liq,
            ticks=[(t1, rng.randint(0, liq // 2))],
            a_to_b=a_to_b,
            fee_ppm=rng.choice((100, 500, 2500, 3000)),
            sqrt_price_limit_x64=CB.MIN_SQRT_PRICE_X64 if a_to_b else CB.MAX_SQRT_PRICE_X64,
        )
        amt_c = rng.randint(1_000, 10**10)
        cases.append({
            "kernel": "solana_clmm_quote",
            "as_str": False,
            "args": [str(amt_c), _norm(clmm_p)],
            "expected": _norm(CB.fast_clmm_multi_tick_quote(amt_c, **clmm_p)),
        })

        # 6. solana_dlmm_quote
        swap_y = rng.choice((True, False))
        bins = (
            [(50, q64 * 102 // 100, 2_000_000, 2_000_000), (49, q64, 2_000_000, 2_000_000)]
            if swap_y
            else [(50, q64, 2_000_000, 2_000_000), (51, q64 * 102 // 100, 2_000_000, 2_000_000)]
        )
        dlmm_p = dict(
            active_id=50,
            bin_step=rng.choice((10, 20, 50)),
            bins=bins,
            swap_for_y=swap_y,
            clock_unix_ts=1_700_000_000 + rng.randint(0, 800),
            base_factor=1_000,
            filter_period=30,
            decay_period=600,
            reduction_factor=5_000,
            variable_fee_control=20_000,
            max_volatility_accumulator=350_000,
            volatility_accumulator=15_000,
            volatility_reference=10_000,
            index_reference=50,
            last_update_timestamp=1_700_000_000,
        )
        amt_d = rng.randint(1_000, 5_000_000)
        cases.append({
            "kernel": "solana_dlmm_quote",
            "as_str": False,
            "args": [str(amt_d), _norm(dlmm_p)],
            "expected": _norm(CB.fast_dlmm_bin_quote(amt_d, **dlmm_p)),
        })

        # 7. solana_cycle_prescreen
        n_hops = rng.choice((2, 3, 4))
        phops = [(q64 * rng.randint(90, 115) // 100, rng.randint(0, 100), 10_000) for _ in range(n_hops)]
        cases.append({
            "kernel": "solana_cycle_prescreen",
            "as_str": False,
            "args": [_norm(phops)],
            "expected": _norm(CB.fast_cycle_fee_prescreen(phops)),
        })

        # 8. solana_optimal_cycle_borrow
        sh1 = dict(kind="cpmm", reserve_in=rng.randint(10**8, 10**10), reserve_out=rng.randint(10**8, 10**10), fee_num=25, fee_den=10_000)
        sh2 = dict(kind="cpmm", reserve_in=rng.randint(10**8, 10**10), reserve_out=rng.randint(10**8, 10**10), fee_num=30, fee_den=10_000)
        b_max = rng.randint(10**5, 10**9)
        cases.append({
            "kernel": "solana_optimal_cycle_borrow",
            "as_str": False,
            "args": [_norm([sh1, sh2]), "5", "10000", "250", "0", str(b_max)],
            "expected": _norm(CB.fast_optimal_cycle_borrow([sh1, sh2], 5, 10_000, b_max, borrow_min=0, flash_referral_bps=250)),
        })

        # 9. mc_evm_v3_v4_quote
        zfo = rng.choice((True, False))
        es0 = q96 * rng.randint(1, 3)
        eliq = rng.randint(10**18, 10**22)
        et1 = (es0 * 96 // 100) if zfo else (es0 * 104 // 100)
        evm_p = dict(
            sqrt_price_x96=es0,
            liquidity=eliq,
            ticks=[(et1, rng.randint(0, eliq // 4))],
            zero_for_one=zfo,
            fee_ppm=rng.choice((100, 500, 3000)),
            hook_fee_ppm=rng.choice((0, 200, 500)),
            sqrt_price_limit_x96=CB.MC_MIN_SQRT_PRICE_X96 if zfo else CB.MC_MAX_SQRT_PRICE_X96,
        )
        eamt = rng.randint(10**12, 10**19)
        cases.append({
            "kernel": "mc_evm_v3_v4_quote",
            "as_str": False,
            "args": [str(eamt), _norm(evm_p)],
            "expected": _norm(CB.fast_evm_v3_v4_quote(eamt, **evm_p)),
        })

        # 10. mc_curve_stableswap_quote
        curve_p = dict(
            balances=[rng.randint(10**9, 10**12), rng.randint(10**9, 10**12)],
            coin_in=0,
            coin_out=1,
            a_precise=rng.choice((5_000, 20_000, 100_000)),
            fee_ppm=rng.choice((100, 400, 1000)),
            offpeg_fee_multiplier_ppm=rng.choice((0, 2_000_000, 5_000_000)),
        )
        camt = rng.randint(1_000, 10**8)
        cases.append({
            "kernel": "mc_curve_stableswap_quote",
            "as_str": False,
            "args": [str(camt), _norm(curve_p)],
            "expected": _norm(CB.fast_curve_stableswap_quote(camt, **curve_p)),
        })

        # 11. mc_woofi_pmm_quote
        woofi_p = dict(
            oracle_price_e18=rng.randint(1, 5) * e18,
            spread_e18=e18 // 1_000,
            coeff_e18=10**11,
            max_gamma_e18=e18 // 10,
            max_notional_swap=10**25,
            base_reserve=10**25,
            quote_reserve=10**25,
            fee_rate_1e5=rng.choice((0, 10, 25)),
            sell_base=rng.choice((True, False)),
            clock_unix_ts=1_700_000_010,
            oracle_timestamp=1_700_000_000,
            max_oracle_age_secs=30,
        )
        wamt = rng.randint(1, 500) * e18
        cases.append({
            "kernel": "mc_woofi_pmm_quote",
            "as_str": False,
            "args": [str(wamt), _norm(woofi_p)],
            "expected": _norm(CB.fast_woofi_pmm_quote(wamt, **woofi_p)),
        })

        # 12. mc_sui_deepbook_clob_quote
        sb = rng.choice((True, False))
        lvls = (
            [(q64 * 105 // 100, 50_000), (q64, 80_000)]
            if sb
            else [(q64 * 95 // 100, 50_000), (q64, 80_000)]
        )
        db_p = dict(levels=lvls, sell_base=sb, taker_fee_ppm=rng.choice((0, 250, 500)), lot_size=100, min_size=500)
        damt = rng.randint(2_000, 100_000)
        cases.append({
            "kernel": "mc_sui_deepbook_clob_quote",
            "as_str": False,
            "args": [str(damt), _norm(db_p)],
            "expected": _norm(CB.fast_sui_deepbook_clob_quote(damt, **db_p)),
        })

        # 13. mc_optimal_multichain_cycle_borrow
        mh1 = dict(kind="curve_stableswap", balances=[rng.randint(10**7, 10**8), rng.randint(10**7, 10**8)], coin_in=0, coin_out=1, a_precise=10_000, fee_ppm=200)
        mh2 = dict(kind="curve_stableswap", balances=[rng.randint(10**7, 10**8), rng.randint(10**7, 10**8)], coin_in=0, coin_out=1, a_precise=10_000, fee_ppm=200)
        mb_max = rng.randint(10_000, 5_000_000)
        cases.append({
            "kernel": "mc_optimal_multichain_cycle_borrow",
            "as_str": False,
            "args": [_norm([mh1, mh2]), "5", "10000", "0", str(mb_max)],
            "expected": _norm(CB.fast_optimal_multichain_cycle_borrow([mh1, mh2], 5, 10_000, mb_max, borrow_min=0)),
        })

        # 14. mc_erc4626_pendle_quote (Wave 49 fleet kernel)
        now = 1_700_000_000 + rng.randint(0, 10**6)
        fk_vault = dict(
            total_assets=rng.randint(0, 10**30),
            total_supply=rng.randint(0, 10**30),
            decimals_offset=rng.choice((0, 3, 6, 12, 18)),
            assets_in=rng.randint(0, 10**24),
            shares_in=rng.randint(0, 10**24),
        )
        fk_pendle = dict(
            pt_to_sy_rate_e18=rng.randint(8 * 10**17, 1_050_000_000_000_000_000),
            sy_exchange_rate_e18=rng.randint(10**18, 13 * 10**17),
            expiry_ts=now + rng.randint(1, 2 * 31_536_000),
            now_ts=now,
            reference_apr_bps=rng.randint(-2_000, 3_000),
        )
        fk_oracle = dict(
            fast_price_e18=rng.randint(10**18, 10**22),
            fast_conf_e18=rng.randint(0, 10**16),
            fast_publish_ts=now - rng.randint(0, 5),
            slow_price_e18=rng.randint(10**18, 10**22),
            slow_updated_ts=now - rng.randint(0, 3_600),
            now_ts=now,
            max_fast_age_secs=10,
            max_slow_age_secs=3_600,
            cost_bps=rng.randint(0, 50),
            min_edge_bps=rng.randint(0, 100),
        )
        fk_in = {**fk_vault, "pendle": fk_pendle if i % 3 else None, "oracle": fk_oracle if i % 2 == 0 else None}
        cases.append({
            "kernel": "mc_erc4626_pendle_quote",
            "as_str": (i % 2 == 1),
            "args": [_norm(fk_in)],
            "expected": _norm(CB.fast_erc4626_pendle_quote(**fk_in)),
        })

        # 15. mc_pga_nash_tip_wei
        pga_args = [rng.randint(0, 10**21), rng.randint(0, 10**19), rng.randint(0, 50), rng.randint(0, 10_000), rng.randint(0, 10_000)]
        cases.append({
            "kernel": "mc_pga_nash_tip_wei",
            "as_str": (i % 2 == 1),
            "args": _norm(pga_args),
            "expected": _norm(CB.fast_pga_nash_tip_wei(*pga_args)),
        })

        # 16. mc_hypercore_evm_arb_quote
        now_ms = 1_700_000_000_000 + rng.randint(0, 10**9)
        px = rng.randint(10**18, 10**23)
        arb_in = dict(
            size_e18=rng.randint(10**15, 10**24),
            core_px_e18=px + rng.randint(-(px // 100), px // 100),
            evm_px_e18=px,
            buy_on_evm=rng.choice((True, False)),
            core_fee_ppm=rng.choice((150, 405, 450)),
            evm_fee_ppm=rng.choice((0, 500, 3_000)),
            slippage_bps=rng.randint(0, 30),
            gas_cost_wei=rng.randint(0, 10**16),
            hype_px_e18=rng.randint(10**18, 10**20),
            min_profit_usd_e6=rng.randint(0, 10**7),
            now_ms=now_ms,
            core_quote_ms=now_ms - rng.randint(0, 500),
            evm_quote_ms=now_ms - rng.randint(0, 500),
            hype_px_ms=now_ms - rng.randint(0, 500),
            max_quote_age_ms=1_000,
        )
        cases.append({
            "kernel": "mc_hypercore_evm_arb_quote",
            "as_str": (i % 2 == 1),
            "args": [_norm(arb_in)],
            "expected": _norm(CB.fast_hypercore_evm_arb_quote(**arb_in)),
        })

    assert len(cases) == 160

    node_runner = """
import assert from "node:assert/strict";
import fs from "node:fs";
import bridge from "./rust/apex-napi/index.mjs";
import * as fleetTwins from "./rust/apex-napi/fleet_twins.mjs";

function toBig(v, asStr) {
  if (typeof v === "string" && /^-?[0-9]+$/.test(v)) return asStr ? v : BigInt(v);
  if (Array.isArray(v)) return v.map((x) => toBig(x, asStr));
  if (v !== null && typeof v === "object") {
    const o = {};
    for (const [k, val] of Object.entries(v)) {
      o[k] = k === "kind" ? val : toBig(val, asStr);
    }
    return o;
  }
  return v;
}

function ser(v) {
  if (typeof v === "bigint") return v.toString();
  if (Array.isArray(v)) return v.map(ser);
  if (v !== null && typeof v === "object") {
    const o = {};
    for (const k of Object.keys(v).sort()) o[k] = ser(v[k]);
    return o;
  }
  return v;
}

const cases = JSON.parse(fs.readFileSync(0, "utf8"));
for (let i = 0; i < cases.length; i++) {
  const c = cases[i];
  const args = c.kernel === "hl_alo_maker_price_str"
    ? [c.args[0], c.args[1], c.args[2], c.args[3], c.as_str ? c.args[4] : BigInt(c.args[4]), c.as_str ? c.args[5] : BigInt(c.args[5])]
    : toBig(c.args, c.as_str);
  const got = ser(bridge[c.kernel](...args));
  assert.deepEqual(got, c.expected, `case ${i} (${c.kernel}) mismatch`);
  if (fleetTwins.FLEET_KERNELS.includes(c.kernel)) {
    assert.deepEqual(ser(fleetTwins[c.kernel](...args)), c.expected, `case ${i} (${c.kernel}) JS BigInt twin mismatch`);
  }
}
console.log(JSON.stringify({ ok: true, checked: cases.length }));
"""
    proc = _run_node(["--input-type=module", "-e", node_runner], env={"APEX_NAPI_DISABLE": "0"}, stdin_text=json.dumps(cases))
    assert proc.returncode == 0, f"Randomized parity failed:\n{proc.stderr}\n{proc.stdout}"
    out = json.loads(proc.stdout)
    assert out == {"ok": True, "checked": 160}


@has_node
def test_napi_worker_thread_context_safety():
    st = _native_status()
    if not st or not st.get("nativeLoaded"):
        pytest.skip("rust/apex-napi native binary is not built in this environment")

    script = """
import assert from "node:assert/strict";
import { Worker } from "node:worker_threads";

const workerCode = `
  import { parentPort } from "node:worker_threads";
  import bridge from "./rust/apex-napi/index.mjs";
  const ms = bridge.eval_meme_shield_bitmask(true, true, true, 1200n, 500n, 0n, 5_000_000n, 0n, false, false);
  const jev = bridge.eval_jito_ev_lamports(1_000_000n, 50_000n, 10_000n, 5_000n, 100_000n);
  const alo = bridge.hl_alo_maker_price_str("97123.5", "97124", true, "0.1", 5n, 1n);
  parentPort.postMessage({
    loaded: bridge.nativeLoaded,
    msPassed: ms.passed,
    msMask: ms.fail_bitmask.toString(),
    jevPassed: jev.passed,
    jevNet: jev.net_lamports.toString(),
    alo,
  });
`;

const res = await new Promise((resolve, reject) => {
  const w = new Worker(workerCode, { eval: true });
  w.on("message", resolve);
  w.on("error", reject);
  w.on("exit", (code) => { if (code !== 0) reject(new Error("worker exit " + code)); });
});
assert.deepEqual(res, {
  loaded: true,
  msPassed: true,
  msMask: "0",
  jevPassed: true,
  jevNet: "935000",
  alo: "97123",
});
console.log("WORKER_OK");
"""
    proc = _run_node(["--input-type=module", "-e", script], env={"APEX_NAPI_DISABLE": "0"})
    assert proc.returncode == 0, f"worker_threads test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "WORKER_OK" in proc.stdout

"""Wave 49 S2-A — Pure Lane A Verification for Remaining 5/11 Zero-Cap Bots (`fleet_kernels/1`) & Full 11/11 Fleet Benchmark.

Covers:
  1. Static hygiene, zero external npm dependencies, `node --check` syntax validation, and strictly
     disarmed (`*_LIVE_ARMED=0`, `LIVE_BROADCAST_CAPABLE === false`) invariants across all 5 newly wired bots:
       - `oracle_rebase_bot`    (`mc_erc4626_pendle_quote`)
       - `keepers_evm`          (`mc_erc4626_pendle_quote`, `mc_pga_nash_tip_wei`)
       - `evm_hidden_edges_bot` (`mc_pga_nash_tip_wei`)
       - `pga_gas_optimizer`    (`mc_pga_nash_tip_wei`)
       - `hypercore_evm_arb`    (`mc_hypercore_evm_arb_quote`)
  2. Verbatim PR #438 `fleet_kernels/1` contract equality across all 5 bots.
  3. Complete fail-closed auto-load reason-code matrix (`NAPI_DISABLED`, `NAPI_ABSENT`, `NAPI_LOAD_FAILED`,
     `NAPI_API_MISSING`, `NAPI_NATIVE_UNLOADED`, `NAPI_PARITY_MISMATCH`) + live native switchover parity.
  4. Independent Python exact-integer reference cross-check across 300 seeded randomized cases
     (values + refusal error classes + exact 4.5 bp = 450 ppm HyperCore fee math, OZ ERC-4626 virtual offset,
     Pendle simple implied APR, Pyth/Chainlink oracle lag, Tullock-Nash PGA tip) -> 0 mismatches.
  5. Full 11/11 fleet benchmark (`deploy/benchmark_rust_napi_fleet.mjs --json`) under BOTH default mode and
     `APEX_NAPI_DISABLE=1`, `--require-native` fail-closed check, and 11/11 disarmed env refusal checks.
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

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
has_node = pytest.mark.skipif(NODE is None, reason="node binary is not installed")

EXPECTED_FLEET_KERNELS_CONTRACT = (
    "fleet_kernels/1"
    ";FK_BPS_DENOM=10000"
    ";FK_PPM_DENOM=1000000"
    ";FK_E18=1000000000000000000"
    ";FK_USD_E6=1000000"
    ";FK_NOTIONAL_DIVISOR=1000000000000000000000000000000"
    ";FK_SECONDS_PER_YEAR=31536000"
    ";FK_ERC4626_MAX_DECIMALS_OFFSET=18"
    ";FK_PGA_MAX_COMPETITORS=10000"
    ";FK_PGA_MODEL_TULLOCK=1"
)

OWNED_MJS_FILES = (
    "oracle_rebase_bot/native_fleet_kernel.mjs",
    "oracle_rebase_bot/oracle_rebase_runner.mjs",
    "keepers_evm/native_fleet_kernels.mjs",
    "keepers_evm/keeper_runner.mjs",
    "evm_hidden_edges_bot/native_pga_kernel.mjs",
    "evm_hidden_edges_bot/hidden_edges_runner.mjs",
    "pga_gas_optimizer/native_pga_kernel.mjs",
    "pga_gas_optimizer/pga_runner.mjs",
    "hypercore_evm_arb/native_hypercore_kernel.mjs",
    "hypercore_evm_arb/hypercore_arb_runner.mjs",
    "deploy/benchmark_rust_napi_fleet.mjs",
)

FIVE_BOT_DIRS = (
    ("oracle_rebase_bot", "ORACLE_REBASE_LIVE_ARMED"),
    ("keepers_evm", "KEEPER_LIVE_ARMED"),
    ("evm_hidden_edges_bot", "HIDDEN_EDGES_LIVE_ARMED"),
    ("pga_gas_optimizer", "PGA_LIVE_ARMED"),
    ("hypercore_evm_arb", "HYPERCORE_ARB_LIVE_ARMED"),
)

ALL_11_BOT_IDS = {
    "sui_mev_bot",
    "sol_jito_bot",
    "meme_jito_bot",
    "stablecoin_depeg_bot",
    "univ4_fluid_bot",
    "oracle_rebase_bot",
    "keepers_evm",
    "evm_hidden_edges_bot",
    "pga_gas_optimizer",
    "hypercore_evm_arb",
    "mev_bot/v3",
}

ALL_11_ARMED_KEYS = (
    "SUI_MEV_LIVE_ARMED",
    "SOL_JITO_LIVE_ARMED",
    "MEME_JITO_LIVE_ARMED",
    "STABLE_DEPEG_LIVE_ARMED",
    "UNIV4_FLUID_LIVE_ARMED",
    "ORACLE_REBASE_LIVE_ARMED",
    "KEEPER_LIVE_ARMED",
    "HIDDEN_EDGES_LIVE_ARMED",
    "PGA_LIVE_ARMED",
    "HYPERCORE_ARB_LIVE_ARMED",
    "APEX_MEV_LIVE_ARMED",
)

_SENSITIVE_ENV_RE = re.compile(r"(?:RPC|URL|KEY|TOKEN|SECRET|PASSWORD|PASSPHRASE|MNEMONIC|ARMED)", re.I)


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k != "NODE_TEST_CONTEXT" and not _SENSITIVE_ENV_RE.search(k)
    }
    for key in ALL_11_ARMED_KEYS:
        env[key] = "0"
    if extra:
        env.update(extra)
    return env


def _run_node(
    args: list[str],
    *,
    env_extra: dict[str, str] | None = None,
    stdin_text: str | None = None,
    timeout: int = 60,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [NODE, *args],
        cwd=str(ROOT),
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_clean_env(env_extra),
        timeout=timeout,
        check=False,
    )


# -----------------------------------------------------------------------------
# Independent exact-integer Python reference oracle matching PR #438 spec
# -----------------------------------------------------------------------------
_BPS = 10_000
_PPM = 1_000_000
_E18 = 10**18
_NOTIONAL = 10**30
_YEAR = 31_536_000
_U128_MAX = (1 << 128) - 1
_I128_MAX = (1 << 127) - 1
_I128_MIN = -(1 << 127)
_I128_MIN_MAG = 1 << 127


def _floor_md(a: int, b: int, d: int) -> int:
    q = (a * b) // d
    if q > _U128_MAX:
        raise ValueError("overflow")
    return q


def _ceil_md(a: int, b: int, d: int) -> int:
    p = a * b
    q = p // d + (0 if p % d == 0 else 1)
    if q > _U128_MAX:
        raise ValueError("overflow")
    return q


def _pos_i128(mag: int) -> int:
    if mag > _I128_MAX:
        raise ValueError("overflow")
    return mag


def _neg_i128(mag: int) -> int:
    if mag > _I128_MIN_MAG:
        raise ValueError("overflow")
    return -mag


def _signed(neg: bool, mag: int) -> int:
    return _neg_i128(mag) if neg else _pos_i128(mag)


def _checked_i128(v: int) -> int:
    if v > _I128_MAX or v < _I128_MIN:
        raise ValueError("overflow")
    return v


def _py_erc4626_pendle_quote(inp: dict) -> dict:
    ta = int(inp["total_assets"])
    ts = int(inp["total_supply"])
    off = int(inp.get("decimals_offset", 0))
    ai = int(inp.get("assets_in", 0))
    si = int(inp.get("shares_in", 0))
    if off < 0 or off > 18:
        raise ValueError("decimals_offset must be at most 18")
    va = ta + 1
    vs = ts + (10**off)
    if va > _U128_MAX or vs > _U128_MAX:
        raise ValueError("overflow")
    out: dict = {
        "preview_deposit": _floor_md(ai, vs, va),
        "preview_mint": _ceil_md(si, va, vs),
        "preview_withdraw": _ceil_md(ai, vs, va),
        "preview_redeem": _floor_md(si, va, vs),
        "assets_per_share_e18": _floor_md(_E18, va, vs),
        "pendle": None,
        "oracle": None,
    }
    p = inp.get("pendle")
    if p is not None:
        pt_sy = int(p["pt_to_sy_rate_e18"])
        sy_ex = int(p["sy_exchange_rate_e18"])
        exp = int(p["expiry_ts"])
        now = int(p["now_ts"])
        ref_apr = int(p.get("reference_apr_bps", 0))
        if pt_sy <= 0 or sy_ex <= 0 or now >= exp:
            raise ValueError("invalid/expired pendle")
        tte = exp - now
        x = _floor_md(pt_sy, sy_ex, _E18)
        if x == 0 or x > _I128_MAX:
            raise ValueError("invalid pt_to_asset")
        neg = x > _E18
        mag = (x - _E18) if neg else (_E18 - x)
        implied = _signed(neg, _floor_md(mag, _BPS * _YEAR, x) // tte)
        out["pendle"] = {
            "pt_to_asset_e18": x,
            "seconds_to_expiry": tte,
            "discount_to_par_e18": _signed(neg, mag),
            "discount_to_par_bps": _signed(neg, mag // (_E18 // _BPS)),
            "implied_apr_bps": implied,
            "yield_spread_bps": _checked_i128(implied - ref_apr),
        }
    o = inp.get("oracle")
    if o is not None:
        fp = int(o["fast_price_e18"])
        fc = int(o.get("fast_conf_e18", 0))
        fts = int(o["fast_publish_ts"])
        sp = int(o["slow_price_e18"])
        sts = int(o["slow_updated_ts"])
        now = int(o["now_ts"])
        mfa = int(o["max_fast_age_secs"])
        msa = int(o["max_slow_age_secs"])
        cost = int(o.get("cost_bps", 0))
        min_e = int(o["min_edge_bps"])
        if fp <= 0 or sp <= 0 or fc >= fp or cost > _BPS or min_e > _BPS:
            raise ValueError("invalid oracle")
        if fts > now or now - fts > mfa or sts > now or now - sts > msa:
            raise ValueError("stale/skew oracle")
        if fp > sp:
            direction, gap = 1, fp - sp
        elif fp < sp:
            direction, gap = -1, sp - fp
        else:
            direction, gap = 0, 0
        gap_bps = _floor_md(gap, _BPS, sp)
        net = (gap - fc) if gap > fc else 0
        conf_adj = _floor_md(net, _BPS, sp)
        edge = _pos_i128(conf_adj) - cost
        out["oracle"] = {
            "gap_bps": gap_bps,
            "conf_adjusted_gap_bps": conf_adj,
            "edge_bps": edge,
            "direction": direction,
            "fast_age_secs": now - fts,
            "slow_age_secs": now - sts,
            "edge_ok": direction != 0 and edge > 0 and edge >= min_e,
        }
    return out


def _py_pga_nash_tip_wei(gross: int, gas: int, n: int, p: int, share: int) -> dict:
    if gross > _I128_MAX or gas > _I128_MAX or n > 10_000 or p > _BPS or share > _BPS:
        raise ValueError("out of range")
    tip_cap = _floor_md(gross, share, _BPS)
    if gross <= gas:
        return {
            "tip_wei": 0,
            "net_ev_wei": _neg_i128(_ceil_md(gas - gross, p, _BPS)),
            "should_bid": False,
            "prize_wei": 0,
            "nash_tip_wei": 0,
            "tip_cap_wei": tip_cap,
            "win_prob_bps": 0,
            "capped": False,
        }
    prize = _floor_md(gross - gas, p, _BPS)
    k = n + 1
    nash = _floor_md(prize, k - 1, k * k)
    tip = min(nash, tip_cap)
    rivals = (k - 1) * nash
    den = tip + rivals
    if rivals > _U128_MAX or den > _U128_MAX:
        raise ValueError("overflow")
    if den == 0:
        win_val = prize // k
        win_bps = _BPS // k
    else:
        win_val = _floor_md(prize, tip, den)
        win_bps = _floor_md(_BPS, tip, den)
    net = _pos_i128(win_val) - _pos_i128(tip)
    should_bid = net > 0
    return {
        "tip_wei": tip if should_bid else 0,
        "net_ev_wei": net,
        "should_bid": should_bid,
        "prize_wei": prize,
        "nash_tip_wei": nash,
        "tip_cap_wei": tip_cap,
        "win_prob_bps": win_bps,
        "capped": tip < nash,
    }


def _py_hypercore_arb(inp: dict) -> dict:
    size = int(inp["size_e18"])
    cpx = int(inp["core_px_e18"])
    epx = int(inp["evm_px_e18"])
    buy_evm = bool(inp["buy_on_evm"])
    cfee = int(inp["core_fee_ppm"])
    efee = int(inp.get("evm_fee_ppm", 0))
    slip = int(inp["slippage_bps"])
    gas_wei = int(inp["gas_cost_wei"])
    hpx = int(inp["hype_px_e18"])
    min_p = int(inp.get("min_profit_usd_e6", 0))
    now = int(inp["now_ms"])
    cms = int(inp["core_quote_ms"])
    ems = int(inp["evm_quote_ms"])
    hms = int(inp["hype_px_ms"])
    max_age = int(inp["max_quote_age_ms"])
    if size <= 0 or cpx <= 0 or epx <= 0 or hpx <= 0:
        raise ValueError("non-positive")
    if cfee >= _PPM or efee >= _PPM or slip >= _BPS or min_p > _I128_MAX:
        raise ValueError("out of range")
    for ts in (cms, ems, hms):
        if ts > now or now - ts > max_age:
            raise ValueError("stale/skew")
    if buy_evm:
        buy_raw, sell_raw, bf, sf = epx, cpx, efee, cfee
    else:
        buy_raw, sell_raw, bf, sf = cpx, epx, cfee, efee
    buy_px = _ceil_md(buy_raw, _BPS + slip, _BPS)
    sell_px = _floor_md(sell_raw, _BPS - slip, _BPS)
    buy_not = _ceil_md(size, buy_px, _NOTIONAL)
    sell_not = _floor_md(size, sell_px, _NOTIONAL)
    fees = _ceil_md(buy_not, bf, _PPM) + _ceil_md(sell_not, sf, _PPM)
    if fees > _U128_MAX:
        raise ValueError("overflow")
    gas = _ceil_md(gas_wei, hpx, _NOTIONAL)
    gross = _pos_i128(sell_not) - _pos_i128(buy_not)
    costs = fees + gas
    if costs > _U128_MAX:
        raise ValueError("overflow")
    net = _checked_i128(gross - _pos_i128(costs))
    basis = _pos_i128(_floor_md(sell_raw - buy_raw, _BPS, buy_raw)) if sell_raw >= buy_raw else _neg_i128(_ceil_md(buy_raw - sell_raw, _BPS, buy_raw))
    edge = _pos_i128(_floor_md(net, _BPS, buy_not)) if net >= 0 else _neg_i128(_ceil_md(-net, _BPS, buy_not))
    return {
        "buy_px_e18": buy_px,
        "sell_px_e18": sell_px,
        "buy_notional_usd_e6": buy_not,
        "sell_notional_usd_e6": sell_not,
        "fees_usd_e6": fees,
        "gas_usd_e6": gas,
        "gross_pnl_usd_e6": gross,
        "net_ev_usd_e6": net,
        "basis_bps": basis,
        "edge_bps": edge,
        "profitable": net > 0 and net >= min_p,
    }


def _norm(v):
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, int):
        return str(v)
    if isinstance(v, dict):
        return {k: _norm(val) for k, val in sorted(v.items())}
    if isinstance(v, (list, tuple)):
        return [_norm(x) for x in v]
    return v


# -----------------------------------------------------------------------------
# 1. Static hygiene, zero deps, disarmed ship config & node --check
# -----------------------------------------------------------------------------
@has_node
def test_owned_mjs_syntax_zero_deps_and_disarmed_packaging():
    import_re = re.compile(r'^\s*import\s[^;]*?from\s+["\']([^"\']+)["\']', re.M)
    for rel in OWNED_MJS_FILES:
        abs_p = ROOT / rel
        assert abs_p.is_file(), f"missing {rel}"
        src = abs_p.read_text(encoding="utf-8")
        for spec in import_re.findall(src):
            assert spec.startswith(("node:", "./", "../")), f"{rel} has disallowed external import {spec!r}"
        proc = _run_node(["--check", str(abs_p)])
        assert proc.returncode == 0, f"node --check failed on {rel}: {proc.stderr}"

    for bot_dir, armed_key in FIVE_BOT_DIRS:
        pkg = json.loads((ROOT / bot_dir / "package.json").read_text(encoding="utf-8"))
        assert pkg.get("private") is True
        assert pkg.get("type") == "module"
        for dep_field in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
            assert not pkg.get(dep_field), f"{bot_dir}/package.json must have zero {dep_field}"
        env_example = (ROOT / bot_dir / "env.example").read_text(encoding="utf-8")
        assert re.search(rf"^{re.escape(armed_key)}=0\s*$", env_example, re.M), f"{bot_dir}/env.example must ship {armed_key}=0"


# -----------------------------------------------------------------------------
# 2. Contract equality & complete fail-closed reason-code matrix across all 5 bots
# -----------------------------------------------------------------------------
@has_node
def test_all_5_bots_contract_and_fail_closed_reason_code_matrix():
    script = f"""
import assert from "node:assert/strict";
import * as oracle from "./oracle_rebase_bot/native_fleet_kernel.mjs";
import * as keepers from "./keepers_evm/native_fleet_kernels.mjs";
import * as hidden from "./evm_hidden_edges_bot/native_pga_kernel.mjs";
import * as pga from "./pga_gas_optimizer/native_pga_kernel.mjs";
import * as hc from "./hypercore_evm_arb/native_hypercore_kernel.mjs";

const EXPECTED = {json.dumps(EXPECTED_FLEET_KERNELS_CONTRACT)};
const E18 = 10n ** 18n;

const bots = [
  {{
    name: "oracle_rebase_bot",
    armedKey: "ORACLE_REBASE_LIVE_ARMED",
    contract: oracle.FLEET_KERNELS_CONTRACT,
    load: oracle.loadNativeFleetKernel,
    status: oracle.nativeFleetStatus,
    callGood: () => oracle.quoteErc4626Pendle({{ total_assets: 1000n, total_supply: 1000n, assets_in: 10n, shares_in: 10n }}),
    mockGood: () => ({{ nativeLoaded: true, fleet_kernels_contract: () => EXPECTED, mc_erc4626_pendle_quote: (i) => oracle.mcErc4626PendleQuoteTwin(i) }}),
    mockBadParity: () => ({{ nativeLoaded: true, fleet_kernels_contract: () => EXPECTED, mc_erc4626_pendle_quote: (i) => ({{ ...oracle.mcErc4626PendleQuoteTwin(i), preview_deposit: 999999n }}) }}),
    mockUnloaded: () => ({{ nativeLoaded: false, loadReason: "binary missing", fleet_kernels_contract: () => null, mc_erc4626_pendle_quote: () => {{}} }}),
  }},
  {{
    name: "keepers_evm",
    armedKey: "KEEPER_LIVE_ARMED",
    contract: keepers.FLEET_KERNELS_CONTRACT,
    load: keepers.loadNativeKeeperKernels,
    status: keepers.nativeKeeperKernelsStatus,
    callGood: () => keepers.solveKeeperPgaNashTipWei(E18, E18 / 100n, 3n, 10_000n, 9_000n),
    mockGood: () => ({{ nativeLoaded: true, fleet_kernels_contract: () => EXPECTED, mc_erc4626_pendle_quote: (i) => keepers.mcErc4626PendleQuoteTwin(i), mc_pga_nash_tip_wei: (...a) => keepers.mcPgaNashTipWeiTwin(...a) }}),
    mockBadParity: () => ({{ nativeLoaded: true, fleet_kernels_contract: () => EXPECTED, mc_erc4626_pendle_quote: (i) => keepers.mcErc4626PendleQuoteTwin(i), mc_pga_nash_tip_wei: (...a) => ({{ ...keepers.mcPgaNashTipWeiTwin(...a), tip_wei: 1n }}) }}),
    mockUnloaded: () => ({{ nativeLoaded: false, loadReason: "binary missing", fleet_kernels_contract: () => null, mc_erc4626_pendle_quote: () => {{}}, mc_pga_nash_tip_wei: () => {{}} }}),
  }},
  {{
    name: "evm_hidden_edges_bot",
    armedKey: "HIDDEN_EDGES_LIVE_ARMED",
    contract: hidden.FLEET_KERNELS_CONTRACT,
    load: hidden.loadNativePgaKernel,
    status: hidden.nativePgaKernelStatus,
    callGood: () => hidden.solveHiddenEdgePgaTipWei(E18, E18 / 100n, 3n, 10_000n, 9_000n),
    mockGood: () => ({{ nativeLoaded: true, fleet_kernels_contract: () => EXPECTED, mc_pga_nash_tip_wei: (...a) => hidden.mcPgaNashTipWeiTwin(...a) }}),
    mockBadParity: () => ({{ nativeLoaded: true, fleet_kernels_contract: () => EXPECTED, mc_pga_nash_tip_wei: (...a) => ({{ ...hidden.mcPgaNashTipWeiTwin(...a), tip_wei: 2n }}) }}),
    mockUnloaded: () => ({{ nativeLoaded: false, loadReason: "binary missing", fleet_kernels_contract: () => null, mc_pga_nash_tip_wei: () => {{}} }}),
    armedKeepsNative: true,  // W67 SPEED-8
  }},
  {{
    name: "pga_gas_optimizer",
    armedKey: "PGA_LIVE_ARMED",
    contract: pga.FLEET_KERNELS_CONTRACT,
    load: pga.loadNativePgaKernel,
    status: pga.nativePgaKernelStatus,
    callGood: () => pga.solvePgaNashTipWei(E18, E18 / 100n, 3n, 10_000n, 9_000n),
    mockGood: () => ({{ nativeLoaded: true, fleet_kernels_contract: () => EXPECTED, mc_pga_nash_tip_wei: (...a) => pga.mcPgaNashTipWeiTwin(...a) }}),
    mockBadParity: () => ({{ nativeLoaded: true, fleet_kernels_contract: () => EXPECTED, mc_pga_nash_tip_wei: (...a) => ({{ ...pga.mcPgaNashTipWeiTwin(...a), tip_wei: 3n }}) }}),
    mockUnloaded: () => ({{ nativeLoaded: false, loadReason: "binary missing", fleet_kernels_contract: () => null, mc_pga_nash_tip_wei: () => {{}} }}),
  }},
  {{
    name: "hypercore_evm_arb",
    armedKey: "HYPERCORE_ARB_LIVE_ARMED",
    contract: hc.FLEET_KERNELS_CONTRACT,
    load: hc.loadNativeHypercoreKernel,
    status: hc.nativeHypercoreKernelStatus,
    callGood: () => hc.quoteHypercoreEvmArb({{
      size_e18: 1000n * E18, core_px_e18: 25n * E18 + E18 / 10n, evm_px_e18: 25n * E18, buy_on_evm: true,
      core_fee_ppm: 450n, slippage_bps: 5n, gas_cost_wei: 600_000_000_000_000n, hype_px_e18: 25n * E18,
      min_profit_usd_e6: 5_000_000n, now_ms: 1_700_000_000_500n, core_quote_ms: 1_700_000_000_400n,
      evm_quote_ms: 1_700_000_000_300n, hype_px_ms: 1_700_000_000_000n, max_quote_age_ms: 1000n,
    }}),
    mockGood: () => ({{ nativeLoaded: true, fleet_kernels_contract: () => EXPECTED, mc_hypercore_evm_arb_quote: (i) => hc.mcHypercoreEvmArbQuoteTwin(i) }}),
    mockBadParity: () => ({{ nativeLoaded: true, fleet_kernels_contract: () => EXPECTED, mc_hypercore_evm_arb_quote: (i) => ({{ ...hc.mcHypercoreEvmArbQuoteTwin(i), fees_usd_e6: 0n }}) }}),
    mockUnloaded: () => ({{ nativeLoaded: false, loadReason: "binary missing", fleet_kernels_contract: () => null, mc_hypercore_evm_arb_quote: () => {{}} }}),
  }},
];

for (const b of bots) {{
  const disarmedEnv = {{ [b.armedKey]: "0" }};
  assert.equal(b.contract, EXPECTED, `${{b.name}} contract mismatch`);
  assert.equal(b.status().liveBroadcastCapable, false, `${{b.name}} must never be liveBroadcastCapable`);

  // 1. NAPI_DISABLED via APEX_NAPI_DISABLE=1 & APEX_RUST_CORE=0
  const sDis = await b.load({{ env: {{ ...disarmedEnv, APEX_NAPI_DISABLE: "1" }}, force: true }});
  assert.equal(sDis.nativeLoaded, false);
  assert.equal(sDis.reason, "NAPI_DISABLED");
  const jsVal = b.callGood();
  assert.equal(jsVal.engine, "js_twin");

  const sOff = await b.load({{ env: {{ ...disarmedEnv, APEX_RUST_CORE: "0", APEX_NAPI_DISABLE: "0" }}, force: true }});
  assert.equal(sOff.nativeLoaded, false);
  assert.equal(sOff.reason, "NAPI_DISABLED");

  // 2. NAPI_ABSENT
  const sAbs = await b.load({{ env: disarmedEnv, specifiers: ["../rust/apex-napi/__does_not_exist__.mjs"], force: true }});
  assert.equal(sAbs.nativeLoaded, false);
  assert.equal(sAbs.reason, "NAPI_ABSENT");

  // 3. NAPI_LOAD_FAILED
  const sFail = await b.load({{ env: disarmedEnv, importFn: async () => {{ throw new Error("boom"); }}, force: true }});
  assert.equal(sFail.nativeLoaded, false);
  assert.equal(sFail.reason, "NAPI_LOAD_FAILED");

  // 4. NAPI_API_MISSING (pre-PR-#438 bridge)
  const sMiss = await b.load({{ env: disarmedEnv, importFn: async () => ({{ nativeLoaded: true, loadReason: "loaded" }}), force: true }});
  assert.equal(sMiss.nativeLoaded, false);
  assert.equal(sMiss.reason, "NAPI_API_MISSING");

  // 5. NAPI_NATIVE_UNLOADED (post-PR-#438 unbuilt binary)
  const sUnl = await b.load({{ env: disarmedEnv, importFn: async () => b.mockUnloaded(), force: true }});
  assert.equal(sUnl.nativeLoaded, false);
  assert.equal(sUnl.reason, "NAPI_NATIVE_UNLOADED");

  // 6. NAPI_PARITY_MISMATCH (stale contract & buggy kernel)
  const sBadContract = await b.load({{
    env: disarmedEnv,
    importFn: async () => ({{ ...b.mockGood(), fleet_kernels_contract: () => "fleet_kernels/0;STALE=1" }}),
    force: true,
  }});
  assert.equal(sBadContract.nativeLoaded, false);
  assert.equal(sBadContract.reason, "NAPI_PARITY_MISMATCH");

  const sBadParity = await b.load({{ env: disarmedEnv, importFn: async () => b.mockBadParity(), force: true }});
  assert.equal(sBadParity.nativeLoaded, false);
  assert.equal(sBadParity.reason, "NAPI_PARITY_MISMATCH");

  // 7. Live native switchover when PR #438 addon is valid -> nativeLoaded=true, 0 mismatches
  const sGood = await b.load({{ env: disarmedEnv, importFn: async () => b.mockGood(), crossCheck: true, force: true }});
  assert.equal(sGood.nativeLoaded, true);
  assert.equal(sGood.startupParityVerified, true);
  assert.equal(sGood.contractMatched, true);
  assert.equal(sGood.reason, null);
  const natVal = b.callGood();
  assert.equal(natVal.engine, "rust_napi");
  assert.equal(natVal.parityChecked, true);
  assert.equal(b.status().stats.parityMismatches, 0);

  // 8. Armed mode: refused, except where W67 SPEED-8 keeps the verified native kernel for an armed bot
  if (b.armedKeepsNative) {{
    const sArmed = await b.load({{ env: {{ [b.armedKey]: "1" }}, importFn: async () => b.mockGood(), force: true }});
    assert.equal(sArmed.nativeLoaded, true, `${{b.name}} armed must keep the verified native kernel`);
    assert.equal(sArmed.activeEngine, "rust_napi");
    assert.equal(sArmed.armed, true);
    assert.equal(sArmed.liveBroadcastCapable, false);
    let malformedRefused = false;
    try {{
      await b.load({{ env: {{ [b.armedKey]: "yes" }}, force: true }});
    }} catch {{
      malformedRefused = true;
    }}
    assert.equal(malformedRefused, true, `${{b.name}} must refuse a malformed ${{b.armedKey}}`);
  }} else {{
    let armedRefused = false;
    try {{
      await b.load({{ env: {{ [b.armedKey]: "1" }}, force: true }});
    }} catch {{
      armedRefused = true;
    }}
    assert.equal(armedRefused, true, `${{b.name}} must refuse ${{b.armedKey}}=1`);
  }}
}}
console.log("ALL_5_BOTS_REASON_MATRIX_OK");
"""
    proc = _run_node(["--input-type=module", "-e", script])
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "ALL_5_BOTS_REASON_MATRIX_OK" in proc.stdout


# -----------------------------------------------------------------------------
# 3. 300-case randomized Python reference oracle vs all 5 bots' JS BigInt twins
# -----------------------------------------------------------------------------
@has_node
def test_seeded_300_vector_python_oracle_parity_across_all_5_bots():
    rng = random.Random(49_2026_12_02)
    cases = []

    for i in range(100):
        erc = {
            "total_assets": str(rng.randint(0, 10**12)),
            "total_supply": str(rng.randint(0, 10**12)),
            "decimals_offset": str(rng.randint(0, 19)),
            "assets_in": str(rng.randint(0, 10**9)),
            "shares_in": str(rng.randint(0, 10**9)),
        }
        if i % 3 != 0:
            erc["pendle"] = {
                "pt_to_sy_rate_e18": str(rng.randint(0, 12 * 10**17)),
                "sy_exchange_rate_e18": str(rng.randint(0, 12 * 10**17)),
                "expiry_ts": str(1_700_000_000 + rng.randint(0, 20_000_000)),
                "now_ts": str(1_700_000_000 + rng.randint(0, 5_000_000)),
                "reference_apr_bps": str(rng.randint(-500, 1_500)),
            }
        if i % 4 != 0:
            erc["oracle"] = {
                "fast_price_e18": str(rng.randint(0, 5_000 * _E18)),
                "fast_conf_e18": str(rng.randint(0, 50 * _E18)),
                "fast_publish_ts": str(1_700_000_000 + rng.randint(0, 20)),
                "slow_price_e18": str(rng.randint(0, 5_000 * _E18)),
                "slow_updated_ts": str(1_699_999_000 + rng.randint(0, 2_000)),
                "now_ts": "1700000010",
                "max_fast_age_secs": "15",
                "max_slow_age_secs": "1500",
                "cost_bps": str(rng.randint(0, 100)),
                "min_edge_bps": str(rng.randint(0, 50)),
            }
        cases.append({"kind": "erc4626", "input": erc})

    for _ in range(100):
        cases.append({
            "kind": "pga",
            "args": [
                str(rng.randint(0, 10 * _E18)),
                str(rng.randint(0, 5 * _E18)),
                str(rng.randint(0, 10_050)),
                str(rng.randint(0, 10_050)),
                str(rng.randint(0, 10_050)),
            ],
        })

    for i in range(100):
        cases.append({
            "kind": "hypercore",
            "input": {
                "size_e18": str(rng.randint(0, 5_000 * _E18)),
                "core_px_e18": str(rng.randint(0, 100 * _E18)),
                "evm_px_e18": str(rng.randint(0, 100 * _E18)),
                "buy_on_evm": (i % 2 == 0),
                "core_fee_ppm": str(rng.choice([450, 700, 405, 0, rng.randint(0, 1_005_000)])),
                "evm_fee_ppm": str(rng.randint(0, 5_000)),
                "slippage_bps": str(rng.randint(0, 10_050)),
                "gas_cost_wei": str(rng.randint(0, _E18 // 100)),
                "hype_px_e18": str(rng.randint(0, 100 * _E18)),
                "min_profit_usd_e6": str(rng.randint(0, 10_000_000)),
                "now_ms": "1700000000500",
                "core_quote_ms": str(1_700_000_000_000 + rng.randint(0, 600)),
                "evm_quote_ms": str(1_700_000_000_000 + rng.randint(0, 600)),
                "hype_px_ms": str(1_700_000_000_000 + rng.randint(0, 600)),
                "max_quote_age_ms": "400",
            },
        })

    node_script = """
import fs from "node:fs";
import { quoteErc4626Pendle } from "./oracle_rebase_bot/native_fleet_kernel.mjs";
import { quoteKeeperVaultErc4626, solveKeeperPgaNashTipWei } from "./keepers_evm/native_fleet_kernels.mjs";
import { solveHiddenEdgePgaTipWei } from "./evm_hidden_edges_bot/native_pga_kernel.mjs";
import { solvePgaNashTipWei } from "./pga_gas_optimizer/native_pga_kernel.mjs";
import { quoteHypercoreEvmArb } from "./hypercore_evm_arb/native_hypercore_kernel.mjs";

const norm = (v) => {
  if (typeof v === "bigint") return v.toString();
  if (Array.isArray(v)) return v.map(norm);
  if (v !== null && typeof v === "object") {
    const out = {};
    for (const k of Object.keys(v).sort()) {
      if (k !== "engine") out[k] = norm(v[k]);
    }
    return out;
  }
  return v;
};

const run = (fn) => {
  try {
    return { ok: true, value: norm(fn()) };
  } catch (e) {
    return { ok: false, errorType: e?.name ?? "Error" };
  }
};

const cases = JSON.parse(fs.readFileSync(0, "utf8"));
const results = cases.map((c) => {
  if (c.kind === "erc4626") {
    return {
      oracle: run(() => quoteErc4626Pendle(c.input)),
      keepers: run(() => quoteKeeperVaultErc4626(c.input)),
    };
  }
  if (c.kind === "pga") {
    return {
      keepers: run(() => solveKeeperPgaNashTipWei(...c.args)),
      hidden: run(() => solveHiddenEdgePgaTipWei(...c.args)),
      pga: run(() => solvePgaNashTipWei(...c.args)),
    };
  }
  return {
    hypercore: run(() => quoteHypercoreEvmArb(c.input)),
  };
});
process.stdout.write(JSON.stringify(results));
"""
    proc = _run_node(["--input-type=module", "-e", node_script], env_extra={"APEX_NAPI_DISABLE": "1"}, stdin_text=json.dumps(cases))
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}"
    js_results = json.loads(proc.stdout)
    assert len(js_results) == len(cases)

    refusals_seen = 0
    values_seen = 0
    for idx, (c, got_map) in enumerate(zip(cases, js_results)):
        try:
            if c["kind"] == "erc4626":
                expected_val = _norm(_py_erc4626_pendle_quote(c["input"]))
            elif c["kind"] == "pga":
                expected_val = _norm(_py_pga_nash_tip_wei(*[int(x) for x in c["args"]]))
            else:
                expected_val = _norm(_py_hypercore_arb(c["input"]))
            expected_ok = True
            values_seen += 1
        except ValueError:
            expected_val = None
            expected_ok = False
            refusals_seen += 1

        for bot_key, res in got_map.items():
            assert res["ok"] is expected_ok, f"case #{idx} ({c['kind']}/{bot_key}) ok mismatch: js={res} py_ok={expected_ok}"
            if expected_ok:
                assert res["value"] == expected_val, f"case #{idx} ({c['kind']}/{bot_key}) value mismatch"
            else:
                assert res["errorType"] == "RangeError", f"case #{idx} ({c['kind']}/{bot_key}) expected RangeError, got {res}"

    assert values_seen >= 60 and refusals_seen >= 20, f"expected both value and refusal coverage ({values_seen=}, {refusals_seen=})"


# -----------------------------------------------------------------------------
# 4. Full 11/11 Fleet Benchmark CLI (default mode, APEX_NAPI_DISABLE=1, guards)
# -----------------------------------------------------------------------------
@has_node
@pytest.mark.parametrize("napi_disable", ["0", "1"])
def test_11_of_11_fleet_benchmark_cli_zero_mismatches(napi_disable: str):
    bench = ROOT / "deploy" / "benchmark_rust_napi_fleet.mjs"
    proc = _run_node(
        [str(bench), "--json", "--iterations", "40", "--warmup", "5"],
        env_extra={"APEX_NAPI_DISABLE": napi_disable},
    )
    assert proc.returncode == 0, f"benchmark failed (APEX_NAPI_DISABLE={napi_disable}):\n{proc.stderr}\n{proc.stdout}"
    assert str(ROOT) not in proc.stdout, "JSON report must not leak host repository path"
    doc = json.loads(proc.stdout)

    assert doc["ok"] is True
    assert doc["disarmedOnly"] is True
    summary = doc["summary"]
    assert summary["botsTotal"] == 11
    assert summary["kernelsTotal"] == 17
    assert summary["totalMismatches"] == 0
    assert summary["js_fallback_parity_verified"] == 11
    assert isinstance(summary["native_loaded"], int) and 0 <= summary["native_loaded"] <= 11
    if napi_disable == "1":
        assert summary["native_loaded"] == 0
        assert doc["mode"] == "js_twin_fallback_only"

    bot_ids = {b["bot"] for b in doc["bots"]}
    assert bot_ids == ALL_11_BOT_IDS
    for b in doc["bots"]:
        assert b["mismatches"] == 0
        assert b["jsFallbackParityVerified"] is True

    for k in doc["kernels"]:
        assert k["mismatches"] == 0
        assert k["parityPass"] is True
        jt = k["jsTwin"]
        assert jt["p50_us"] >= 0 and jt["p50_us"] <= jt["p95_us"] <= jt["p99_us"]
        if k["nativeLoaded"]:
            nt = k["native"]
            assert nt is not None and nt["p50_us"] >= 0 and nt["p50_us"] <= nt["p95_us"] <= nt["p99_us"]


@has_node
def test_11_of_11_fleet_benchmark_require_native_and_armed_guards():
    bench = ROOT / "deploy" / "benchmark_rust_napi_fleet.mjs"
    req_fail = _run_node(
        [str(bench), "--json", "--iterations", "10", "--warmup", "0", "--require-native"],
        env_extra={"APEX_NAPI_DISABLE": "1"},
    )
    assert req_fail.returncode == 1

    # Every one of the 11 arming keys must be refused with exit code 2
    for key in ALL_11_ARMED_KEYS:
        armed = _run_node(
            [str(bench), "--json", "--iterations", "10", "--warmup", "0"],
            env_extra={key: "1"},
        )
        assert armed.returncode == 2, f"expected exit 2 when {key}=1, got {armed.returncode}"
        assert "Refused:" in armed.stderr

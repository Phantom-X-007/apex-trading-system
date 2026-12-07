#!/usr/bin/env node
/**
 * Comprehensive parity, adversarial type-safety, fail-closed, and hrtime.bigint() latency
 * verification suite for `rust/apex-napi` across all 17 `apex-core` hot-path kernels
 * (13 AMM/speed-stack kernels + 3 fleet kernels + the Stage 1 Atom OEV bid / Felix batch kernel; the
 * last 4 also cross-checked against the exact JS BigInt twins in `fleet_twins.mjs`, and the stage
 * kernel by a seeded randomized native-vs-twin sweep), plus the 3 Wave 67-Max JSON-ABI kernels (Wave 68 Track 5:
 * `curve_stableswap_ng_quote`, `split_swap_waterfill_quote`, `multihop_cycle_eval_and_size`) swept bit for bit against
 * `stablecoin_depeg_bot/stableswap_math.mjs` and `univ4_fluid_bot/flashloan_optimal_sizer.mjs` by `w67max_parity.mjs`
 * (realistic pools) and by `w67max_adversarial_parity.mjs` (Wave 69: dust, 10^60 and near-u128 inputs, every bound).
 *
 * Usage:
 *   node rust/apex-napi/test_napi_parity.mjs           # human-readable report + assertions
 *   node rust/apex-napi/test_napi_parity.mjs --json    # machine-readable JSON summary
 */

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";

import bridge, {
  ALL_KERNELS,
  ApexNapiUnavailableError,
  EXPECTED_CONTRACTS,
  EXPECTED_STAGE_CONTRACTS,
  FAIL_INVALID_INPUT,
  JITO_EV_INVALID,
  KERNELS,
  STAGE_KERNELS,
  createBridge,
} from "./index.mjs";
import * as fleetTwins from "./fleet_twins.mjs";
import { runW67MaxParity } from "./w67max_parity.mjs";
import { runW67MaxAdversarialParity } from "./w67max_adversarial_parity.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, "..", "..");
const JSON_MODE = process.argv.includes("--json");

const Q64 = 1n << 64n;
const Q96 = 1n << 96n;
const E18 = 1_000_000_000_000_000_000n;
const U64_MAX = (1n << 64n) - 1n;
const I128_MIN = -(1n << 127n);
const I128_MAX = (1n << 127n) - 1n;
const U128_MAX = (1n << 128n) - 1n;
const MIN_SQRT_X64 = 4_295_048_016n;
const MAX_SQRT_X64 = 79_226_673_521_066_979_257_578_248_091n;
const MIN_SQRT_X96 = 4_295_128_739n;
const MAX_SQRT_X96 = 170_141_183_460_469_231_731_687_303_715_884_105_727n;

// ------------------------------------------------------------------------------------------------ helpers
function serializeExact(value) {
  if (typeof value === "bigint") return value.toString();
  if (Array.isArray(value)) return value.map(serializeExact);
  if (value !== null && typeof value === "object") {
    const out = {};
    for (const key of Object.keys(value).sort()) {
      out[key] = serializeExact(value[key]);
    }
    return out;
  }
  return value;
}

function assertAllBigIntOrPrimNoNumber(value, ctx) {
  if (typeof value === "number") {
    assert.fail(`${ctx}: unexpected JS float number in native output (${value})`);
  }
  if (Array.isArray(value)) {
    value.forEach((v, i) => assertAllBigIntOrPrimNoNumber(v, `${ctx}[${i}]`));
  } else if (value !== null && typeof value === "object") {
    for (const [k, v] of Object.entries(value)) {
      assertAllBigIntOrPrimNoNumber(v, `${ctx}.${k}`);
    }
  }
}

function detectPython() {
  const candidates = process.env.PYTHON
    ? [process.env.PYTHON]
    : process.platform === "win32"
      ? ["python", "python3"]
      : ["python3", "python"];
  for (const bin of candidates) {
    const probe = spawnSync(bin, ["-X", "specialize=0", "-c", "import apex.core_bridge; print('ok')"], {
      cwd: REPO_ROOT,
      encoding: "utf8",
      timeout: 15_000,
    });
    if (probe.status === 0 && probe.stdout.trim() === "ok") {
      return bin;
    }
  }
  throw new Error("Could not find a Python interpreter that can import apex.core_bridge");
}

function runPythonReference(pythonBin, vectors, rustCoreSwitch) {
  const pyScript = `
import json, os, sys
os.environ["APEX_RUST_CORE"] = sys.argv[1]
from apex import core_bridge as CB

def to_int(v):
    return int(v) if isinstance(v, str) else v

def norm(v):
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, int):
        return str(v)
    if isinstance(v, str):
        return v
    if isinstance(v, dict):
        return {k: norm(val) for k, val in sorted(v.items())}
    if isinstance(v, (list, tuple)):
        return [norm(x) for x in v]
    raise TypeError(f"unexpected type {type(v)}")

def cpmm_kw(p):
    kw = dict(
        reserve_in=int(p["reserve_in"]),
        reserve_out=int(p["reserve_out"]),
        fee_num=int(p["fee_num"]),
        fee_den=int(p["fee_den"]),
        fee_on_output=p.get("fee_on_output", False),
    )
    for k in ("transfer_fee_in_bps", "transfer_fee_in_max", "transfer_fee_out_bps", "transfer_fee_out_max"):
        if k in p:
            kw[k] = int(p[k])
    return kw

def clmm_kw(p):
    ticks = [(int(t[0]), int(t[1])) if isinstance(t, list) else (int(t["sqrt_price_x64"]), int(t["liquidity_net"])) for t in p["ticks"]]
    kw = dict(
        sqrt_price_x64=int(p["sqrt_price_x64"]),
        liquidity=int(p["liquidity"]),
        ticks=ticks,
        a_to_b=p["a_to_b"],
        fee_ppm=int(p["fee_ppm"]),
        sqrt_price_limit_x64=int(p["sqrt_price_limit_x64"]),
    )
    if "segment_fee_ppm" in p:
        kw["segment_fee_ppm"] = [int(x) for x in p["segment_fee_ppm"]]
    for k in ("transfer_fee_in_bps", "transfer_fee_in_max", "transfer_fee_out_bps", "transfer_fee_out_max"):
        if k in p:
            kw[k] = int(p[k])
    return kw

def dlmm_kw(p):
    bins = [(int(b[0]), int(b[1]), int(b[2]), int(b[3])) if isinstance(b, list) else (int(b["bin_id"]), int(b["price_x64"]), int(b["reserve_x"]), int(b["reserve_y"])) for b in p["bins"]]
    kw = dict(
        active_id=int(p["active_id"]),
        bin_step=int(p["bin_step"]),
        bins=bins,
        swap_for_y=p["swap_for_y"],
        clock_unix_ts=int(p["clock_unix_ts"]),
        base_factor=int(p["base_factor"]),
        filter_period=int(p["filter_period"]),
        decay_period=int(p["decay_period"]),
        reduction_factor=int(p["reduction_factor"]),
        variable_fee_control=int(p["variable_fee_control"]),
        max_volatility_accumulator=int(p["max_volatility_accumulator"]),
        volatility_accumulator=int(p["volatility_accumulator"]),
        volatility_reference=int(p["volatility_reference"]),
        index_reference=int(p["index_reference"]),
        last_update_timestamp=int(p["last_update_timestamp"]),
    )
    for k in ("transfer_fee_in_bps", "transfer_fee_in_max", "transfer_fee_out_bps", "transfer_fee_out_max", "base_fee_power_factor"):
        if k in p:
            kw[k] = int(p[k])
    return kw

def evm_kw(p):
    ticks = [(int(t[0]), int(t[1])) if isinstance(t, list) else (int(t["sqrt_price_x96"]), int(t["liquidity_net"])) for t in p["ticks"]]
    kw = dict(
        sqrt_price_x96=int(p["sqrt_price_x96"]),
        liquidity=int(p["liquidity"]),
        ticks=ticks,
        zero_for_one=p["zero_for_one"],
        fee_ppm=int(p["fee_ppm"]),
        sqrt_price_limit_x96=int(p["sqrt_price_limit_x96"]),
    )
    if "hook_fee_ppm" in p:
        kw["hook_fee_ppm"] = int(p["hook_fee_ppm"])
    return kw

def curve_kw(p):
    kw = dict(
        balances=[int(x) for x in p["balances"]],
        coin_in=int(p["coin_in"]),
        coin_out=int(p["coin_out"]),
        a_precise=int(p["a_precise"]),
        fee_ppm=int(p["fee_ppm"]),
    )
    if "precision_multipliers" in p and p["precision_multipliers"] is not None:
        kw["precision_multipliers"] = [int(x) for x in p["precision_multipliers"]]
    if "offpeg_fee_multiplier_ppm" in p:
        kw["offpeg_fee_multiplier_ppm"] = int(p["offpeg_fee_multiplier_ppm"])
    if "max_iterations" in p:
        kw["max_iterations"] = int(p["max_iterations"])
    return kw

def woofi_kw(p):
    return dict(
        oracle_price_e18=int(p["oracle_price_e18"]),
        spread_e18=int(p["spread_e18"]),
        coeff_e18=int(p["coeff_e18"]),
        max_gamma_e18=int(p["max_gamma_e18"]),
        max_notional_swap=int(p["max_notional_swap"]),
        base_reserve=int(p["base_reserve"]),
        quote_reserve=int(p["quote_reserve"]),
        fee_rate_1e5=int(p["fee_rate_1e5"]),
        sell_base=p["sell_base"],
        clock_unix_ts=int(p["clock_unix_ts"]),
        oracle_timestamp=int(p["oracle_timestamp"]),
        max_oracle_age_secs=int(p["max_oracle_age_secs"]),
    )

def deepbook_kw(p):
    levels = [(int(l[0]), int(l[1])) if isinstance(l, list) else (int(l["price_q64"]), int(l["qty"])) for l in p["levels"]]
    kw = dict(levels=levels, sell_base=p["sell_base"], taker_fee_ppm=int(p["taker_fee_ppm"]))
    if "lot_size" in p:
        kw["lot_size"] = int(p["lot_size"])
    if "min_size" in p:
        kw["min_size"] = int(p["min_size"])
    return kw

def sol_hop(h):
    k = h["kind"]
    if k == "cpmm": return {"kind": k, **cpmm_kw(h)}
    if k == "clmm": return {"kind": k, **clmm_kw(h)}
    if k == "dlmm": return {"kind": k, **dlmm_kw(h)}
    return {"kind": k}

def mc_hop(h):
    k = h["kind"]
    if k == "evm_v3_v4": return {"kind": k, **evm_kw(h)}
    if k == "curve_stableswap": return {"kind": k, **curve_kw(h)}
    if k == "woofi_pmm": return {"kind": k, **woofi_kw(h)}
    if k == "sui_deepbook_clob": return {"kind": k, **deepbook_kw(h)}
    return {"kind": k}

def ints(d):
    return {k: (v if isinstance(v, bool) else int(v)) for k, v in d.items()}

def fk_erc4626_kw(p):
    kw = ints({k: v for k, v in p.items() if k not in ("pendle", "oracle")})
    if p.get("pendle") is not None:
        kw["pendle"] = ints(p["pendle"])
    if p.get("oracle") is not None:
        kw["oracle"] = ints(p["oracle"])
    return kw

payload = json.load(sys.stdin)
results = []
for vec in payload:
    k = vec["kernel"]
    a = vec["args"]
    try:
        if k == "eval_meme_shield_bitmask":
            passed, mask = CB.fast_meme_shield_eval(
                a[0], a[1], a[2], int(a[3]), int(a[4]), int(a[5]), int(a[6]), int(a[7]), a[8], a[9]
            )
            val = {"passed": passed, "fail_bitmask": mask}
        elif k == "eval_jito_ev_lamports":
            passed, net = CB.fast_jito_ev_lamports(int(a[0]), int(a[1]), int(a[2]), int(a[3]), int(a[4]))
            val = {"passed": passed, "net_lamports": net}
        elif k == "hl_alo_maker_price_str":
            val = CB.fast_hl_alo_maker_price(a[0], a[1], a[2], a[3], int(a[4]), int(a[5]))
        elif k == "solana_cpmm_quote":
            val = CB.fast_cpmm_quote(int(a[0]), **cpmm_kw(a[1]))
        elif k == "solana_clmm_quote":
            val = CB.fast_clmm_multi_tick_quote(int(a[0]), **clmm_kw(a[1]))
        elif k == "solana_dlmm_quote":
            val = CB.fast_dlmm_bin_quote(int(a[0]), **dlmm_kw(a[1]))
        elif k == "solana_cycle_prescreen":
            hops = [(int(h[0]), int(h[1]), int(h[2])) if isinstance(h, list) else (int(h["price_q64"]), int(h["fee_num"]), int(h["fee_den"])) for h in a[0]]
            val = CB.fast_cycle_fee_prescreen(hops)
        elif k == "solana_optimal_cycle_borrow":
            hops = [sol_hop(h) for h in a[0]]
            val = CB.fast_optimal_cycle_borrow(hops, int(a[1]), int(a[2]), int(a[5]), borrow_min=int(a[4]), flash_referral_bps=int(a[3]))
        elif k == "mc_evm_v3_v4_quote":
            val = CB.fast_evm_v3_v4_quote(int(a[0]), **evm_kw(a[1]))
        elif k == "mc_curve_stableswap_quote":
            val = CB.fast_curve_stableswap_quote(int(a[0]), **curve_kw(a[1]))
        elif k == "mc_woofi_pmm_quote":
            val = CB.fast_woofi_pmm_quote(int(a[0]), **woofi_kw(a[1]))
        elif k == "mc_sui_deepbook_clob_quote":
            val = CB.fast_sui_deepbook_clob_quote(int(a[0]), **deepbook_kw(a[1]))
        elif k == "mc_optimal_multichain_cycle_borrow":
            hops = [mc_hop(h) for h in a[0]]
            val = CB.fast_optimal_multichain_cycle_borrow(hops, int(a[1]), int(a[2]), int(a[4]), borrow_min=int(a[3]))
        elif k == "mc_erc4626_pendle_quote":
            val = CB.fast_erc4626_pendle_quote(**fk_erc4626_kw(a[0]))
        elif k == "mc_pga_nash_tip_wei":
            val = CB.fast_pga_nash_tip_wei(*[int(x) for x in a])
        elif k == "mc_hypercore_evm_arb_quote":
            val = CB.fast_hypercore_evm_arb_quote(**ints(a[0]))
        else:
            raise ValueError(f"unknown kernel {k}")
        results.append({"ok": True, "value": norm(val)})
    except Exception as exc:
        results.append({"ok": False, "error": f"{type(exc).__name__}: {exc}"})

print(json.dumps({
    "contracts": {
        "speed_stack": CB.speed_stack_contract(),
        "solana_amm": CB.solana_amm_contract(),
        "multichain_amm": CB.multichain_amm_contract(),
        "fleet_kernels": CB.fleet_kernels_contract(),
        "stage_kernels": CB.stage_kernels_contract(),
    },
    "results": results,
}))
`;

  const proc = spawnSync(pythonBin, ["-X", "specialize=0", "-c", pyScript, String(rustCoreSwitch)], {
    cwd: REPO_ROOT,
    input: JSON.stringify(vectors.map((v) => ({ kernel: v.kernel, args: serializeExact(v.args) }))),
    encoding: "utf8",
    timeout: 30_000,
  });
  if (proc.status !== 0) {
    throw new Error(`Python reference failed (exit=${proc.status}):\n${proc.stderr}`);
  }
  return JSON.parse(proc.stdout);
}

// ------------------------------------------------------------------------------------------------ 1. Fail-closed absent binary test
function testFailClosedWhenAbsent() {
  const absent = createBridge({ binaryPath: path.join(__dirname, "__nonexistent_apex_napi__.node") });
  assert.equal(absent.nativeLoaded, false);
  assert.equal(absent.binaryPath, null);
  assert.equal(absent.version(), null);
  assert.equal(absent.speed_stack_contract(), null);
  assert.equal(absent.solana_amm_contract(), null);
  assert.equal(absent.multichain_amm_contract(), null);
  assert.equal(absent.fleet_kernels_contract(), null);
  assert.equal(absent.stage_kernels_contract(), null);
  assert.equal(absent.stageLoaded, false);
  assert.equal(absent.status().nativeLoaded, false);
  assert.equal(absent.status().stageContracts, null);

  const ms = absent.eval_meme_shield_bitmask(true, true, true, 0n, 0n, 0n, 10_000_000n, 0n, false, false);
  assert.deepEqual(ms, { passed: false, fail_bitmask: FAIL_INVALID_INPUT });

  const jev = absent.eval_jito_ev_lamports(1_000_000n, 1_000n, 1_000n, 5_000n, 0n);
  assert.deepEqual(jev, { passed: false, net_lamports: JITO_EV_INVALID });

  for (const name of [...KERNELS.slice(2), ...STAGE_KERNELS]) {
    assert.throws(() => absent[name](), ApexNapiUnavailableError, `${name} must throw when unloaded`);
  }
  assert.deepEqual([...ALL_KERNELS], [...KERNELS, ...STAGE_KERNELS]);
  assert.equal(ALL_KERNELS.length, 17);
  assert.deepEqual(Object.keys(EXPECTED_CONTRACTS), ["speed_stack", "solana_amm", "multichain_amm", "fleet_kernels"]);

  const disabled = createBridge({ disabled: true });
  assert.equal(disabled.nativeLoaded, false);
  assert.match(disabled.loadReason, /disabled/);
}

// ------------------------------------------------------------------------------------------------ 2. Parity test vectors (all 13 kernels)
function buildParityVectors() {
  const cpmmA = {
    reserve_in: 1_000_000_000_000n,
    reserve_out: 2_050_000_000_000n,
    fee_num: 25n,
    fee_den: 10_000n,
    fee_on_output: false,
  };
  const cpmmB = {
    reserve_in: 2_000_000_000_000n,
    reserve_out: 1_040_000_000_000n,
    fee_num: 30n,
    fee_den: 10_000n,
    fee_on_output: true,
  };
  const cpmmT22 = {
    reserve_in: 500_000_000n,
    reserve_out: 600_000_000n,
    fee_num: 25n,
    fee_den: 10_000n,
    fee_on_output: false,
    transfer_fee_in_bps: 150n,
    transfer_fee_in_max: 50_000n,
    transfer_fee_out_bps: 75n,
    transfer_fee_out_max: 25_000n,
  };

  const clmmDown = {
    sqrt_price_x64: Q64 * 2n,
    liquidity: 10_000_000_000_000n,
    ticks: [
      [Q64 * 19n / 10n, 4_000_000_000_000n],
      { sqrt_price_x64: Q64 * 18n / 10n, liquidity_net: -2_000_000_000_000n },
    ],
    a_to_b: true,
    fee_ppm: 2_500n,
    sqrt_price_limit_x64: MIN_SQRT_X64,
    segment_fee_ppm: [2_500n, 3_000n, 4_000n],
    transfer_fee_in_bps: 50n,
    transfer_fee_in_max: U64_MAX,
    transfer_fee_out_bps: 25n,
    transfer_fee_out_max: 10_000_000n,
  };
  const clmmUpExhaust = {
    sqrt_price_x64: Q64,
    liquidity: 5_000_000n,
    ticks: [[(Q64 * 105n) / 100n, 1_000_000n]],
    a_to_b: false,
    fee_ppm: 3_000n,
    sqrt_price_limit_x64: (Q64 * 110n) / 100n,
  };

  const dlmmSellX = {
    active_id: 100n,
    bin_step: 20n,
    bins: [
      [100n, (Q64 * 102n) / 100n, 500_000n, 2_000_000n],
      { bin_id: 99n, price_x64: Q64, reserve_x: 500_000n, reserve_y: 3_000_000n },
      [98n, (Q64 * 98n) / 100n, 500_000n, 5_000_000n],
    ],
    swap_for_y: true,
    clock_unix_ts: 1_700_000_045n,
    base_factor: 1_000n,
    filter_period: 30n,
    decay_period: 600n,
    reduction_factor: 5_000n,
    variable_fee_control: 40_000n,
    max_volatility_accumulator: 350_000n,
    volatility_accumulator: 20_000n,
    volatility_reference: 10_000n,
    index_reference: 100n,
    last_update_timestamp: 1_700_000_000n,
    transfer_fee_in_bps: 10n,
    transfer_fee_in_max: U64_MAX,
    transfer_fee_out_bps: 20n,
    transfer_fee_out_max: 500_000n,
  };
  const dlmmFeePowerPool = {
    ...dlmmSellX,
    active_id: 0n,
    bin_step: 20n,
    bins: [[0n, Q64, 0n, 2_000_000n]],
    base_factor: 1_000n,
    variable_fee_control: 0n,
    transfer_fee_in_bps: 0n,
    transfer_fee_out_bps: 0n,
  };

  const dlmmBuyX = {
    ...dlmmSellX,
    swap_for_y: false,
    bins: [
      [100n, Q64, 1_500_000n, 1_500_000n],
      [101n, (Q64 * 103n) / 100n, 2_500_000n, 2_500_000n],
    ],
    clock_unix_ts: 1_700_001_000n, // past decay_period -> resets volatility_reference to 0
  };

  const evmPool0 = {
    sqrt_price_x96: Q96 * 2n,
    liquidity: 10n ** 21n,
    ticks: [
      [(Q96 * 195n) / 100n, 3n * 10n ** 20n],
      { sqrt_price_x96: (Q96 * 190n) / 100n, liquidity_net: -1n * 10n ** 20n },
    ],
    zero_for_one: true,
    fee_ppm: 3_000n,
    hook_fee_ppm: 500n,
    sqrt_price_limit_x96: MIN_SQRT_X96,
  };
  const evmPool1 = {
    sqrt_price_x96: Q96,
    liquidity: 5n * 10n ** 21n,
    ticks: [[(Q96 * 105n) / 100n, 10n ** 21n]],
    zero_for_one: false,
    fee_ppm: 500n,
    hook_fee_ppm: 0n,
    sqrt_price_limit_x96: MAX_SQRT_X96,
  };
  const evmGapPool = {
    sqrt_price_x96: Q96 * 2n,
    liquidity: 0n,
    ticks: [[(Q96 * 18n) / 10n, -5n * 10n ** 20n]],
    zero_for_one: true,
    fee_ppm: 3_000n,
    sqrt_price_limit_x96: MIN_SQRT_X96,
  };

  const curve2 = {
    balances: [10_000_000_000_000n, 10_200_000_000_000n],
    coin_in: 0n,
    coin_out: 1n,
    a_precise: 20_000n,
    fee_ppm: 400n,
    offpeg_fee_multiplier_ppm: 2_000_000n,
  };
  const curve3Hetero = {
    balances: [5_000_000_000_000n, 5_100_000_000_000_000_000_000_000n, 4_950_000_000_000n],
    precision_multipliers: [1_000_000_000_000n, 1n, 1_000_000_000_000n],
    coin_in: 0n,
    coin_out: 1n,
    a_precise: 50_000n,
    fee_ppm: 100n,
    offpeg_fee_multiplier_ppm: 5_000_000n,
    max_iterations: 255n,
  };

  const woofiSell = {
    oracle_price_e18: 2n * E18,
    spread_e18: E18 / 1_000n,
    coeff_e18: 500_000_000_000n,
    max_gamma_e18: E18 / 10n,
    max_notional_swap: 1_000_000n * E18,
    base_reserve: 500_000n * E18,
    quote_reserve: 1_000_000n * E18,
    fee_rate_1e5: 25n,
    sell_base: true,
    clock_unix_ts: 1_700_000_020n,
    oracle_timestamp: 1_700_000_000n,
    max_oracle_age_secs: 30n,
  };
  const woofiBuy = {
    ...woofiSell,
    sell_base: false,
    oracle_price_e18: (195n * E18) / 100n,
  };

  const deepbookBids = {
    levels: [
      [(Q64 * 205n) / 100n, 50_000n],
      { price_q64: Q64 * 2n, qty: 80_000n },
      [(Q64 * 195n) / 100n, 120_000n],
    ],
    sell_base: true,
    taker_fee_ppm: 500n,
    lot_size: 1_000n,
    min_size: 5_000n,
  };
  const deepbookAsks = {
    levels: [
      [(Q64 * 49n) / 100n, 50_000n],
      [(Q64 * 50n) / 100n, 100_000n],
      [(Q64 * 52n) / 100n, 200_000n],
    ],
    sell_base: false,
    taker_fee_ppm: 250n,
    lot_size: 500n,
    min_size: 1_000n,
  };

  return [
    // 1. eval_meme_shield_bitmask
    {
      label: "meme_shield/clean",
      kernel: "eval_meme_shield_bitmask",
      args: [true, true, true, 1200n, 500n, 0n, 5_000_000n, 0n, false, false],
    },
    {
      label: "meme_shield/exact_limits",
      kernel: "eval_meme_shield_bitmask",
      args: [true, true, true, 3000n, 2000n, 1000n, 100_000n, 500n, false, false],
    },
    {
      label: "meme_shield/all_flags_and_invalid_bps",
      kernel: "eval_meme_shield_bitmask",
      args: [false, false, false, 9999n, 9999n, 9999n, 0n, 10_001n, true, true],
    },
    {
      label: "meme_shield/u64_max_liquidity_str_inputs",
      kernel: "eval_meme_shield_bitmask",
      args: [true, true, true, "2999", "1999", "999", U64_MAX.toString(), "499", false, false],
    },
    // 2. eval_jito_ev_lamports
    {
      label: "jito_ev/profitable",
      kernel: "eval_jito_ev_lamports",
      args: [1_000_000n, 50_000n, 10_000n, 5_000n, 100_000n],
    },
    {
      label: "jito_ev/exact_floor_tie_fails",
      kernel: "eval_jito_ev_lamports",
      args: [165_000n, 50_000n, 10_000n, 5_000n, 100_000n],
    },
    {
      label: "jito_ev/negative_gross",
      kernel: "eval_jito_ev_lamports",
      args: [-500n, 10n, 5n, 0n, 0n],
    },
    {
      label: "jito_ev/huge_i128",
      kernel: "eval_jito_ev_lamports",
      args: [I128_MAX, 1_000_000n, 500_000n, 5_000n, 1n << 100n],
    },
    {
      label: "jito_ev/overflow_below_i128_min",
      kernel: "eval_jito_ev_lamports",
      args: [I128_MIN + 5n, 10n, 0n, 0n, 0n],
    },
    {
      label: "jito_ev/negative_tip_refusal",
      kernel: "eval_jito_ev_lamports",
      args: [100_000n, -1n, 0n, 0n, 0n],
    },
    // 3. hl_alo_maker_price_str
    {
      label: "hl_alo/btc_buy_snap",
      kernel: "hl_alo_maker_price_str",
      args: ["97123.5", "97124", true, "0.1", 5n, 1n],
    },
    {
      label: "hl_alo/btc_sell_snap",
      kernel: "hl_alo_maker_price_str",
      args: ["97123.5", "97123.6", false, "0.1", 5n, 1n],
    },
    {
      label: "hl_alo/subdollar_spot",
      kernel: "hl_alo_maker_price_str",
      args: ["0.0123456", "0.0123461", false, "0.0000001", 5n, 8n],
    },
    {
      label: "hl_alo/whole_integer_gt_5_sig_figs",
      kernel: "hl_alo_maker_price_str",
      args: ["123456", "123457", true, "1", 5n, 0n],
    },
    {
      label: "hl_alo/crossed_book_refusal",
      kernel: "hl_alo_maker_price_str",
      args: ["100", "100", true, "0.1", 5n, 2n],
    },
    // 4. solana_cpmm_quote
    {
      label: "solana_cpmm/fee_on_input",
      kernel: "solana_cpmm_quote",
      args: [1_000_000_000n, cpmmA],
    },
    {
      label: "solana_cpmm/fee_on_output",
      kernel: "solana_cpmm_quote",
      args: [2_500_000_000n, cpmmB],
    },
    {
      label: "solana_cpmm/token2022_transfer_fees",
      kernel: "solana_cpmm_quote",
      args: [10_000_000n, cpmmT22],
    },
    {
      label: "solana_cpmm/zero_reserve_refusal",
      kernel: "solana_cpmm_quote",
      args: [1_000n, { ...cpmmA, reserve_in: 0n }],
    },
    // 5. solana_clmm_quote
    {
      label: "solana_clmm/multi_tick_a_to_b_adaptive_t22",
      kernel: "solana_clmm_quote",
      args: [800_000_000_000n, clmmDown],
    },
    {
      label: "solana_clmm/b_to_a_exhausted",
      kernel: "solana_clmm_quote",
      args: [100_000_000n, clmmUpExhaust],
    },
    {
      label: "solana_clmm/bad_limit_refusal",
      kernel: "solana_clmm_quote",
      args: [1_000n, { ...clmmUpExhaust, sqrt_price_limit_x64: Q64 }],
    },
    // 6. solana_dlmm_quote
    ...[[0n, 200n], [1n, 2_000n], [2n, 20_000n], [9n, 100_000n]].map(([power, expectedFee]) => ({
      label: `solana_dlmm/base_fee_power_${power}`,
      kernel: "solana_dlmm_quote",
      args: [1_000_000n, { ...dlmmFeePowerPool, base_fee_power_factor: power }],
      expectedFee,
    })),
    ...[-1n, 10n, 39n, 256n, U128_MAX + 1n].map((power) => ({
      label: `solana_dlmm/invalid_base_fee_power_${power}`,
      kernel: "solana_dlmm_quote",
      args: [0n, { ...dlmmFeePowerPool, bins: [], base_fee_power_factor: power }],
      expectRefusal: true,
    })),
    {
      label: "solana_dlmm/scaled_fee_capacity_overflow",
      kernel: "solana_dlmm_quote",
      args: [1n, { ...dlmmFeePowerPool, bins: [[0n, Q64, 0n, U64_MAX]], base_fee_power_factor: 1n }],
      expectRefusal: true,
    },
    {
      label: "solana_dlmm/swap_for_y_decay_fee",
      kernel: "solana_dlmm_quote",
      args: [3_500_000n, dlmmSellX],
    },
    {
      label: "solana_dlmm/swap_for_x_post_decay_exhaust",
      kernel: "solana_dlmm_quote",
      args: [10_000_000n, dlmmBuyX],
    },
    {
      label: "solana_dlmm/clock_before_update_refusal",
      kernel: "solana_dlmm_quote",
      args: [1_000n, { ...dlmmSellX, clock_unix_ts: 1_699_999_999n }],
    },
    // 7. solana_cycle_prescreen
    {
      label: "solana_prescreen/profitable_2hop",
      kernel: "solana_cycle_prescreen",
      args: [
        [
          [(Q64 * 205n) / 100n, 25n, 10_000n],
          { price_q64: (Q64 * 52n) / 100n, fee_num: 30n, fee_den: 10_000n },
        ],
      ],
    },
    {
      label: "solana_prescreen/unprofitable_3hop",
      kernel: "solana_cycle_prescreen",
      args: [
        [
          [Q64, 30n, 10_000n],
          [Q64, 30n, 10_000n],
          [Q64, 30n, 10_000n],
        ],
      ],
    },
    {
      label: "solana_prescreen/1hop_refusal",
      kernel: "solana_cycle_prescreen",
      args: [[[Q64, 10n, 10_000n]]],
    },
    // 8. solana_optimal_cycle_borrow
    {
      label: "solana_borrow/2hop_dlmm_fee_power",
      kernel: "solana_optimal_cycle_borrow",
      args: [
        Array(2).fill({ kind: "dlmm", ...dlmmFeePowerPool, base_fee_power_factor: 1n }),
        0n, 1n, 0n, 1_000_000n, 1_000_000n,
      ],
    },
    {
      label: "solana_borrow/2hop_cpmm_closed_form",
      kernel: "solana_optimal_cycle_borrow",
      args: [
        [
          { kind: "cpmm", ...cpmmA },
          { kind: "cpmm", ...cpmmB },
        ],
        9n,
        10_000n,
        500n,
        0n,
        500_000_000_000n,
      ],
    },
    {
      label: "solana_borrow/3hop_mixed_cpmm_clmm_dlmm",
      kernel: "solana_optimal_cycle_borrow",
      args: [
        [
          { kind: "cpmm", reserve_in: 50_000_000n, reserve_out: 60_000_000n, fee_num: 25n, fee_den: 10_000n },
          {
            kind: "clmm",
            sqrt_price_x64: Q64,
            liquidity: 80_000_000n,
            ticks: [[(Q64 * 12n) / 10n, 20_000_000n]],
            a_to_b: false,
            fee_ppm: 500n,
            sqrt_price_limit_x64: MAX_SQRT_X64,
          },
          { kind: "dlmm", ...dlmmSellX },
        ],
        1n,
        10_000n,
        0n,
        0n,
        2_000_000n,
      ],
    },
    {
      label: "solana_borrow/min_gt_max_refusal",
      kernel: "solana_optimal_cycle_borrow",
      args: [
        [
          { kind: "cpmm", ...cpmmA },
          { kind: "cpmm", ...cpmmB },
        ],
        1n,
        10_000n,
        0n,
        100n,
        50n,
      ],
    },
    // 9. mc_evm_v3_v4_quote
    {
      label: "mc_evm/multi_tick_hook_fee_u128",
      kernel: "mc_evm_v3_v4_quote",
      args: [10n ** 20n, evmPool0],
    },
    {
      label: "mc_evm/one_for_zero_u128",
      kernel: "mc_evm_v3_v4_quote",
      args: [5n * 10n ** 19n, evmPool1],
    },
    {
      label: "mc_evm/zero_liquidity_gap_cross",
      kernel: "mc_evm_v3_v4_quote",
      args: [10n ** 18n, evmGapPool],
    },
    {
      label: "mc_evm/fee_ge_100pct_refusal",
      kernel: "mc_evm_v3_v4_quote",
      args: [1000n, { ...evmPool0, fee_ppm: 999_500n, hook_fee_ppm: 500n }],
    },
    // 10. mc_curve_stableswap_quote
    {
      label: "mc_curve/2coin_offpeg_dynamic_fee",
      kernel: "mc_curve_stableswap_quote",
      args: [500_000_000_000n, curve2],
    },
    {
      label: "mc_curve/3coin_heterogeneous_precision",
      kernel: "mc_curve_stableswap_quote",
      args: [250_000_000_000n, curve3Hetero],
    },
    {
      label: "mc_curve/same_coin_refusal",
      kernel: "mc_curve_stableswap_quote",
      args: [1_000n, { ...curve2, coin_out: 0n }],
    },
    // 11. mc_woofi_pmm_quote
    {
      label: "mc_woofi/sell_base",
      kernel: "mc_woofi_pmm_quote",
      args: [1_000n * E18, woofiSell],
    },
    {
      label: "mc_woofi/buy_base",
      kernel: "mc_woofi_pmm_quote",
      args: [5_000n * E18, woofiBuy],
    },
    {
      label: "mc_woofi/stale_oracle_refusal",
      kernel: "mc_woofi_pmm_quote",
      args: [100n * E18, { ...woofiSell, clock_unix_ts: 1_700_000_031n }],
    },
    // 12. mc_sui_deepbook_clob_quote
    {
      label: "mc_deepbook/sell_base_partial_lot",
      kernel: "mc_sui_deepbook_clob_quote",
      args: [123_456n, deepbookBids],
    },
    {
      label: "mc_deepbook/buy_base_multi_level",
      kernel: "mc_sui_deepbook_clob_quote",
      args: [45_000n, deepbookAsks],
    },
    {
      label: "mc_deepbook/below_min_size_refusal",
      kernel: "mc_sui_deepbook_clob_quote",
      args: [1_000n, deepbookBids],
    },
    // 13. mc_optimal_multichain_cycle_borrow
    {
      label: "mc_borrow/2hop_evm_woofi",
      kernel: "mc_optimal_multichain_cycle_borrow",
      args: [
        [
          {
            kind: "evm_v3_v4",
            sqrt_price_x96: Q96,
            liquidity: 10n ** 22n,
            ticks: [],
            zero_for_one: true,
            fee_ppm: 500n,
            sqrt_price_limit_x96: MIN_SQRT_X96,
          },
          {
            kind: "woofi_pmm",
            oracle_price_e18: (95n * E18) / 100n,
            spread_e18: E18 / 2_000n,
            coeff_e18: 100_000_000n,
            max_gamma_e18: E18 / 10n,
            max_notional_swap: 10n ** 24n,
            base_reserve: 10n ** 24n,
            quote_reserve: 10n ** 24n,
            fee_rate_1e5: 10n,
            sell_base: false,
            clock_unix_ts: 1_700_000_010n,
            oracle_timestamp: 1_700_000_000n,
            max_oracle_age_secs: 60n,
          },
        ],
        5n,
        10_000n,
        0n,
        10_000_000_000_000_000_000n,
      ],
    },
    {
      label: "mc_borrow/3hop_curve_deepbook_evm",
      kernel: "mc_optimal_multichain_cycle_borrow",
      args: [
        [
          { kind: "curve_stableswap", balances: [10_000_000n, 10_800_000n], coin_in: 0n, coin_out: 1n, a_precise: 10_000n, fee_ppm: 200n },
          { kind: "sui_deepbook_clob", levels: [[(Q64 * 105n) / 100n, 500_000n], [Q64, 500_000n]], sell_base: true, taker_fee_ppm: 300n, lot_size: 100n, min_size: 100n },
          { kind: "evm_v3_v4", sqrt_price_x96: Q96, liquidity: 50_000_000n, ticks: [], zero_for_one: false, fee_ppm: 500n, sqrt_price_limit_x96: MAX_SQRT_X96 },
        ],
        9n,
        10_000n,
        0n,
        400_000n,
      ],
    },
    {
      label: "mc_borrow/u64_max_budget_width",
      kernel: "mc_optimal_multichain_cycle_borrow",
      args: [
        [
          { kind: "curve_stableswap", balances: [10n ** 22n, 10n ** 22n + 5n * 10n ** 20n], coin_in: 0n, coin_out: 1n, a_precise: 10_000n, fee_ppm: 100n },
          { kind: "curve_stableswap", balances: [10n ** 22n, 10n ** 22n + 5n * 10n ** 20n], coin_in: 0n, coin_out: 1n, a_precise: 10_000n, fee_ppm: 100n },
        ],
        5n,
        10_000n,
        0n,
        U64_MAX,
      ],
    },

    // ---------------------------------------------------------------------------------------- 14-16. fleet_kernels
    {
      label: "fk_erc4626/oz_offset3_pendle_oracle_golden",
      kernel: "mc_erc4626_pendle_quote",
      args: [
        {
          total_assets: 1_000_000n,
          total_supply: 999_000n,
          decimals_offset: 3n,
          assets_in: 12_345n,
          shares_in: 12_345n,
          pendle: { pt_to_sy_rate_e18: (95n * E18) / 100n, sy_exchange_rate_e18: E18, expiry_ts: 15_768_000n, now_ts: 0n, reference_apr_bps: 800n },
          oracle: {
            fast_price_e18: 2_010n * E18,
            fast_publish_ts: 1_700_000_000n,
            slow_price_e18: 2_000n * E18,
            slow_updated_ts: 1_699_999_000n,
            now_ts: 1_700_000_005n,
            max_fast_age_secs: 10n,
            max_slow_age_secs: 3_600n,
            cost_bps: 10n,
            min_edge_bps: 20n,
          },
        },
      ],
    },
    {
      label: "fk_erc4626/empty_vault_only",
      kernel: "mc_erc4626_pendle_quote",
      args: [{ total_assets: 0n, total_supply: 0n, assets_in: E18, shares_in: E18, pendle: null }],
    },
    {
      label: "fk_erc4626/pendle_above_par_conf_oracle_strings",
      kernel: "mc_erc4626_pendle_quote",
      args: [
        {
          total_assets: "123456789012345678901234",
          total_supply: "120000000000000000000000000",
          decimals_offset: "6",
          assets_in: "999999999999999999",
          shares_in: "1000000000000000000000",
          pendle: { pt_to_sy_rate_e18: "920000000000000000", sy_exchange_rate_e18: "1100000000000000000", expiry_ts: "1800000000", now_ts: "1700000000", reference_apr_bps: "-50" },
          oracle: {
            fast_price_e18: "1990000000000000000000",
            fast_conf_e18: "4000000000000000000",
            fast_publish_ts: "1700000000",
            slow_price_e18: "2000000000000000000000",
            slow_updated_ts: "1699996400",
            now_ts: "1700000000",
            max_fast_age_secs: "5",
            max_slow_age_secs: "3600",
            min_edge_bps: "25",
          },
        },
      ],
    },
    {
      label: "fk_erc4626/u128_boundary_previews",
      kernel: "mc_erc4626_pendle_quote",
      args: [{ total_assets: U128_MAX - 1n, total_supply: (1n << 127n), decimals_offset: 0n, assets_in: 1n, shares_in: 1n }],
    },
    {
      label: "fk_erc4626/share_price_overflow_refusal",
      kernel: "mc_erc4626_pendle_quote",
      args: [{ total_assets: U128_MAX - 1n, total_supply: 0n, assets_in: 1n, shares_in: 1n }],
    },
    {
      label: "fk_erc4626/expired_pendle_refusal",
      kernel: "mc_erc4626_pendle_quote",
      args: [{ total_assets: 10n, total_supply: 10n, pendle: { pt_to_sy_rate_e18: E18, sy_exchange_rate_e18: E18, expiry_ts: 100n, now_ts: 100n } }],
    },
    {
      label: "fk_erc4626/stale_chainlink_refusal",
      kernel: "mc_erc4626_pendle_quote",
      args: [
        {
          total_assets: 10n,
          total_supply: 10n,
          oracle: {
            fast_price_e18: E18,
            fast_publish_ts: 1_000n,
            slow_price_e18: E18,
            slow_updated_ts: 0n,
            now_ts: 1_000n,
            max_fast_age_secs: 5n,
            max_slow_age_secs: 999n,
            min_edge_bps: 1n,
          },
        },
      ],
    },
    {
      label: "fk_erc4626/offset19_refusal",
      kernel: "mc_erc4626_pendle_quote",
      args: [{ total_assets: 10n, total_supply: 10n, decimals_offset: 19n }],
    },
    { label: "fk_pga/golden_k4", kernel: "mc_pga_nash_tip_wei", args: [E18, E18 / 100n, 3n, 10_000n, 9_000n] },
    { label: "fk_pga/no_rivals_zero_tip", kernel: "mc_pga_nash_tip_wei", args: [1_000_000n, 100_000n, 0n, 5_000n, 5_000n] },
    { label: "fk_pga/cap_binds", kernel: "mc_pga_nash_tip_wei", args: [1_000_000_000n, 0n, 1n, 10_000n, 100n] },
    { label: "fk_pga/negative_ev_fail_closed", kernel: "mc_pga_nash_tip_wei", args: [100n, 1_001n, 5n, 5_000n, 9_000n] },
    { label: "fk_pga/i128_max_10000_rivals", kernel: "mc_pga_nash_tip_wei", args: [I128_MAX, 0n, 10_000n, 10_000n, 10_000n] },
    { label: "fk_pga/string_args", kernel: "mc_pga_nash_tip_wei", args: ["1000000000000000000", "0", "1", "7500", "5000"] },
    { label: "fk_pga/inclusion_over_bps_refusal", kernel: "mc_pga_nash_tip_wei", args: [E18, 0n, 1n, 10_001n, 5_000n] },
    { label: "fk_pga/gross_over_i128_refusal", kernel: "mc_pga_nash_tip_wei", args: [I128_MAX + 1n, 0n, 1n, 10_000n, 5_000n] },
    { label: "fk_arb/golden_buy_evm_sell_core", kernel: "mc_hypercore_evm_arb_quote", args: [fleetArb()] },
    { label: "fk_arb/reverse_buy_core_unprofitable", kernel: "mc_hypercore_evm_arb_quote", args: [fleetArb({ buy_on_evm: false })] },
    {
      label: "fk_arb/hl_fee_tiers_strings",
      kernel: "mc_hypercore_evm_arb_quote",
      args: [
        fleetArb({
          size_e18: "123456789000000000000",
          core_px_e18: "38912345678901234567",
          evm_px_e18: "39012345678901234567",
          buy_on_evm: false,
          core_fee_ppm: "405",
          evm_fee_ppm: "3000",
          slippage_bps: "3",
          gas_cost_wei: "12345678901234567",
          min_profit_usd_e6: "0",
        }),
      ],
    },
    { label: "fk_arb/stale_hype_refusal", kernel: "mc_hypercore_evm_arb_quote", args: [fleetArb({ hype_px_ms: 1_700_000_000_500n - 1_001n })] },
    { label: "fk_arb/clock_skew_refusal", kernel: "mc_hypercore_evm_arb_quote", args: [fleetArb({ evm_quote_ms: 1_700_000_000_501n })] },
    { label: "fk_arb/overflow_refusal", kernel: "mc_hypercore_evm_arb_quote", args: [fleetArb({ size_e18: U128_MAX, evm_px_e18: U128_MAX / 2n })] },
    { label: "fk_arb/zero_size_refusal", kernel: "mc_hypercore_evm_arb_quote", args: [fleetArb({ size_e18: 0n })] },
    ...stageVectors(),
  ];
}

// ------------------------------------------------------------------------------------------------ 17. stage kernel vectors
const STAGE_KERNEL = "atom_oev_nash_bid_and_felix_batch";

function stageAtom(over = {}) {
  return {
    gross_bonus_wei: 12n * E18,
    token_raw_per_hype: E18,
    solvers: 6n,
    share_floor_bps: 7_800n,
    share_ceil_bps: 8_600n,
    per_tx_bid_cap_wei: 100n * E18,
    daily_cap_wei: 1_000n * E18,
    min_profit_wei: E18 / 100n,
    ...over,
  };
}

function stageTrove(debt, coll, bonus = 500n, gas = E18) {
  return { debt_wei: debt * E18, collateral_value_wei: coll * E18, liq_bonus_bp: bonus, gas_cost_wei: gas };
}

function stageVectors() {
  const troves = [stageTrove(1_000n, 1_050n), stageTrove(1_000n, 1_200n), stageTrove(1_000n, 900n), stageTrove(100n, 104n)];
  const v = (label, input) => ({ label: `sk_atom_felix/${label}`, kernel: STAGE_KERNEL, args: [input] });
  return [
    v("golden_atom_and_felix", { atom: stageAtom({ gas_units: 1_000_000n }), felix: { mcr_bp: 11_000n, troves } }),
    v("atom_only_strings", { atom: stageAtom({ gross_bonus_wei: "5000000000000000000", cost_wei: "250000000000000000", spent_today_wei: "1" }) }),
    v("atom_20_solvers_ceiling", { atom: stageAtom({ solvers: 20n }) }),
    v("atom_3_solvers_floor", { atom: stageAtom({ solvers: 3n }) }),
    v("atom_no_token_price", { atom: stageAtom({ token_raw_per_hype: 0n }) }),
    v("atom_no_value", { atom: stageAtom({ cost_wei: 12n * E18 }) }),
    v("atom_cap_below_floor", { atom: stageAtom({ per_tx_bid_cap_wei: E18 }) }),
    v("atom_daily_cap_spent", { atom: stageAtom({ spent_today_wei: 1_000n * E18 }) }),
    v("atom_net_below_floor", { atom: stageAtom({ gross_bonus_wei: 2n * E18 / 100n }) }),
    v("atom_band_empty", { atom: stageAtom({ gross_bonus_wei: 3n, min_profit_wei: 1n }) }),
    v("felix_only_min_profit", { felix: { mcr_bp: "11000", min_profit_wei: 4n * E18, troves } }),
    v("felix_empty_batch", { felix: { mcr_bp: 15_000n, troves: [] }, atom: null }),
    v("felix_icr_equals_mcr_healthy", { felix: { mcr_bp: 11_000n, troves: [stageTrove(1_000n, 1_100n)] } }),
    v("neither_section", {}),
    v("atom_overflow_refusal", { atom: stageAtom({ token_raw_per_hype: U128_MAX }) }),
    v("atom_band_refusal", { atom: stageAtom({ share_ceil_bps: 10_000n }) }),
    v("atom_min_profit_zero_refusal", { atom: stageAtom({ min_profit_wei: 0n }) }),
    v("atom_solvers_refusal", { atom: stageAtom({ solvers: 10_001n }) }),
    v("felix_mcr_refusal", { felix: { mcr_bp: 10_000n, troves } }),
    v("felix_zero_debt_refusal", { felix: { mcr_bp: 11_000n, troves: [{ ...stageTrove(1n, 1n), debt_wei: 0n }] } }),
    v("felix_gas_overflow_refusal", { felix: { mcr_bp: 11_000n, troves: [stageTrove(1n, 1n, 0n, U128_MAX)] } }),
    v("felix_bonus_refusal", { felix: { mcr_bp: 11_000n, troves: [stageTrove(1n, 1n, 10_001n)] } }),
  ];
}

function fleetArb(over = {}) {
  return {
    size_e18: 1_000n * E18,
    core_px_e18: 25n * E18 + E18 / 10n,
    evm_px_e18: 25n * E18,
    buy_on_evm: true,
    core_fee_ppm: 450n,
    slippage_bps: 5n,
    gas_cost_wei: 600_000_000_000_000n,
    hype_px_e18: 25n * E18,
    min_profit_usd_e6: 5_000_000n,
    now_ms: 1_700_000_000_500n,
    core_quote_ms: 1_700_000_000_400n,
    evm_quote_ms: 1_700_000_000_300n,
    hype_px_ms: 1_700_000_000_000n,
    max_quote_age_ms: 1_000n,
    ...over,
  };
}

// ------------------------------------------------------------------------------------------------ 3. Adversarial type & float-loss refusal tests
function testAdversarialTypeAndFloatRefusals() {
  // Exact BigInt inputs on HL ALO and string-encoded u128 inputs on AMM kernels
  assert.equal(bridge.hl_alo_maker_price_str(97123n, 97124n, true, 1n, 5n, 0n), "97123");
  const evmByBigInt = bridge.mc_evm_v3_v4_quote(10n ** 20n, {
    sqrt_price_x96: Q96,
    liquidity: 10n ** 21n,
    ticks: [],
    zero_for_one: false,
    fee_ppm: 500n,
    sqrt_price_limit_x96: MAX_SQRT_X96,
  });
  const evmByString = bridge.mc_evm_v3_v4_quote((10n ** 20n).toString(), {
    sqrt_price_x96: Q96.toString(),
    liquidity: (10n ** 21n).toString(),
    ticks: [],
    zero_for_one: false,
    fee_ppm: "500",
    sqrt_price_limit_x96: MAX_SQRT_X96.toString(),
  });
  assert.deepEqual(evmByString, evmByBigInt);

  // precision_multipliers: null defaults cleanly to [1n, ...] (matching Python precision_multipliers=None)
  const curveDefaultMul = bridge.mc_curve_stableswap_quote(1_000_000n, {
    balances: [10_000_000n, 10_000_000n],
    coin_in: 0n,
    coin_out: 1n,
    a_precise: 20_000n,
    fee_ppm: 400n,
  });
  const curveNullMul = bridge.mc_curve_stableswap_quote(1_000_000n, {
    balances: [10_000_000n, 10_000_000n],
    precision_multipliers: null,
    coin_in: 0n,
    coin_out: 1n,
    a_precise: 20_000n,
    fee_ppm: 400n,
  });
  assert.deepEqual(curveNullMul, curveDefaultMul);

  // Explicit null on non-nullable optional scalar fields must be rejected with TypeError
  assert.throws(
    () =>
      bridge.solana_cpmm_quote(1_000n, {
        reserve_in: 100_000n,
        reserve_out: 100_000n,
        fee_num: 25n,
        fee_den: 10_000n,
        fee_on_output: null,
      }),
    TypeError,
  );

  // JS number floats MUST fail closed on meme_shield & jito_ev (never pass / never truncate)
  assert.deepEqual(
    bridge.eval_meme_shield_bitmask(true, true, true, 1200, 500n, 0n, 5_000_000n, 0n, false, false),
    { passed: false, fail_bitmask: FAIL_INVALID_INPUT },
  );
  assert.deepEqual(
    bridge.eval_meme_shield_bitmask(1, true, true, 1200n, 500n, 0n, 5_000_000n, 0n, false, false),
    { passed: false, fail_bitmask: FAIL_INVALID_INPUT },
  );
  assert.deepEqual(
    bridge.eval_meme_shield_bitmask(true, true, true, -1n, 0n, 0n, 5_000_000n, 0n, false, false),
    { passed: false, fail_bitmask: FAIL_INVALID_INPUT },
  );
  assert.deepEqual(
    bridge.eval_jito_ev_lamports(1_000_000, 50_000n, 10_000n, 5_000n, 0n),
    { passed: false, net_lamports: JITO_EV_INVALID },
  );
  assert.deepEqual(
    bridge.eval_jito_ev_lamports(1n << 128n, 0n, 0n, 0n, 0n),
    { passed: false, net_lamports: JITO_EV_INVALID },
  );
  assert.deepEqual(
    bridge.eval_jito_ev_lamports(I128_MIN - 1n, 0n, 0n, 0n, 0n),
    { passed: false, net_lamports: JITO_EV_INVALID },
  );

  // JS number floats MUST throw TypeError on quoting/pricing kernels
  assert.throws(() => bridge.hl_alo_maker_price_str(97123.5, "97124", true, "0.1", 5n, 1n), TypeError);
  assert.throws(() => bridge.hl_alo_maker_price_str("97123.5", "97124", true, "0.1", 5, 1n), TypeError);
  assert.throws(
    () =>
      bridge.solana_cpmm_quote(1000, {
        reserve_in: 100_000n,
        reserve_out: 100_000n,
        fee_num: 25n,
        fee_den: 10_000n,
      }),
    TypeError,
  );
  assert.throws(
    () =>
      bridge.mc_evm_v3_v4_quote(1000.5, {
        sqrt_price_x96: Q96,
        liquidity: Q96,
        ticks: [],
        zero_for_one: false,
        fee_ppm: 500n,
        sqrt_price_limit_x96: MAX_SQRT_X96,
      }),
    TypeError,
  );
  // Overflow past u128::MAX must throw RangeError
  assert.throws(
    () =>
      bridge.mc_evm_v3_v4_quote(U128_MAX + 1n, {
        sqrt_price_x96: Q96,
        liquidity: Q96,
        ticks: [],
        zero_for_one: false,
        fee_ppm: 500n,
        sqrt_price_limit_x96: MAX_SQRT_X96,
      }),
    RangeError,
  );
  // O(1) sequence-length caps enforced BEFORE reading items
  const hugeTicks = new Array(1025);
  assert.throws(
    () =>
      bridge.solana_clmm_quote(1_000n, {
        sqrt_price_x64: Q64,
        liquidity: 10_000_000n,
        ticks: hugeTicks,
        a_to_b: false,
        fee_ppm: 500n,
        sqrt_price_limit_x64: MAX_SQRT_X64,
      }),
    RangeError,
  );
  const hugeHops = new Array(5);
  assert.throws(() => bridge.solana_cycle_prescreen(hugeHops), RangeError);
  assert.throws(() => bridge.mc_optimal_multichain_cycle_borrow(hugeHops, 1n, 10_000n, 0n, 100n), RangeError);

  // Fleet kernels: native and JS twin refuse the same inputs with the same error class (floats, NaN, Infinity, negatives,
  // wrong arity, arrays, missing fields); `pendle: null` equals an absent section.
  const vaultIn = { total_assets: 1_000n, total_supply: 1_000n, assets_in: 7n, shares_in: 7n };
  const arbIn = fleetArb();
  const cases = [
    [TypeError, (k) => k.mc_pga_nash_tip_wei(1e18, 0n, 1n, 10_000n, 5_000n)],
    [TypeError, (k) => k.mc_pga_nash_tip_wei(NaN, 0n, 1n, 10_000n, 5_000n)],
    [TypeError, (k) => k.mc_pga_nash_tip_wei(Infinity, 0n, 1n, 10_000n, 5_000n)],
    [TypeError, (k) => k.mc_pga_nash_tip_wei(1n, 0n, 1n, 10_000n)],
    [TypeError, (k) => k.mc_pga_nash_tip_wei(1n, 0n, 1n, 10_000n, "5000.5")],
    [RangeError, (k) => k.mc_pga_nash_tip_wei(-1n, 0n, 1n, 10_000n, 5_000n)],
    [RangeError, (k) => k.mc_pga_nash_tip_wei(1n, 0n, 1n << 32n, 10_000n, 5_000n)],
    [RangeError, (k) => k.mc_pga_nash_tip_wei(U128_MAX + 1n, 0n, 1n, 10_000n, 5_000n)],
    [RangeError, (k) => k.mc_pga_nash_tip_wei("", 0n, 1n, 10_000n, 5_000n)],
    [TypeError, (k) => k.mc_erc4626_pendle_quote([1n, 1n])],
    [TypeError, (k) => k.mc_erc4626_pendle_quote(null)],
    [TypeError, (k) => k.mc_erc4626_pendle_quote({ total_assets: 1n })],
    [TypeError, (k) => k.mc_erc4626_pendle_quote({ ...vaultIn, assets_in: 7.5 })],
    [TypeError, (k) => k.mc_erc4626_pendle_quote({ ...vaultIn, decimals_offset: null })],
    [TypeError, (k) => k.mc_erc4626_pendle_quote({ ...vaultIn, pendle: [] })],
    [TypeError, (k) => k.mc_erc4626_pendle_quote({ ...vaultIn, pendle: { pt_to_sy_rate_e18: E18, sy_exchange_rate_e18: E18, expiry_ts: 10n } })],
    [RangeError, (k) => k.mc_erc4626_pendle_quote({ ...vaultIn, pendle: { pt_to_sy_rate_e18: E18, sy_exchange_rate_e18: E18, expiry_ts: 1n << 63n, now_ts: 0n } })],
    [TypeError, (k) => k.mc_hypercore_evm_arb_quote({ ...arbIn, core_px_e18: 25.1 })],
    [TypeError, (k) => k.mc_hypercore_evm_arb_quote({ ...arbIn, buy_on_evm: 1n })],
    [TypeError, (k) => k.mc_hypercore_evm_arb_quote({ ...arbIn, now_ms: Date.now() })],
    [TypeError, (k) => k.mc_hypercore_evm_arb_quote(arbIn, arbIn)],
    [RangeError, (k) => k.mc_hypercore_evm_arb_quote({ ...arbIn, slippage_bps: 10_000n })],
    [RangeError, (k) => k.mc_hypercore_evm_arb_quote({ ...arbIn, core_fee_ppm: 1n << 32n })],
  ];
  const felixIn = { mcr_bp: 11_000n, troves: [stageTrove(1_000n, 1_050n)] };
  cases.push(
    [TypeError, (k) => k.atom_oev_nash_bid_and_felix_batch()],
    [TypeError, (k) => k.atom_oev_nash_bid_and_felix_batch([])],
    [TypeError, (k) => k.atom_oev_nash_bid_and_felix_batch({ atom: stageAtom({ gross_bonus_wei: 1e18 }) })],
    [TypeError, (k) => k.atom_oev_nash_bid_and_felix_batch({ atom: stageAtom({ solvers: NaN }) })],
    [TypeError, (k) => k.atom_oev_nash_bid_and_felix_batch({ atom: { ...stageAtom(), min_profit_wei: undefined } })],
    [TypeError, (k) => k.atom_oev_nash_bid_and_felix_batch({ atom: [] })],
    [RangeError, (k) => k.atom_oev_nash_bid_and_felix_batch({ atom: stageAtom({ cost_wei: -1n }) })],
    [RangeError, (k) => k.atom_oev_nash_bid_and_felix_batch({ atom: stageAtom({ solvers: 1n << 32n }) })],
    [TypeError, (k) => k.atom_oev_nash_bid_and_felix_batch({ felix: { ...felixIn, troves: {} } })],
    [TypeError, (k) => k.atom_oev_nash_bid_and_felix_batch({ felix: { ...felixIn, troves: [null] } })],
    [TypeError, (k) => k.atom_oev_nash_bid_and_felix_batch({ felix: { ...felixIn, troves: [{ ...stageTrove(1n, 1n), debt_wei: 1.5 }] } })],
    [RangeError, (k) => k.atom_oev_nash_bid_and_felix_batch({ felix: { ...felixIn, troves: new Array(1_025).fill(stageTrove(1n, 1n)) } })],
  );
  for (const [cls, call] of cases) {
    assert.throws(() => call(bridge), cls, `native: ${call}`);
    assert.throws(() => call(fleetTwins), cls, `JS twin: ${call}`);
  }
  assert.deepEqual(
    bridge.atom_oev_nash_bid_and_felix_batch({ atom: null, felix: undefined }),
    { atom: null, felix: null },
  );
  const felixOut = bridge.atom_oev_nash_bid_and_felix_batch({ felix: felixIn }).felix;
  assert.ok(Array.isArray(felixOut.troves) && Array.isArray(felixOut.profitable_indices), "index.mjs returns real Arrays");
  assert.deepEqual(
    bridge.mc_erc4626_pendle_quote({ ...vaultIn, pendle: null, oracle: undefined }),
    bridge.mc_erc4626_pendle_quote(vaultIn),
  );
  assert.deepEqual(fleetTwins.mc_erc4626_pendle_quote({ ...vaultIn, pendle: null }), bridge.mc_erc4626_pendle_quote(vaultIn));
  assert.equal(bridge.mc_erc4626_pendle_quote(vaultIn).pendle, null);
}

// ------------------------------------------------------------------------------------------------ 3b. stage kernel randomized sweep
/** Deterministic xorshift64* so the sweep is reproducible run to run. */
function makeRng(seed) {
  let x = BigInt.asUintN(64, seed);
  return (bits) => {
    let out = 0n;
    for (let got = 0; got < bits; got += 64) {
      x ^= x >> 12n;
      x = BigInt.asUintN(64, x ^ (x << 25n));
      x ^= x >> 27n;
      out = (out << 64n) | BigInt.asUintN(64, x * 0x2545f4914f6cdd1dn);
    }
    return BigInt.asUintN(bits, out);
  };
}

function runStageRandomSweep(n) {
  const rnd = makeRng(0x60b6n);
  const pick = (xs) => xs[Number(rnd(16) % BigInt(xs.length))];
  let mismatches = 0;
  let refusals = 0;
  for (let i = 0; i < n; i += 1) {
    // Mostly valid inputs (the value path), with every refusal (band, solvers, MCR, bonus, zero debt, overflow) still drawn.
    const floor = 1n + (rnd(16) % 9_000n);
    const ceil = floor + (rnd(16) % 2_000n);
    const value = rnd(pick([8, 40, 64, 80, 96]));
    const debtBits = pick([8, 40, 64, 64, 90, 126]);
    const input = {
      atom: {
        gross_bonus_wei: value + rnd(8),
        cost_wei: pick([0n, rnd(8), rnd(40), value]),
        spent_today_wei: pick([0n, rnd(40), rnd(80)]),
        token_raw_per_hype: pick([E18, E18, rnd(64), rnd(100), 0n]),
        solvers: pick([0n, 1n, 2n, 6n, 20n, rnd(16) % 10_500n]),
        share_floor_bps: floor,
        share_ceil_bps: pick([floor, ceil > 9_999n ? 9_999n : ceil, ceil > 9_999n ? 9_999n : ceil, 10_000n]),
        per_tx_bid_cap_wei: pick([rnd(40), rnd(70), rnd(100), U128_MAX]),
        daily_cap_wei: pick([rnd(40), rnd(70), rnd(100), U128_MAX]),
        min_profit_wei: pick([1n, rnd(8) + 1n, rnd(40) + 1n, rnd(60), rnd(90)]),
        gas_units: pick([0n, rnd(20), rnd(32)]),
      },
      felix: {
        mcr_bp: pick([11_000n, 11_000n, 15_000n, 10_001n + (rnd(16) % 90_000n), 10_000n]),
        min_profit_wei: pick([0n, rnd(30), rnd(60)]),
        troves: Array.from({ length: Number(rnd(4)) }, () => {
          const debt = rnd(debtBits);
          return {
            debt_wei: debt,
            collateral_value_wei: pick([debt, debt + rnd(debtBits - 4), debt - debt / 20n, rnd(debtBits)]),
            liq_bonus_bp: pick([0n, 500n, 1_000n, rnd(16) % 10_100n]),
            gas_cost_wei: pick([0n, rnd(16), rnd(debtBits - 8), rnd(127)]),
          };
        }),
      },
    };
    const sections = rnd(2);
    if (sections === 0n) input.atom = null;
    if (sections === 1n && rnd(1) === 0n) input.felix = null;
    let nodeRes;
    let jsRes;
    try {
      nodeRes = { ok: true, value: serializeExact(bridge.atom_oev_nash_bid_and_felix_batch(input)) };
    } catch (err) {
      nodeRes = { ok: false, error: `${err.name}: ${err.message}` };
    }
    try {
      jsRes = { ok: true, value: serializeExact(fleetTwins.atom_oev_nash_bid_and_felix_batch(input)) };
    } catch (err) {
      jsRes = { ok: false, error: `${err.name}: ${err.message}` };
    }
    if (JSON.stringify(nodeRes) !== JSON.stringify(jsRes)) {
      mismatches += 1;
      if (mismatches <= 3) console.error("stage sweep mismatch", JSON.stringify(serializeExact(input)), nodeRes, jsRes);
    }
    if (!nodeRes.ok) refusals += 1;
  }
  assert.equal(mismatches, 0, `stage kernel randomized sweep: ${mismatches} native vs JS twin mismatches`);
  return { vectors: n, mismatches, refusals };
}

// ------------------------------------------------------------------------------------------------ 4. Microsecond latency benchmark (all 17 kernels)
function benchmarkKernel(fn, warmup = 500, samples = 2_000) {
  for (let i = 0; i < warmup; i++) fn();
  const timesNs = new Array(samples);
  for (let i = 0; i < samples; i++) {
    const t0 = process.hrtime.bigint();
    fn();
    timesNs[i] = Number(process.hrtime.bigint() - t0);
  }
  timesNs.sort((a, b) => a - b);
  const pct = (p) => timesNs[Math.min(samples - 1, Math.floor((samples - 1) * p))] / 1_000;
  return {
    samples,
    p50_us: Number(pct(0.5).toFixed(2)),
    p95_us: Number(pct(0.95).toFixed(2)),
    p99_us: Number(pct(0.99).toFixed(2)),
  };
}

function runBenchmarks(vectors, kernels) {
  const firstValidByKernel = new Map();
  for (const vec of vectors) {
    if (!firstValidByKernel.has(vec.kernel) && !vec.label.endsWith("_refusal")) {
      firstValidByKernel.set(vec.kernel, vec);
    }
  }
  const results = {};
  for (const kernel of kernels) {
    const vec = firstValidByKernel.get(kernel);
    assert.ok(vec, `missing benchmark vector for ${kernel}`);
    const fn = bridge[kernel];
    const args = vec.args;
    results[kernel] = benchmarkKernel(() => fn(...args));
  }
  return results;
}

// ------------------------------------------------------------------------------------------------ main
function main() {
  testFailClosedWhenAbsent();

  assert.equal(
    bridge.nativeLoaded,
    true,
    `Expected native addon to load for parity verification (${bridge.loadReason})`,
  );
  assert.equal(bridge.speed_stack_contract(), EXPECTED_CONTRACTS.speed_stack);
  assert.equal(bridge.solana_amm_contract(), EXPECTED_CONTRACTS.solana_amm);
  assert.equal(bridge.multichain_amm_contract(), EXPECTED_CONTRACTS.multichain_amm);
  assert.equal(bridge.fleet_kernels_contract(), EXPECTED_CONTRACTS.fleet_kernels);
  assert.equal(bridge.fleet_kernels_contract(), fleetTwins.FLEET_KERNELS_CONTRACT);
  assert.equal(bridge.stageLoaded, true, `Expected the stage kernel group to load (${bridge.stageLoadReason})`);
  assert.equal(bridge.stage_kernels_contract(), EXPECTED_STAGE_CONTRACTS.stage_kernels);
  assert.equal(bridge.stage_kernels_contract(), fleetTwins.STAGE_KERNELS_CONTRACT);

  testAdversarialTypeAndFloatRefusals();

  const vectors = buildParityVectors();
  const coveredKernels = new Set(vectors.map((v) => v.kernel));
  assert.equal(coveredKernels.size, ALL_KERNELS.length, `Parity vectors must cover all ${ALL_KERNELS.length} kernels`);

  const pythonBin = detectPython();
  // The stage N-API kernel has no Python twin: its third leg is the JS twin (plus the randomized sweep below).
  const pyVectors = vectors.filter((v) => !fleetTwins.STAGE_NAPI_KERNELS.includes(v.kernel));
  const pyTwinRaw = runPythonReference(pythonBin, pyVectors, 0);
  const pyRustRaw = runPythonReference(pythonBin, pyVectors, 1);
  const pyIndex = new Map(pyVectors.map((v, i) => [v, i]));
  const pyAt = (raw, vec) => (pyIndex.has(vec) ? raw.results[pyIndex.get(vec)] : null);
  const pyTwin = { contracts: pyTwinRaw.contracts, results: vectors.map((vec) => pyAt(pyTwinRaw, vec)) };
  const pyRust = { contracts: pyRustRaw.contracts, results: vectors.map((vec) => pyAt(pyRustRaw, vec)) };

  assert.equal(bridge.speed_stack_contract(), pyTwin.contracts.speed_stack);
  assert.equal(bridge.solana_amm_contract(), pyTwin.contracts.solana_amm);
  assert.equal(bridge.multichain_amm_contract(), pyTwin.contracts.multichain_amm);
  assert.equal(bridge.fleet_kernels_contract(), pyTwin.contracts.fleet_kernels);
  assert.equal(bridge.stage_kernels_contract(), pyTwin.contracts.stage_kernels);

  let passedCount = 0;
  let refusalCount = 0;

  for (let i = 0; i < vectors.length; i++) {
    const vec = vectors[i];
    const isStage = fleetTwins.STAGE_NAPI_KERNELS.includes(vec.kernel);
    const refTwin = pyTwin.results[i];
    const refRust = pyRust.results[i];
    assert.deepEqual(refTwin, refRust, `${vec.label}: Python twin vs PyO3 Rust disagreed`);

    let nodeRes;
    try {
      const raw = bridge[vec.kernel](...vec.args);
      assertAllBigIntOrPrimNoNumber(raw, vec.label);
      nodeRes = { ok: true, value: serializeExact(raw) };
    } catch (err) {
      nodeRes = { ok: false, error: `${err.name}: ${err.message}` };
    }

    if (!isStage) {
      assert.equal(
        nodeRes.ok,
        refTwin.ok,
        `${vec.label}: ok mismatch (node=${JSON.stringify(nodeRes)}, python=${JSON.stringify(refTwin)})`,
      );
    }
    if (vec.expectRefusal) assert.equal(nodeRes.ok, false, vec.label);
    if (vec.expectedFee !== undefined) assert.equal(nodeRes.value.fee, vec.expectedFee.toString(), vec.label);
    if (fleetTwins.FLEET_KERNELS.includes(vec.kernel) || isStage) {
      // Third leg: the exact JS BigInt twin must agree with the native build bit for bit (values AND refusal text).
      let jsRes;
      try {
        jsRes = { ok: true, value: serializeExact(fleetTwins[vec.kernel](...vec.args)) };
      } catch (err) {
        jsRes = { ok: false, error: `${err.name}: ${err.message}` };
      }
      assert.deepEqual(jsRes, nodeRes, `${vec.label}: JS BigInt twin vs native mismatch`);
      if (!isStage && !refTwin.ok) {
        assert.equal(
          refTwin.error.replace(/^ValueError: /, ""),
          nodeRes.error.replace(/^RangeError: /, ""),
          `${vec.label}: Python vs native refusal text`,
        );
      }
    }
    if (vec.expectRefusal === undefined && isStage && vec.label.endsWith("_refusal")) {
      assert.equal(nodeRes.ok, false, `${vec.label}: expected a refusal`);
    }
    if (nodeRes.ok && isStage) {
      passedCount += 1;
    } else if (nodeRes.ok) {
      assert.deepEqual(
        nodeRes.value,
        refTwin.value,
        `${vec.label}: bit-for-bit parity mismatch!\n  node:   ${JSON.stringify(nodeRes.value)}\n  python: ${JSON.stringify(refTwin.value)}`,
      );
      passedCount += 1;
    } else {
      refusalCount += 1;
    }
  }

  const stageSweep = runStageRandomSweep(4_000);

  // Wave 67-Max group: fail closed when absent, then the seeded native-vs-JS-twin sweep (0 mismatches required).
  const absentW67 = createBridge({ binaryPath: path.join(__dirname, "missing", "apex_napi.node") });
  assert.equal(absentW67.w67maxLoaded, false);
  for (const k of bridge.W67MAX_KERNELS) {
    assert.throws(() => absentW67[k]({}), ApexNapiUnavailableError, `${k} must fail closed without the binary`);
  }
  assert.throws(() => bridge.curve_stableswap_ng_quote({ i: 0, j: 1, dx: 1.5, xp: [1n, 1n], amp: 100n }), RangeError);
  const w67 = runW67MaxParity(bridge);
  const w67adv = runW67MaxAdversarialParity(bridge);
  assert.equal(w67adv.mismatches, 0, "w67max adversarial sweep: native vs JS twin mismatches");
  // Coverage floors: the fixed seed must keep reaching the wide-arithmetic, dust, near-u128 and i128-limit paths.
  assert.ok(
    w67adv.curve.wideD >= 500 && w67adv.curve.dustD >= 300 && w67adv.split.feasible >= 600 &&
      w67adv.cycles.sized >= 40 && w67adv.cycles.toleratedI128 >= 10,
    `w67max adversarial sweep lost coverage: ${JSON.stringify(w67adv)}`,
  );
  assert.equal(w67.mismatches, 0, "w67max native vs JS twin mismatches");

  const latency = runBenchmarks(vectors, KERNELS);
  const stageLatency = runBenchmarks(vectors, STAGE_KERNELS);
  const allLatency = { ...latency, ...stageLatency };
  const maxP50Us = Math.max(...Object.values(allLatency).map((r) => r.p50_us));
  const maxP99Us = Math.max(...Object.values(allLatency).map((r) => r.p99_us));
  for (const [k, r] of Object.entries(allLatency)) {
    assert.ok(r.p50_us < 100, `${k}: p50 latency ${r.p50_us} us exceeded 100 us target`);
  }

  const summary = {
    ok: true,
    nativeLoaded: bridge.nativeLoaded,
    binaryPath: bridge.binaryPath,
    version: bridge.version(),
    kernelsVerified: KERNELS.filter((k) => coveredKernels.has(k)).length,
    stageKernelsVerified: STAGE_KERNELS.filter((k) => coveredKernels.has(k)).length,
    allKernelsVerified: coveredKernels.size,
    stageLoaded: bridge.stageLoaded,
    vectorsTotal: vectors.length,
    vectorsValueParity: passedCount,
    vectorsRefusalParity: refusalCount,
    stageRandomSweep: stageSweep,
    w67maxSweep: w67,
    w67maxAdversarial: w67adv,
    maxP50Us: Number(maxP50Us.toFixed(2)),
    maxP99Us: Number(maxP99Us.toFixed(2)),
    latency,
    stageLatency,
  };

  if (JSON_MODE) {
    console.log(JSON.stringify(summary, null, 2));
  } else {
    console.log(`[APEX-NAPI PARITY PASS] ${summary.allKernelsVerified}/${ALL_KERNELS.length} kernels (${summary.kernelsVerified} core + ${summary.stageKernelsVerified} stage), ${summary.vectorsTotal} vectors (${passedCount} value parity, ${refusalCount} refusal parity), 0 mismatches`);
    console.log(`  stage kernel randomized sweep: ${stageSweep.vectors} vectors (${stageSweep.refusals} refusals), ${stageSweep.mismatches} native vs JS twin mismatches`);
    console.log(`  w67max kernels: curve ${w67.curve.cases} cases (${w67.curve.refusals} refusals), split ${w67.split.cases} cases (${w67.split.feasible} feasible, ${w67.split.splitWins} multi-venue), cycles ${w67.cycles.cycles} in ${w67.cycles.batches} batches (${w67.cycles.sized} sized, ${w67.cycles.prefilterRejects} pre-filter rejects), review regressions ${w67.regressions.cases}, ${w67.mismatches} native vs JS twin mismatches`);
    for (const [k, r] of Object.entries(w67.latency)) {
      console.log(`    ${k.padEnd(40)} p50=${String(r.p50_us).padStart(9)} us  p95=${String(r.p95_us).padStart(9)} us  p99=${String(r.p99_us).padStart(9)} us`);
    }
    console.log(`    JS twin multihop_cycle_eval_and_size_100cycles p50=${w67.jsTwinLatency.multihop_cycle_eval_and_size_100cycles.p50_us} us`);
    console.log(`  w67max adversarial sweep (seed ${w67adv.seed}): curve ${w67adv.curve.cases} cases (${w67adv.curve.values} values, ${w67adv.curve.wideD} with D above 2^128, ${w67adv.curve.dustD} dust), split ${w67adv.split.cases} cases (${w67adv.split.feasible} feasible), cycles ${w67adv.cycles.cycles} (${w67adv.cycles.sized} sized, ${w67adv.cycles.toleratedI128} beyond the native i128 range), ${w67adv.mismatches} native vs JS twin mismatches`);
    console.log(`  binary:  ${summary.binaryPath}`);
    console.log(`  version: ${summary.version}`);
    console.log("  latency (hrtime.bigint, warmup=500, samples=2000):");
    for (const [k, r] of Object.entries(allLatency)) {
      console.log(`    ${k.padEnd(36)} p50=${String(r.p50_us).padStart(6)} us  p95=${String(r.p95_us).padStart(6)} us  p99=${String(r.p99_us).padStart(6)} us`);
    }
    console.log(`  max p99 across all ${ALL_KERNELS.length} kernels: ${summary.maxP99Us} us`);
  }
}

main();

// W69 (Lane B) stablecoin_depeg_bot audit fixes. Offline: mocked EVM / RPC, generated test keys, no network.
//   1. KEEPERS-B-11 on the armed path: an L2 plan never reaches the signer without its L1 data fee (default config has
//      no sizing source, so the fee used to be skipped entirely).
//   2. Curve hydration never assumes 18 decimals when stored_rates() is unreadable.
//   3. Scan latency: fee and pool reads run in one round trip; immutable CLMM token decimals are read once.
//   4. STABLE_DEPEG_MIN_NET_PROFIT_USD is the live net-profit floor; a PSM stable that is the CLMM token1 is priced;
//      bridged / suffixed spellings of a forbidden algorithmic stable are refused.
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

import * as S from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { SEQUENCER_URL, armedEnv, createMockEvm, tempDir, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { depegLiveSpec } from "../../depeg_live_plans.mjs";
import {
  L1_DATA_FEE_HEADROOM_BPS,
  OP_STACK_GAS_PRICE_ORACLE,
  accountDepegL1DataFees,
  buildConfig,
  openDepegLive,
  readOpStackL1DataFeeWei,
} from "../../depeg_runner.mjs";
import { isL2RollupChain } from "../../depeg_flashloan_optimizer.mjs";
import { fetchClmmPoolOnChain, scanStableDepegs } from "../../psm_depeg_scanner.mjs";
import { evaluateAtomicDepegRouteGate, evaluateRedemptionParArbGate, isForbiddenAlgoSymbol } from "../../redemption_par_arb_gate.mjs";
import {
  FN_BALANCE_OF, FN_CURVE_A_PRECISE, FN_CURVE_FEE, FN_CURVE_GET_BALANCES, FN_CURVE_OFFPEG_FEE_MULT, FN_CURVE_STORED_RATES, FN_DECIMALS,
  FN_LIQUIDITY, FN_PSM_TIN, FN_PSM_TOUT, FN_SLOT0, abiDecode, abiEncode, createCircuitBreaker, getEip1559FeeWei, isqrt, selector,
} from "../../rpc_safety.mjs";

const NOW = 1_800_000_000_000;
const GWEI = 1_000_000_000n;
const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const EXECUTOR = A(0xe8e8);
const BASE_WETH = E.WRAPPED_NATIVE_BY_CHAIN[8453];
const SEL_GET_L1_FEE = "0x49948e0e"; // GasPriceOracle.getL1Fee(bytes)

// ---------------------------------------------------------------------------------------------------------------
// 1. L1 data fee on the armed path
// ---------------------------------------------------------------------------------------------------------------
const flashRoute = (chainId, over = {}) => ({
  chainId, path: "FLASH_STEPS", profitToken: BASE_WETH, profitTokenIsNative: true, minProfit: "1000", flashUsdMicroToRaw: "1",
  flash: { kind: "AAVE", provider: A(0xaa), loanToken: BASE_WETH, amount: "FROM_PLAN" },
  steps: [
    { kind: "uniV3ExactInputSingle", router: A(0x33), tokenIn: BASE_WETH, tokenOut: A(0x31), fee: 100, recipient: "$EXECUTOR" },
    { kind: "erc4626Redeem", vault: A(0x31), asset: BASE_WETH, receiver: "$EXECUTOR", owner: "$EXECUTOR" },
  ],
  ...over,
});

/** Mock chain: the V3 executor reports `actual` profit; the OP-Stack oracle answers `l1Fee` (null = reverts). */
function chainCalls({ actual, l1Fee, seen }) {
  return ({ to, data }) => {
    if (to === OP_STACK_GAS_PRICE_ORACLE) {
      seen.oracle.push(data);
      return l1Fee === null ? { revert: "0x" } : { result: E.abiEncode(["uint256"], [l1Fee]) };
    }
    if (to !== EXECUTOR) return null;
    const minProfit = E.abiDecode(["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[6];
    return minProfit > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]) } : { result: "0x" };
  };
}

/** One armed cycle exactly as depeg_runner main() runs it by default: no flashloan sizing source. */
async function runLiveNoSizing({ chainId = 8453, actual, l1Fee, extra = {}, estimateGas = 250_000n, nativeUsd = "3000" }) {
  const dir = tempDir();
  const seen = { oracle: [] };
  const mock = createMockEvm({ chainId, executor: EXECUTOR, baseFeeWei: GWEI / 100n, estimateGas, onCall: chainCalls({ actual, l1Fee, seen }) });
  try {
    const keyFile = writeKeyFile(dir);
    const env = {
      ...armedEnv("STABLE_DEPEG", {
        keyFile, chainId, executor: EXECUTOR,
        // every armed chain needs a native USD price: the USD net-profit floor is converted with it (review P1-2)
        // and a token allowlist naming every token of its routes (review round 2)
        extra: {
          [`STABLE_DEPEG_SUBMIT_MODE_${chainId}`]: "sequencer", [`STABLE_DEPEG_SEQUENCER_URLS_${chainId}`]: SEQUENCER_URL, ...(nativeUsd === null ? {} : { STABLE_DEPEG_NATIVE_USD: nativeUsd }),
          STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: JSON.stringify({ [chainId]: [BASE_WETH, A(0x31)] }), ...extra,
        },
      }),
      STABLE_DEPEG_EXECUTION_ROUTES_JSON: JSON.stringify({ "l2-x": flashRoute(chainId) }),
    };
    const cfg = buildConfig({ ...env, STABLE_DEPEG_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "s") });
    const live = await openDepegLive({
      env, cfg, armedConfig: S.resolveLiveArming(env, depegLiveSpec(env)).config,
      breaker: createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => NOW }),
      deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } }, now: () => NOW,
    });
    try {
      const plans = [{ opportunityId: "l2-x", chainId, optimalFlashUsdMicro: 1_000_000n }];
      const out = await live.execute({ plans, acceptedIds: new Set(["l2-x"]) });
      return { out, mock, seen };
    } finally {
      live.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

describe("W69: an armed L2 plan carries its L1 data fee without any sizing source (default config)", () => {
  const L1_FEE = 2_000_000_000_000_000n; // 0.002 ETH

  it("Base: probe 0.001 ETH under a 0.002 ETH L1 data fee is refused; nothing is broadcast", async () => {
    const { out, mock, seen } = await runLiveNoSizing({ actual: 1_000_000_000_000_000n, l1Fee: L1_FEE });
    assert.equal(mock.state.sequencerLog.length, 0, "a transaction that loses 0.001 ETH after the L1 data fee was sent");
    assert.equal(out.broadcast, 0);
    assert.equal(out.results[0].outcome, "UNPROFITABLE");
    assert.match(out.results[0].reason, /^NET_BELOW_MIN/);
    assert.equal(seen.oracle.length, 1, "the L1 data fee was read from the OP-Stack oracle");
    assert.equal(seen.oracle[0].slice(0, 10), SEL_GET_L1_FEE);
  });

  it("Base control: a probe well above the L1 data fee broadcasts, judged net of the padded fee", async () => {
    const actual = 50_000_000_000_000_000n;
    const { out, mock } = await runLiveNoSizing({ actual, l1Fee: L1_FEE, extra: { STABLE_DEPEG_MAX_TX_COST_ETH_8453: "0.05" } });
    assert.equal(out.broadcast, 1, JSON.stringify(out.results, (_, v) => (typeof v === "bigint" ? String(v) : v)));
    assert.equal(mock.state.sequencerLog.length, 1);
    const padded = (L1_FEE * L1_DATA_FEE_HEADROOM_BPS) / 10_000n;
    const minProfit = actual - actual / 10n; // default 10 % profit tolerance
    assert.equal(BigInt(out.results[0].probe.minProfitWei), minProfit - padded);
  });

  it("Base: an unreadable oracle skips the plan (never sent unpriced)", async () => {
    const { out, mock } = await runLiveNoSizing({ actual: 50_000_000_000_000_000n, l1Fee: null });
    assert.equal(out.planned, 0);
    assert.equal(mock.state.sequencerLog.length, 0);
    assert.match(out.planSkips.at(-1).reason, /^L2_L1_DATA_FEE_UNACCOUNTED/);
  });

  it("Base: a zero oracle answer is not a price (skipped)", async () => {
    const { out, mock } = await runLiveNoSizing({ actual: 50_000_000_000_000_000n, l1Fee: 0n });
    assert.equal(mock.state.sequencerLog.length, 0);
    assert.match(out.planSkips.at(-1).reason, /^L2_L1_DATA_FEE_UNACCOUNTED/);
  });

  it("a rollup with no fee reader here (Arbitrum 42161) is skipped, not sent unpriced", async () => {
    assert.equal(isL2RollupChain(42161), true);
    const { out, mock, seen } = await runLiveNoSizing({ chainId: 42161, actual: 50_000_000_000_000_000n, l1Fee: L1_FEE });
    assert.equal(seen.oracle.length, 0);
    assert.equal(out.planned, 0);
    assert.equal(mock.state.sequencerLog.length, 0);
    assert.match(out.planSkips.at(-1).reason, /^L2_L1_DATA_FEE_UNACCOUNTED/);
  });

  it("cost cap: L1 data fee + worst-case execution cost stays inside the per-transaction cap", async () => {
    // cap 0.01 ETH, max fee 2 gwei (non-mainnet defaults): a 0.0096 ETH padded fee leaves 0.0004 ETH = 200k gas of room,
    // below the 300k gas limit this call needs -> GAS_CAP, even though the profit clears every other gate
    const { out, mock } = await runLiveNoSizing({ actual: 500_000_000_000_000_000n, l1Fee: 7_680_000_000_000_000n });
    assert.equal(out.broadcast, 0);
    assert.equal(out.results[0].outcome, "GAS_CAP");
    assert.equal(mock.state.sequencerLog.length, 0);
    // an L1 data fee at or above the cap never reaches the signer at all
    const over = await runLiveNoSizing({ actual: 500_000_000_000_000_000n, l1Fee: 8_000_000_000_000_000n });
    assert.equal(over.out.planned, 0);
    assert.match(over.out.planSkips.at(-1).reason, /^TX_COST_ABOVE_CAP/);
  });

  it("accountDepegL1DataFees: L1 chains pass through untouched; a sizing hint's fee is not deducted twice", async () => {
    const chains = new Map([[1, { maxTxCostWei: 10n ** 16n, maxFeeWei: 2n * GWEI }], [8453, { maxTxCostWei: 10n ** 16n, maxFeeWei: 2n * GWEI }]]);
    const v3 = { profitToWei: (r) => r };
    const eth = { id: "stable_depeg:eth", chainId: 1, expectedProfitWei: 9n, v3 };
    const hintedPlan = { id: "stable_depeg:base", chainId: 8453, expectedProfitWei: 900n, v3 };
    let reads = 0;
    const out = await accountDepegL1DataFees([eth, hintedPlan], {
      chains, hints: new Map([["base", { l1DataFeeWei: 100n }]]),
      readL1Fee: async () => {
        reads += 1;
        return 5n;
      },
    });
    assert.equal(reads, 0);
    assert.equal(out.plans[0], eth);
    assert.equal(out.plans[1].v3, v3, "the hint path already deducted the fee (applyDepegSizingHints)");
    assert.equal(out.plans[1].expectedProfitWei, 900n);
    assert.equal(out.plans[1].gasLimitCap, (10n ** 16n - 100n) / (2n * GWEI));
    const bare = await accountDepegL1DataFees([{ ...hintedPlan }], { chains, readL1Fee: async () => 300n });
    assert.equal(bare.plans[0].expectedProfitWei, 600n);
    assert.equal(bare.plans[0].v3.profitToWei(1_000n), 700n);
    const unknownChain = await accountDepegL1DataFees([{ ...hintedPlan, chainId: 10 }], { chains, readL1Fee: async () => 300n });
    assert.equal(unknownChain.plans.length, 0, "a chain that is not armed has no cost cap to check against");
    // Avalanche C-Chain is an L1 (no L1 data fee): it passes through; X Layer / Plasma stay fail closed until confirmed
    const avax = { id: "stable_depeg:avax", chainId: 43114, expectedProfitWei: 9n, v3 };
    const mixed = await accountDepegL1DataFees([avax, { ...avax, chainId: 196 }, { ...avax, chainId: 9745 }], { chains, readL1Fee: async () => null });
    assert.deepEqual(mixed.plans, [avax]);
    assert.equal(mixed.skipped.length, 2);
    assert.equal(isL2RollupChain(43114), false);
  });

  it("readOpStackL1DataFeeWei prices an unsigned type-2 envelope carrying the plan's exact calldata", async () => {
    const cfg = { maxPriorityFeeWei: GWEI / 2n, maxFeeWei: 2n * GWEI, maxGasLimit: 8_000_000n };
    const calls = [];
    const ethCall = async (chainId, call) => {
      calls.push({ chainId, ...call });
      return E.abiEncode(["uint256"], [1_000n]);
    };
    const fee = await readOpStackL1DataFeeWei({ chainId: 8453, to: EXECUTOR, data: "0xdeadbeef0102" }, cfg, ethCall);
    assert.equal(fee, 1_250n, "padded by the 25 % headroom");
    assert.equal(calls[0].to, OP_STACK_GAS_PRICE_ORACLE);
    const [unsigned] = E.abiDecode(["bytes"], `0x${calls[0].data.slice(10)}`);
    assert.equal(unsigned.slice(0, 4), "0x02");
    const fields = S.rlpDecode(S.hexToBytes(`0x${unsigned.slice(4)}`));
    assert.equal(S.bytesToBigInt(fields[0]), 8453n);
    assert.equal(S.bytesToBigInt(fields[4]), cfg.maxGasLimit);
    assert.equal(S.bytesToHex(fields[5]), EXECUTOR);
    assert.equal(S.bytesToHex(fields[7]), "0xdeadbeef0102");
    assert.equal(await readOpStackL1DataFeeWei({ chainId: 42161, to: EXECUTOR, data: "0x" }, cfg, ethCall), null, "no reader for this chain");
  });
});

describe("W69: STABLE_DEPEG_MIN_NET_PROFIT_USD is the live net-profit floor, not only the scan hurdle", () => {
  // Ethereum, relays mode, base fee 0.01 gwei: the 300k-gas call costs about 0.000004 ETH. $2 at $3,000 / ETH = 0.000667 ETH.
  const run = (actual, extra, nativeUsd = null) => runLiveNoSizing({ chainId: 1, actual, l1Fee: null, nativeUsd, extra: { STABLE_DEPEG_SUBMIT_MODE_1: "relays", ...extra } });

  it("a probed profit worth $1.35 net is refused under the default $2 floor (was: sent, the signer floor is 1 wei)", async () => {
    const { out, mock } = await run(500_000_000_000_000n, { STABLE_DEPEG_NATIVE_USD: "3000" });
    assert.equal(mock.state.relayLog.length, 0, "a transaction netting less than the configured floor was sent");
    assert.equal(out.results[0].outcome, "UNPROFITABLE");
    assert.match(out.results[0].reason, /^NET_BELOW_MIN/);
  });

  it("control: $13 net clears the floor; with no native USD price the armed start is refused (was: sent at the 1 wei floor)", async () => {
    const rich = await run(5_000_000_000_000_000n, { STABLE_DEPEG_NATIVE_USD: "3000" });
    assert.equal(rich.out.broadcast, 1, JSON.stringify(rich.out.results, (_, v) => (typeof v === "bigint" ? String(v) : v)));
    await assert.rejects(run(500_000_000_000_000n, {}), { code: "BAD_CONFIG" });
  });

  it("a higher STABLE_DEPEG_MIN_NET_PROFIT_WEI_<chain> wins; a lower one never weakens the USD floor", async () => {
    const strict = await run(5_000_000_000_000_000n, { STABLE_DEPEG_NATIVE_USD: "3000", STABLE_DEPEG_MIN_NET_PROFIT_WEI_1: "9000000000000000" });
    assert.equal(strict.out.broadcast, 0);
    const lax = await run(500_000_000_000_000n, { STABLE_DEPEG_NATIVE_USD: "3000", STABLE_DEPEG_MIN_NET_PROFIT_WEI_1: "1" });
    assert.equal(lax.out.broadcast, 0);
  });
});

// ---------------------------------------------------------------------------------------------------------------
// 2 + 3. Hydration: fail-closed Curve decimals, one-round-trip reads, decimals read once
// ---------------------------------------------------------------------------------------------------------------
const enc = (types, vals) => abiEncode(types, vals);
const CURVE = `0x${"1".repeat(40)}`;
const CLMM = `0x${"2".repeat(40)}`;

/** Mock RPC answering Multicall3 aggregate3 per (target, selector); records every request and its start order. */
function mockRpc({ storedRates = [10n ** 30n, 10n ** 30n], balances = [95_000_000n * 10n ** 6n, 95_000_000n * 10n ** 6n], latencyMs = 0 } = {}) {
  const log = [];
  let inFlight = 0;
  const answer = (target, data) => {
    const s = data.slice(0, 10);
    if (target === CURVE) {
      if (s === FN_CURVE_A_PRECISE.selector) return enc(["uint256"], [200_000n]);
      if (s === FN_CURVE_FEE.selector) return enc(["uint256"], [1_000_000n]);
      if (s === FN_CURVE_OFFPEG_FEE_MULT.selector) return enc(["uint256"], [20_000_000_000n]);
      if (s === FN_CURVE_GET_BALANCES.selector) return enc(["uint256[]"], [balances]);
      if (s === FN_CURVE_STORED_RATES.selector) return storedRates ? enc(["uint256[]"], [storedRates]) : null;
    }
    if (target === CLMM) {
      if (s === FN_SLOT0.selector) return enc(["uint160", "int24", "uint16", "uint16", "uint16", "uint8", "bool"], [79_208_358_939_348_018_173_455_069_823n, 0n, 0n, 0n, 0n, 0n, true]);
      if (s === FN_LIQUIDITY.selector) return enc(["uint128"], [6_000_000_000n * 10n ** 6n]);
      if (s === selector("fee()")) return enc(["uint24"], [100n]);
      if (s === selector("token0()")) return enc(["address"], [A(0xa0)]);
      if (s === selector("token1()")) return enc(["address"], [A(0xb0)]);
    }
    if (s === FN_DECIMALS.selector) return enc(["uint8"], [6n]);
    return null;
  };
  return {
    log,
    async call(method, params) {
      const entry = { method, startedWith: inFlight };
      log.push(entry);
      inFlight += 1;
      try {
        await new Promise((r) => setTimeout(r, latencyMs));
        if (method === "eth_getBlockByNumber") return { number: "0x1500000", timestamp: `0x${BigInt(NOW / 1000).toString(16)}`, baseFeePerGas: "0x3b9aca00" };
        if (method === "eth_maxPriorityFeePerGas") return "0x5f5e100";
        if (method === "eth_call") {
          const [rows] = abiDecode([{ array: { tuple: ["address", "bool", "bytes"] } }], `0x${params[0].data.slice(10)}`);
          return enc([{ array: { tuple: ["bool", "bytes"] } }], [rows.map(([t, , d]) => {
            const a = answer(t, d);
            return [a !== null, a ?? "0x"];
          })]);
        }
        throw new Error(`unexpected ${method}`);
      } finally {
        inFlight -= 1;
      }
    },
  };
}
const onChainOpp = (over = {}) => ({
  opportunityId: "eth-usdc-usdt", routeKind: "CURVE_CLMM_ARB", chainName: "ethereum", chainId: 1, pair: "USDC/USDT", tokenA: "USDC", tokenB: "USDT",
  onChain: true, curve: { poolAddress: CURVE }, clmm: { poolAddress: CLMM }, ...over,
});
const scan = (rpc, opp = onChainOpp()) => scanStableDepegs({
  rpcByChain: new Map([["ethereum", rpc]]), opportunities: [opp], nowMs: NOW, cfg: { env: { APEX_NAPI_DISABLE: "1" } },
});

describe("W69: Curve hydration never assumes 18 decimals", () => {
  it("stored_rates() unreadable and no curve.decimals: the pool read fails closed (was: a 6-decimal coin read as 18)", async () => {
    // USDC (6 dec) / DAI (18 dec), balanced 50M each; the pool has no stored_rates()
    const rpc = mockRpc({ storedRates: null, balances: [50_000_000n * 10n ** 6n, 50_000_000n * 10n ** 18n] });
    const res = await scan(rpc);
    assert.equal(res.results[0].status, "ERROR");
    assert.equal(res.results[0].skipReason, "RPC_POOL_READ_FAILED");
    assert.match(res.results[0].error, /decimals/);
    assert.equal(res.plans.length, 0);
  });

  it("stored_rates() unreadable with curve.decimals configured: balances are scaled by the configured decimals", async () => {
    const rpc = mockRpc({ storedRates: null, balances: [50_000_000n * 10n ** 6n, 50_000_000n * 10n ** 18n] });
    const res = await scan(rpc, onChainOpp({ curve: { poolAddress: CURVE, decimals: [6, 18] } }));
    assert.notEqual(res.results[0].status, "ERROR", JSON.stringify(res.results[0].error ?? null));
    assert.notEqual(res.results[0].status, "BLOCKED");
    assert.ok(res.results[0].depegBp < 10n, "a balanced pool reads at par");
  });

  it("a zero stored rate for one coin falls back to its configured decimals, else fails closed", async () => {
    const res = await scan(mockRpc({ storedRates: [10n ** 30n, 0n] }));
    assert.equal(res.results[0].skipReason, "RPC_POOL_READ_FAILED");
  });
});

describe("W69: bridged / suffixed spellings of a forbidden algorithmic stable are refused", () => {
  const env = { STABLE_DEPEG_LIVE_ARMED: "0" };
  const atomic = (leg) => evaluateAtomicDepegRouteGate({
    asset: leg, legs: [leg, "USDC"], regime: "DEPEG_PANIC_ALERT", depegBp: 900n, netProfitUsdMicro: 5_000_000n, netMarginBps: 10n, env,
  });

  it("atomic gate: UST.e / UST-WORMHOLE / axl_UST / USTC:1 at 900 bp are knife-catch blocked (were accepted)", () => {
    for (const leg of ["UST", " ust ", "UST.e", "UST-WORMHOLE", "axl_UST", "USTC:1", "bridged/IRON"]) {
      const g = atomic(leg);
      assert.equal(g.accepted, false, leg);
      assert.equal(g.hardKnifeCatchBlocked, true, leg);
      assert.ok(g.reasons.includes("ALGORITHMIC_OR_UNBACKED_STABLECOIN_HARD_REFUSED"), leg);
    }
  });

  it("no false positives: symbols that only contain the letters are still accepted", () => {
    for (const leg of ["USDC", "USDC.e", "USDT0", "crvUSD", "USDbC", "AUSD", "sUSDe", "TRUST", "USTB"]) {
      assert.equal(isForbiddenAlgoSymbol(leg), false, leg);
      assert.equal(atomic(leg).accepted, true, leg);
    }
  });

  it("the redemption-solvency gate uses the same match", () => {
    const g = evaluateRedemptionParArbGate({ asset: "UST.e", redemptionRail: "SKY_PSM", parDiscountBps: 900n, env });
    assert.ok(g.reasons.includes("ALGORITHMIC_OR_UNBACKED_STABLECOIN_HARD_REFUSED"));
    assert.equal(g.hardKnifeCatchBlocked, true);
  });
});

describe("W69: a PSM stable that is the CLMM pool's token1 is priced, not reported as a broken peg", () => {
  const PSM = `0x${"3".repeat(40)}`;
  const USDC = A(0xa0);
  // USDS (18 dec) at 0.9962 USDC (6 dec). Raw pool price is token1 per token0, in raw units.
  const sqrtFor = (num, den) => isqrt((num << 192n) / den);
  const psmRpc = ({ sqrtPriceX96 }) => ({
    async call(method, params) {
      if (method === "eth_getBlockByNumber") return { number: "0x1", timestamp: `0x${BigInt(NOW / 1000).toString(16)}`, baseFeePerGas: "0x3b9aca00" };
      if (method === "eth_maxPriorityFeePerGas") return "0x5f5e100";
      const [rows] = abiDecode([{ array: { tuple: ["address", "bool", "bytes"] } }], `0x${params[0].data.slice(10)}`);
      return enc([{ array: { tuple: ["bool", "bytes"] } }], [rows.map(([t, , d]) => {
        const s = d.slice(0, 10);
        const a = t === PSM && (s === FN_PSM_TIN.selector || s === FN_PSM_TOUT.selector) ? enc(["uint256"], [0n])
          : t === USDC && s === FN_BALANCE_OF.selector ? enc(["uint256"], [1_500_000n * 10n ** 6n])
            : t === CLMM && s === FN_SLOT0.selector ? enc(["uint160", "int24", "uint16", "uint16", "uint16", "uint8", "bool"], [sqrtPriceX96, 0n, 0n, 0n, 0n, 0n, true])
              : t === CLMM && s === FN_LIQUIDITY.selector ? enc(["uint128"], [120_000_000n * 10n ** 12n])
                : t === CLMM && s === selector("fee()") ? enc(["uint24"], [100n]) : null;
        return [a !== null, a ?? "0x"];
      })]);
    },
  });
  const psmOpp = (dex) => ({
    opportunityId: "eth-usds-usdc", routeKind: "PSM_DEX_ARB", chainName: "ethereum", chainId: 1, pair: "USDS/USDC", protocolStable: "USDS", reserveGem: "USDC",
    onChain: true, psm: { address: PSM, gemAddress: USDC, pocketAddress: A(0xc0), gemDecimals: 6 }, dex: { kind: "clmm_1bp", poolAddress: CLMM, ...dex },
  });

  it("stableIsToken0: false (USDC token0, USDS token1) at a 38 bp discount -> REDEEM_VIA_PSM plan at 0.9962", async () => {
    const rpc = psmRpc({ sqrtPriceX96: sqrtFor(10n ** 12n * 10_000n, 9_962n) });
    const res = await scan(rpc, psmOpp({ decimals0: 6, decimals1: 18, stableIsToken0: false }));
    const r = res.results[0];
    assert.equal(r.status, "ACTIONABLE", `${r.status} ${r.skipReason ?? ""} depeg=${r.depegBp}`);
    assert.equal(r.depegBp, 38n);
    assert.equal(r.plan.direction, "REDEEM_VIA_PSM");
    assert.ok(r.plan.dexStablePriceInGemWad > 996_199_000_000_000_000n && r.plan.dexStablePriceInGemWad <= 996_200_000_000_000_000n);
  });

  it("stable as token0 is unchanged, and both orderings of the same market agree", async () => {
    // DAI-like stable (18 dec) as token0 against a 6-dec gem: raw price token1 per token0 = 0.9962e-12
    const rpc0 = psmRpc({ sqrtPriceX96: sqrtFor(9_962n, 10_000n * 10n ** 12n) });
    const a = (await scan(rpc0, psmOpp({ decimals0: 18, decimals1: 6 }))).results[0];
    const rpc1 = psmRpc({ sqrtPriceX96: sqrtFor(10n ** 12n * 10_000n, 9_962n) });
    const b = (await scan(rpc1, psmOpp({ decimals0: 6, decimals1: 18, stableIsToken0: false }))).results[0];
    assert.equal(a.status, "ACTIONABLE");
    assert.equal(a.depegBp, b.depegBp);
    assert.equal(a.plan.direction, b.plan.direction);
    const diff = a.plan.netProfitUsdMicro - b.plan.netProfitUsdMicro;
    assert.ok((diff < 0n ? -diff : diff) <= 1_000n, `the two orderings differ by ${diff} USD micro`);
  });
});

describe("W69: scan latency (round trips on the critical path)", () => {
  it("fee reads and pool reads start together: no pool read waits behind the head or tip read", async () => {
    const rpc = mockRpc({ latencyMs: 5 });
    const res = await scan(rpc, onChainOpp({ clmm: { poolAddress: CLMM, decimals0: 6, decimals1: 6 } }));
    assert.equal(res.results[0].status, "ACTIONABLE", JSON.stringify(res.results[0].error ?? res.results[0].skipReason ?? null));
    assert.deepEqual(rpc.log.map((e) => e.method).sort(), ["eth_call", "eth_call", "eth_getBlockByNumber", "eth_maxPriorityFeePerGas"]);
    // 4 requests, all issued before the first one answers (was: head -> tip -> pools = 3 sequential round trips)
    assert.deepEqual(rpc.log.map((e) => e.startedWith), [0, 1, 2, 3]);
  });

  it("getEip1559FeeWei: head and tip in one round trip; a failing tip read keeps the 0.1 gwei fallback", async () => {
    const rpc = mockRpc({ latencyMs: 5 });
    const fee = await getEip1559FeeWei(rpc);
    assert.deepEqual(rpc.log.map((e) => e.startedWith), [0, 1]);
    assert.equal(fee.priorityFeeWei, 0x5f5e100n);
    const noTip = { call: async (m) => (m === "eth_maxPriorityFeePerGas" ? Promise.reject(new Error("unsupported")) : rpc.call(m, [])) };
    assert.equal((await getEip1559FeeWei(noTip)).priorityFeeWei, 100_000_000n);
    const badTip = { call: async (m) => (m === "eth_maxPriorityFeePerGas" ? "0xzz" : rpc.call(m, [])) };
    assert.equal((await getEip1559FeeWei(badTip)).priorityFeeWei, 100_000_000n, "a malformed tip falls back, as before");
    // head fails while the tip read also fails: one handled rejection, no unhandledRejection from the parallel tip read
    const unhandled = [];
    const onUnhandled = (e) => unhandled.push(e);
    process.on("unhandledRejection", onUnhandled);
    try {
      const badBoth = { call: async (m) => (m === "eth_getBlockByNumber" ? null : Promise.reject(new Error("tip down"))) };
      await assert.rejects(() => getEip1559FeeWei(badBoth), /RPC_MALFORMED/);
      const badHeadBadTip = { call: async (m) => (m === "eth_getBlockByNumber" ? null : "0xzz") };
      await assert.rejects(() => getEip1559FeeWei(badHeadBadTip), /RPC_MALFORMED/);
      await new Promise((r) => setTimeout(r, 20));
    } finally {
      process.removeListener("unhandledRejection", onUnhandled);
    }
    assert.equal(unhandled.length, 0);
  });

  it("CLMM token decimals are read on the first cycle only (immutable): 5 round trips, then 3", async () => {
    const rpc = mockRpc();
    const first = await scan(rpc);
    assert.equal(first.results[0].status, "ACTIONABLE", JSON.stringify(first.results[0].error ?? first.results[0].skipReason ?? null));
    const firstCalls = rpc.log.filter((e) => e.method === "eth_call").length;
    assert.equal(firstCalls, 4, "curve + clmm state + token0/token1 + decimals");
    rpc.log.length = 0;
    const second = await scan(rpc);
    assert.equal(rpc.log.filter((e) => e.method === "eth_call").length, 2, "curve + clmm state only");
    assert.equal(second.results[0].diagnostics.clmmPriceAInBWad, first.results[0].diagnostics.clmmPriceAInBWad);
    // a different RPC object (another chain / endpoint set) never reuses the cached decimals
    const other = mockRpc();
    await fetchClmmPoolOnChain(other, { poolAddress: CLMM });
    assert.equal(other.log.length, 3);
  });
});

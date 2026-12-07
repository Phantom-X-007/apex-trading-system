// W69 (Lane B) stablecoin_depeg_bot audit fixes. Offline: mocked EVM / RPC, generated test keys, no network.
//   1. KEEPERS-B-11 on the armed path: the shared signer charges the rollup L1 data fee once (PR #742); the bot never
//      deducts it again and only refuses, before the signer, a chain the signer has no fee model for.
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
import { SEQUENCER_URL, armedEnv, createMockEvm as createMockEvmAt, tempDir, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { scanBlockAt, twoSignerHosts } from "./two_provider_fixture.mjs";
import { depegLiveSpec } from "../../depeg_live_plans.mjs";
import { buildConfig, openDepegLive } from "../../depeg_runner.mjs";
import { isL2RollupChain } from "../../depeg_flashloan_optimizer.mjs";
import { fetchClmmPoolOnChain, scanStableDepegs } from "../../psm_depeg_scanner.mjs";
import { evaluateAtomicDepegRouteGate, evaluateRedemptionParArbGate, isForbiddenAlgoSymbol } from "../../redemption_par_arb_gate.mjs";
import {
  FN_BALANCE_OF, FN_CURVE_A_PRECISE, FN_CURVE_FEE, FN_CURVE_GET_BALANCES, FN_CURVE_OFFPEG_FEE_MULT, FN_CURVE_STORED_RATES, FN_DECIMALS,
  FN_LIQUIDITY, FN_PSM_TIN, FN_PSM_TOUT, FN_SLOT0, abiDecode, abiEncode, createCircuitBreaker, getEip1559FeeWei, isqrt, selector,
} from "../../rpc_safety.mjs";

const NOW = 1_800_000_000_000;
// W68 round 8 (R7-2b): the mock chain stamps its head from this file's fixed clock, not the wall clock
const createMockEvm = (o = {}) => createMockEvmAt({ now: () => NOW, ...o });
const GWEI = 1_000_000_000n;
const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const EXECUTOR = A(0xe8e8);
const BASE_WETH = E.WRAPPED_NATIVE_BY_CHAIN[8453];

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

/** Mock chain: the V3 executor reports `actual` profit (the OP-Stack oracle is answered by the mock EVM itself). */
function chainCalls({ actual }) {
  return ({ to, data }) => {
    if (to !== EXECUTOR) return null;
    const minProfit = E.abiDecode(["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[6];
    return minProfit > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]) } : { result: "0x" };
  };
}

/**
 * One armed cycle exactly as depeg_runner main() runs it by default: no flashloan sizing source. `l1Fee` is what the
 * OP-Stack GasPriceOracle answers the signer's getL1FeeUpperBound (null = it reverts). `allow` = the chain's token
 * allowlist. Returns the signer's oracle reads (`oracleReads`) and how many plans reached it (`out.planned`).
 */
async function runLiveNoSizing({ chainId = 8453, actual, l1Fee, extra = {}, estimateGas = 250_000n, nativeUsd = "3000", allow = [BASE_WETH, A(0x31)] }) {
  const dir = tempDir();
  const mock = createMockEvm({ chainId, executor: EXECUTOR, baseFeeWei: GWEI / 100n, estimateGas, l1FeeUpperBoundWei: l1Fee, onCall: chainCalls({ actual }) });
  try {
    const keyFile = writeKeyFile(dir);
    const env = {
      ...armedEnv("STABLE_DEPEG", {
        keyFile, chainId, executor: EXECUTOR,
        // every armed chain needs a native USD price: the USD net-profit floor is converted with it (review P1-2)
        // and a token allowlist naming every token of its routes (review round 2)
        extra: {
          ...twoSignerHosts(chainId), [`STABLE_DEPEG_SUBMIT_MODE_${chainId}`]: "sequencer", [`STABLE_DEPEG_SEQUENCER_URLS_${chainId}`]: SEQUENCER_URL, ...(nativeUsd === null ? {} : { STABLE_DEPEG_NATIVE_USD: nativeUsd }),
          STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: JSON.stringify({ [chainId]: allow }), ...extra,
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
      const plans = [{ opportunityId: "l2-x", chainId, optimalFlashUsdMicro: 1_000_000n, ...scanBlockAt(mock) }];
      const estimatesBefore = mock.state.readLog.filter((m) => m === "eth_estimateGas").length;
      const out = await live.execute({ plans, acceptedIds: new Set(["l2-x"]) });
      const estimates = mock.state.readLog.filter((m) => m === "eth_estimateGas").length - estimatesBefore;
      const oracleReads = mock.state.l1FeeLog.filter((r) => r.fn === "l1FeeUpperBound").length;
      return { out, mock, oracleReads, estimates };
    } finally {
      live.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

const big = (_, v) => (typeof v === "bigint" ? String(v) : v);

describe("W69: the rollup L1 data fee is charged ONCE, by the shared signer (default config, no sizing source)", () => {
  const L1_FEE = 2_000_000_000_000_000n; // 0.002 ETH, as the signer's getL1FeeUpperBound reads it

  it("Base: a probe positive after ONE L1-fee deduction is no longer refused; it reaches the signer once and broadcasts", async () => {
    // probe 0.004 ETH -> minProfit 0.0036 ETH; after the signer's 0.00225 ETH fee 0.00135 ETH > the $2 floor (0.00067 ETH).
    // Charged twice (bot 0.0025 padded + signer 0.00225) it was refused NET_BELOW_MIN.
    const actual = 4_000_000_000_000_000n;
    const { out, mock, oracleReads, estimates } = await runLiveNoSizing({ actual, l1Fee: L1_FEE });
    assert.equal(out.planned, 1);
    assert.equal(out.broadcast, 1, JSON.stringify(out.results, big));
    assert.equal(mock.state.sequencerLog.length, 1);
    assert.equal(oracleReads, 1, "one L1 fee read, by the signer");
    assert.equal(estimates, 1, "the plan reached the signer once");
    assert.equal(BigInt(out.results[0].probe.minProfitWei), actual - actual / 10n, "the probed profit reaches the signer gross");
  });

  it("Base: the signer still refuses a probe the L1 data fee makes unprofitable; nothing is broadcast", async () => {
    const { out, mock, oracleReads } = await runLiveNoSizing({ actual: 2_000_000_000_000_000n, l1Fee: L1_FEE });
    assert.equal(out.planned, 1);
    assert.equal(out.broadcast, 0);
    assert.equal(out.results[0].outcome, "UNPROFITABLE");
    assert.match(out.results[0].reason, /^NET_BELOW_MIN/);
    assert.equal(oracleReads, 1);
    assert.equal(mock.state.sequencerLog.length, 0);
  });

  it("Base: an unreadable or zero oracle answer is refused by the signer (L1_FEE_UNAVAILABLE), never sent unpriced", async () => {
    for (const l1Fee of [null, 0n]) {
      const { out, mock } = await runLiveNoSizing({ actual: 50_000_000_000_000_000n, l1Fee });
      assert.equal(out.results[0].outcome, "L1_FEE_UNAVAILABLE", String(l1Fee));
      assert.equal(mock.state.sequencerLog.length, 0);
    }
  });

  it("Arbitrum 42161 (fee bought as gas): a healthy plan reaches the signer once and broadcasts, with no oracle read", async () => {
    assert.equal(S.l1FeeModelOf(42161), "IN_GAS");
    const { out, mock, oracleReads, estimates } = await runLiveNoSizing({ chainId: 42161, actual: 50_000_000_000_000_000n, l1Fee: L1_FEE });
    assert.equal(out.planned, 1);
    assert.equal(estimates, 1);
    assert.equal(out.broadcast, 1, JSON.stringify(out, big));
    assert.equal(mock.state.sequencerLog.length, 1);
    assert.equal(oracleReads, 0);
  });

  it("a chain the signer has no fee model for (X Layer 196) is refused before the signer", async () => {
    assert.equal(S.l1FeeModelOf(196), null);
    const { out, mock, estimates } = await runLiveNoSizing({ chainId: 196, actual: 50_000_000_000_000_000n, l1Fee: L1_FEE });
    assert.equal(out.planned, 0);
    assert.equal(estimates, 0);
    assert.equal(mock.state.sequencerLog.length, 0);
    assert.match(out.planSkips.at(-1).reason, /^L2_L1_DATA_FEE_UNACCOUNTED/);
  });

  it("a route token missing from the mandatory allowlist is still refused before the signer (Base and Arbitrum)", async () => {
    for (const chainId of [8453, 42161]) {
      const { out, mock, estimates } = await runLiveNoSizing({ chainId, actual: 50_000_000_000_000_000n, l1Fee: L1_FEE, allow: [BASE_WETH] });
      assert.equal(out.planned, 0, String(chainId));
      assert.equal(estimates, 0);
      assert.equal(mock.state.sequencerLog.length, 0);
      assert.match(out.planSkips.at(-1).reason, /^TOKEN_NOT_ALLOWLISTED/);
    }
  });

  it("cost cap: the signer keeps its L1 data fee + worst-case execution cost inside the per-transaction cap", async () => {
    // cap 0.01 ETH (non-mainnet default): a fee the signer carries to >= the cap is refused GAS_CAP, nothing sent
    const { out, mock } = await runLiveNoSizing({ actual: 500_000_000_000_000_000n, l1Fee: 9_000_000_000_000_000n });
    assert.equal(out.broadcast, 0);
    assert.equal(out.results[0].outcome, "GAS_CAP");
    assert.match(out.results[0].reason, /^TX_COST_ABOVE_CAP/);
    assert.equal(mock.state.sequencerLog.length, 0);
    assert.equal(isL2RollupChain(8453), true);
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
    chainId: 1, // a chain-pinned client (as makeFailoverRpc): the scanner's POOL_CHAIN_MISMATCH check adds no read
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
    chainId: 1,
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

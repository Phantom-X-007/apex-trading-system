/**
 * W69 (Lane B) stablecoin_depeg_bot: fixes for the cross-vendor (Gemini) review of PR #761 head fb45835f. Offline:
 * mocked JSON-RPC / Multicall3, no network, nothing signs.
 *
 *   P1-1  dry run with STABLE_DEPEG_EXECUTION_ROUTES_JSON: plans bound to an atomic route are judged by the atomic gate
 *         (dry-run route predicate; `live` stays null) and only gate-accepted plans reach the lender-liquidity reads.
 *   P1-2  a V3 / V4 pool sitting exactly on an initialized tick T with tick == T - 1 quotes oneForZero (the crossing of
 *         T is applied up front) instead of throwing a RangeError for the whole pool; malformed multi-tick input fails
 *         closed with a typed reason.
 *   P2-3  evaluatePsmDexArb's multi-tick leg takes the decimals0 / decimals1 fallback like the price does.
 *   P2-4  fetchClmmPoolOnChain pins every ticks() chunk to the block of slot0 / liquidity (ArbSys on Arbitrum) and fails
 *         closed when that block cannot be read or the pinned read fails.
 *   P2-5  an EVK vault whose asset() reverts is never matched against an empty loan token; a route with an invalid
 *         loan token is vetoed before any RPC read.
 *   plus  the lender source's chain-mismatch veto is reached by a real plan; strict flashUsdMicroToRaw parsing; EIP-55
 *         aware provider check; route.flash.kind is trimmed when binding a UNIV4 lender.
 */
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

import { createMockEvm as createMockEvmAt, tempDir } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { toChecksumAddress } from "../../../keepers_evm/evm_live_signer.mjs";
import { tickToSqrtPriceX96 } from "../../../univ4_fluid_bot/flashloan_optimal_sizer.mjs";
import {
  createDepegProductionSizing, depegRouteLenderForms, parseFlashUsdMicroToRaw, readDepegLenderLiquidity,
} from "../../depeg_lender_liquidity.mjs";
import { depegBindableRoute, depegRouteTokenAddresses, isDryRunAtomicDepegRoute, loadDepegTokenAllowlist } from "../../depeg_live_plans.mjs";
import { main } from "../../depeg_runner.mjs";
import {
  ARBSYS_ADDRESS, evaluateCurveClmmArb, evaluatePsmDexArb, fetchClmmPoolOnChain, getPlanSizingModel, makeClmmLegQuoteWad,
} from "../../psm_depeg_scanner.mjs";
import {
  FN_BALANCE_OF, FN_DECIMALS, FN_FEE, FN_LIQUIDITY, FN_PSM_TIN, FN_PSM_TOUT, FN_SLOT0, MULTICALL3_ADDRESS, USD_MICRO, abiDecode, abiEncode,
  isqrt, selector,
} from "../../rpc_safety.mjs";
import { ampFromA } from "../../stableswap_math.mjs";

const WAD = 10n ** 18n;
const NOW = 1_800_000_000_000;
// W68 round 8 (R7-2b): the mock chain stamps its head from this file's fixed clock, not the wall clock
const createMockEvm = (o = {}) => createMockEvmAt({ now: () => NOW, ...o });
const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const ROUTER = A(0x33);
const VAULT = A(0x31);
const PSM = A(0xb5);
const POOL = A(0xc7);
const USDC = A(0xdc);
const POCKET = A(0xc0);
const AAVE_POOL = A(0xaa);
const AAVE_ATOKEN = A(0xab);
const MORPHO = A(0x30);
const BALANCER = A(0xba);
const USDC_1 = 1_000_000n;
const UST = "0xa693b19d2931d498c5b318df961919bb4aee87a5"; // forbidden on chain 1
const json = (v) => JSON.stringify(v, (_, x) => (typeof x === "bigint" ? String(x) : x));
const MC_IN = [{ array: { tuple: ["address", "bool", "bytes"] } }];
const MC_OUT = [{ array: { tuple: ["bool", "bytes"] } }];

// ---------------------------------------------------------------------------------------------------------------
// P1-1: dry run with routes
// ---------------------------------------------------------------------------------------------------------------
const arbPool = () => ({
  opportunityId: "arbitrum-usds-usdc", routeKind: "PSM_DEX_ARB", chainName: "arbitrum", chainId: 42161, pair: "USDS/USDC",
  protocolStable: "USDS", reserveGem: "USDC", onChain: true,
  psm: { address: PSM, gemAddress: USDC, pocketAddress: POCKET, gemDecimals: 6, mintCapRemainingUsdMicro: "0" },
  dex: { kind: "clmm_1bp", poolAddress: POOL, stableIsToken0: false },
});

const route = (over = {}) => ({
  chainId: 42161, path: "FLASH_STEPS", profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1", flashUsdMicroToRaw: "1",
  flash: { kind: "AAVE", provider: AAVE_POOL, aToken: AAVE_ATOKEN, loanToken: USDC, amount: "FROM_PLAN" },
  flashLenders: { MORPHO: { provider: MORPHO }, BALANCER: { provider: BALANCER } },
  steps: [
    { kind: "uniV3ExactInputSingle", router: ROUTER, tokenIn: USDC, tokenOut: VAULT, fee: 100, recipient: "$EXECUTOR" },
    { kind: "erc4626Redeem", vault: VAULT, asset: USDC, receiver: "$EXECUTOR", owner: "$EXECUTOR" },
  ],
  ...over,
});

/** Multicall3 answers (USDS at 0.9962 USDC, PSM pocket 1.5M, lender balances); counts every lender-liquidity read. */
function onChainCalls({ balances, counters }) {
  const sqrtP = isqrt(((1n << 192n) * 10n ** 12n * 10_000n) / 9_962n);
  const lenderHolders = new Set([AAVE_ATOKEN, MORPHO, BALANCER]);
  return ({ to, data }) => {
    if (to !== MULTICALL3_ADDRESS) return null;
    const [calls] = abiDecode(MC_IN, `0x${data.slice(10)}`);
    const out = calls.map(([target, , cd]) => {
      const sel = cd.slice(0, 10).toLowerCase();
      const t = target.toLowerCase();
      if (sel === FN_PSM_TIN.selector || sel === FN_PSM_TOUT.selector) return [true, abiEncode(["uint256"], [0n])];
      if (sel === FN_BALANCE_OF.selector) {
        const holder = `0x${cd.slice(34, 74)}`.toLowerCase();
        if (holder === POCKET) return [true, abiEncode(["uint256"], [1_500_000n * USDC_1])];
        if (lenderHolders.has(holder)) counters.lenderReads++;
        return Object.hasOwn(balances, holder) ? [true, abiEncode(["uint256"], [balances[holder]])] : [false, "0x"];
      }
      if (sel === selector("FLASHLOAN_PREMIUM_TOTAL()") && t === AAVE_POOL) {
        counters.lenderReads++;
        return [true, abiEncode(["uint128"], [5n])];
      }
      if (sel === FN_SLOT0.selector) return [true, abiEncode(["uint160", "int24", "uint16", "uint16", "uint16", "uint8", "bool"], [sqrtP, 0n, 0n, 0n, 0n, 0n, true])];
      if (sel === FN_LIQUIDITY.selector) return [true, abiEncode(["uint128"], [120_000_000n * 10n ** 12n])];
      if (sel === FN_FEE.selector) return [true, abiEncode(["uint24"], [500n])];
      if (sel === FN_DECIMALS.selector) return [true, abiEncode(["uint8"], [t === USDC ? 6n : 18n])];
      if (sel === selector("token0()")) return [true, abiEncode(["address"], [USDC])];
      if (sel === selector("token1()")) return [true, abiEncode(["address"], [VAULT])];
      return [false, "0x"];
    });
    return { result: abiEncode(MC_OUT, [out]) };
  };
}

async function runDryRunOnce({ rt = route(), allowlist = "route", balances }) {
  const dir = tempDir();
  try {
    const counters = { lenderReads: 0 };
    const mock = createMockEvm({ chainId: 42161, baseFeeWei: 10_000_000n, onCall: onChainCalls({ balances, counters }) });
    const fetchImpl = async (url, init) => mock.fetchImpl(url.replace("arb-scan.live.invalid", "rpc.live.invalid"), init);
    const poolsFile = path.join(dir, "pools.json");
    fs.writeFileSync(poolsFile, JSON.stringify([arbPool()]));
    const env = {
      STABLE_DEPEG_LIVE_ARMED: "0",
      STABLE_DEPEG_ARBITRUM_RPC_URLS: "https://arb-scan.live.invalid/v2/key",
      STABLE_DEPEG_NATIVE_USD: "3000",
      STABLE_DEPEG_POOLS_FILE: poolsFile,
      STABLE_DEPEG_STATE_DIR: path.join(dir, "state"),
      STABLE_DEPEG_EXECUTION_ROUTES_JSON: JSON.stringify({ "arbitrum-usds-usdc": rt }),
    };
    if (allowlist === "route") {
      env.STABLE_DEPEG_TOKEN_ALLOWLIST_JSON = JSON.stringify({ 42161: [...depegRouteTokenAddresses(rt, { executor: A(0xe8e8) })] });
    } else if (allowlist !== null) {
      env.STABLE_DEPEG_TOKEN_ALLOWLIST_JSON = JSON.stringify(allowlist);
    }
    let out = "";
    const code = await main(["--once"], { env, loadDotenv: false, now: () => NOW, fetchImpl, stdout: { write: (s) => { out += s; } } });
    const status = JSON.parse(fs.readFileSync(path.join(dir, "state", "keeper_status.json"), "utf8"));
    return { code, out, status, mock, counters };
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

describe("P1-1: dry run with STABLE_DEPEG_EXECUTION_ROUTES_JSON sizes atomic-route plans and nothing else", () => {
  const balances = { [AAVE_ATOKEN]: 50_000_000n * USDC_1, [MORPHO]: 40_000_000n * USDC_1, [BALANCER]: 100n * USDC_1 };

  it("the reviewer's repro: ARMED=0 + routes JSON, main(['--once']) -> the plan is gated atomically and sized (was sizedCount 0)", async () => {
    const { code, out, status, mock, counters } = await runDryRunOnce({ balances });
    assert.equal(code, 0, out);
    assert.equal(status.liveArmed, false);
    assert.equal(status.dryRunOnly, true);
    assert.equal(Object.hasOwn(status, "liveExecution"), false, "dry run never executes");
    const ev = status.nextgenRedemptionParArb.evaluations.find((e) => e.opportunityId === "arbitrum-usds-usdc");
    assert.equal(ev.gate, "ATOMIC_V3_ROUTE", json(ev));
    assert.equal(ev.accepted, true, json(ev));
    assert.equal(status.flashloanSizing.sizedCount, 1, json(status.flashloanSizing));
    assert.equal(status.flashloanSizing.evaluations[0].lenderId, "MORPHO");
    assert.ok(counters.lenderReads > 0);
    assert.equal(mock.state.sequencerLog.length, 0, "nothing signs or broadcasts in dry run");
  });

  it("a plan the gate rejects (route token not on the allowlist -> solvency gate) never triggers a lender RPC read", async () => {
    const { code, status, counters } = await runDryRunOnce({ balances, allowlist: { 42161: [USDC] } });
    assert.equal(code, 0);
    const ev = status.nextgenRedemptionParArb.evaluations.find((e) => e.opportunityId === "arbitrum-usds-usdc");
    assert.equal(ev.gate, "REDEMPTION_SOLVENCY");
    assert.equal(ev.accepted, false);
    assert.equal(counters.lenderReads, 0, "no balanceOf / premium read for a rejected plan");
    assert.deepEqual(status.flashloanSizing.evaluations, []);
    assert.equal(status.flashloanSizing.sizedCount, 0);
  });

  it("a malformed allowlist keeps every plan on the solvency gate (fail closed, no lender reads)", async () => {
    const { status, counters, out } = await runDryRunOnce({ balances, allowlist: { 42161: ["0xnot-an-address"] } });
    assert.match(out, /token allowlist unreadable/);
    assert.equal(status.nextgenRedemptionParArb.evaluations[0].gate, "REDEMPTION_SOLVENCY");
    assert.equal(counters.lenderReads, 0);
  });

  it("isDryRunAtomicDepegRoute: allowlist enforced when set, forbidden tokens refused without one, non-atomic paths refused", () => {
    const rt = route();
    const allow = loadDepegTokenAllowlist({ STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: JSON.stringify({ 42161: [...depegRouteTokenAddresses(rt, { executor: A(1) })] }) });
    assert.equal(isDryRunAtomicDepegRoute(rt, { tokenAllowlist: allow }), true);
    assert.equal(isDryRunAtomicDepegRoute(rt, { tokenAllowlist: new Map([[42161, new Set([USDC])]]) }), false);
    assert.equal(isDryRunAtomicDepegRoute(rt), true, "no allowlist: route shape + forbidden-address check only");
    const ust = route({ chainId: 1, steps: [{ kind: "uniV3ExactInputSingle", router: ROUTER, tokenIn: USDC, tokenOut: UST, fee: 100, recipient: "$EXECUTOR" }] });
    assert.equal(isDryRunAtomicDepegRoute(ust), false);
    assert.equal(isDryRunAtomicDepegRoute(route({ path: "EOA" })), false);
    assert.equal(isDryRunAtomicDepegRoute(route({ chainId: "0x1" })), false);
    assert.equal(isDryRunAtomicDepegRoute(route({ steps: [{ kind: "raw", target: ROUTER, data: "0x" }] })), false);
  });
});

// ---------------------------------------------------------------------------------------------------------------
// P1-2: boundary slot0 (sqrtPrice exactly on tick T, tick == T - 1)
// ---------------------------------------------------------------------------------------------------------------
describe("P1-2: a pool sitting exactly on an initialized tick quotes both directions", () => {
  const L = 2_000_000_000_000_000n;
  const sqrtAt20 = tickToSqrtPriceX96(20n);
  const boundary = (over = {}) => ({
    sqrtPriceX96: sqrtAt20, liquidity: L, tick: 19n, spacing: 1n, lowTick: -45n, highTick: 83n,
    ticks: [{ tick: 20n, liquidityGross: L, liquidityNet: L / 2n }, { tick: 10n, liquidityGross: L, liquidityNet: L - L / 20n }], ...over,
  });
  const leg = (multiTick, zeroForOne) => makeClmmLegQuoteWad({ multiTick, price0In1Wad: WAD, activeLiquidityWad: L * 10n ** 12n, feePips: 100n, zeroForOne, decimalsIn: 6, decimalsOut: 6 });

  it("the reviewer's repro through evaluateCurveClmmArb no longer throws (was RangeError -> EVAL_ERROR)", () => {
    const opp = {
      opportunityId: "eth-boundary", routeKind: "CURVE_CLMM_ARB", chainName: "ethereum", chainId: 1, pair: "USDC/USDT", tokenA: "USDC", tokenB: "USDT",
      timestampMs: NOW - 1000, minFlashUsdMicro: 10_000n * USDC_1, maxFlashUsdMicro: 5_000_000n * USDC_1, gasCostUsdMicro: 5n * USDC_1,
      curve: { xp: [50_000_000n * WAD, 50_000_000n * WAD], amp: ampFromA(1500n), fee1e10: 1_000_000n, offpegFeeMultiplier: 0n },
      clmm: { sqrtPriceX96: sqrtAt20, decimalsA: 6, decimalsB: 6, activeLiquidityWad: L * 10n ** 12n, feePips: 100n, multiTick: boundary() },
    };
    const ev = evaluateCurveClmmArb(opp, {}, NOW);
    assert.notEqual(ev.status, "ERROR", json(ev));
    assert.ok(["ACTIONABLE", "SKIPPED"].includes(ev.status), json(ev));
  });

  it("oneForZero from (sqrt(T), tick T-1, L_below) equals the canonical (sqrt(T), tick T, L_below + net(T)) state exactly", () => {
    const fromBoundary = leg(boundary(), false);
    const canonical = leg(boundary({ tick: 20n, liquidity: L + L / 2n, ticks: [{ tick: 10n, liquidityGross: L, liquidityNet: L - L / 20n }] }), false);
    for (const usd of [1n, 1_000n, 250_000n, 1_000_000n, 3_000_000n]) {
      const wad = usd * WAD;
      assert.equal(fromBoundary(wad), canonical(wad), `${usd}`);
    }
    assert.ok(fromBoundary(1_000n * WAD) > 0n);
    // zeroForOne from the boundary state does not re-cross T (already crossed) and still crosses tick 10
    const down = leg(boundary(), true);
    assert.ok(down(100_000n * WAD) > 0n);
  });

  it("a boundary crossing that drives liquidity below 0 or past u128 refuses the pool with a typed reason", () => {
    assert.throws(() => leg(boundary({ ticks: [{ tick: 20n, liquidityGross: L, liquidityNet: -3n * L }] }), false), { code: "CLMM_MULTI_TICK_INVALID" });
    assert.throws(() => leg(boundary({ ticks: [{ tick: 20n, liquidityGross: L, liquidityNet: 1n << 128n }] }), false), { code: "CLMM_MULTI_TICK_INVALID" });
  });

  it("malformed multi-tick input fails closed with CLMM_MULTI_TICK_INVALID instead of a RangeError", () => {
    for (const bad of [{ sqrtPriceX96: 0n }, { ticks: [{ tick: 30n, liquidityGross: 1n, liquidityNet: 1n << 200n }] }, { liquidity: -1n }, { highTick: 900_000n }]) {
      assert.throws(() => leg(boundary(bad), false), (e) => e?.code === "CLMM_MULTI_TICK_INVALID" && !(e instanceof RangeError), json(bad));
    }
  });
});

// ---------------------------------------------------------------------------------------------------------------
// P2-3: PSM multi-tick leg decimals fallback
// ---------------------------------------------------------------------------------------------------------------
describe("P2-3: evaluatePsmDexArb's multi-tick leg resolves decimals0 / decimals1 like the price", () => {
  // USDS (18) is token0, USDC (6) is token1; USDS at ~0.992 USDC: tick -276404 (price0In1 raw = 0.992e-12)
  const T = -276_404n;
  const opp = (dexDecimals) => ({
    opportunityId: "eth-usds-usdc-mt", routeKind: "PSM_DEX_ARB", chainName: "ethereum", chainId: 1, pair: "USDS/USDC",
    protocolStable: "USDS", reserveGem: "USDC", timestampMs: NOW - 500, minFlashUsdMicro: 5_000n * USD_MICRO, maxFlashUsdMicro: 2_000_000n * USD_MICRO,
    psm: { protocol: "SKY_LITE_PSM", tinBps: 0n, toutBps: 0n, reserveAvailableUsdMicro: 5_000_000n * USD_MICRO, redeemCapRemainingUsdMicro: 5_000_000n * USD_MICRO, mintCapRemainingUsdMicro: 5_000_000n * USD_MICRO, frozen: false },
    dex: {
      kind: "clmm_1bp", stableIsToken0: true, sqrtPriceX96: tickToSqrtPriceX96(T), activeLiquidityWad: 20_000_000n * WAD, feePips: 100n, ...dexDecimals,
      multiTick: { sqrtPriceX96: tickToSqrtPriceX96(T), liquidity: 10n ** 19n, tick: T, spacing: 1n, lowTick: T - 128n, highTick: T + 128n, ticks: [] },
    },
  });

  it("decimals0 / decimals1 evaluates (was INVALID_INPUT) and matches decimalsStable / decimalsGem exactly", () => {
    const viaPair = evaluatePsmDexArb(opp({ decimals0: 18, decimals1: 6 }), {}, NOW);
    const viaNamed = evaluatePsmDexArb(opp({ decimalsStable: 18, decimalsGem: 6 }), {}, NOW);
    assert.notEqual(viaPair.status, "ERROR");
    assert.equal(json(viaPair), json(viaNamed));
    assert.equal(viaPair.status, "ACTIONABLE", json(viaPair));
    assert.equal(viaPair.plan.clmmQuoteModel, "MULTI_TICK");
    assert.equal(viaPair.plan.direction, "REDEEM_VIA_PSM");
  });
});

// ---------------------------------------------------------------------------------------------------------------
// P2-4: tick window pinned to slot0's block
// ---------------------------------------------------------------------------------------------------------------
describe("P2-4: fetchClmmPoolOnChain reads the tick window at the block of slot0 / liquidity", () => {
  const CLMM = A(0x2000);
  const FN_SPACING = selector("tickSpacing()");
  const FN_TICKS = selector("ticks(int24)");
  const MC_BLOCK = selector("getBlockNumber()");
  const ARB_BLOCK = selector("arbBlockNumber()");
  const mockRpc = ({ mcBlock = 0x1234n, arbBlock = 0x5678n, blockOk = true, failPinned = false } = {}) => {
    const log = [];
    return {
      log,
      async call(method, params) {
        assert.equal(method, "eth_call");
        const tag = params[1];
        const [rows] = abiDecode(MC_IN, `0x${params[0].data.slice(10)}`);
        log.push({ tag, sels: rows.map(([t, , d]) => `${t.toLowerCase()}:${d.slice(0, 10)}`) });
        if (failPinned && tag !== "latest") throw new Error("missing trie node");
        return abiEncode(MC_OUT, [rows.map(([t, , d]) => {
          const s = d.slice(0, 10);
          const target = t.toLowerCase();
          if (target === MULTICALL3_ADDRESS && s === MC_BLOCK) return blockOk ? [true, abiEncode(["uint256"], [mcBlock])] : [false, "0x"];
          if (target === ARBSYS_ADDRESS && s === ARB_BLOCK) return blockOk ? [true, abiEncode(["uint256"], [arbBlock])] : [false, "0x"];
          if (target !== CLMM) return [false, "0x"];
          if (s === FN_SLOT0.selector) return [true, abiEncode(["uint160", "int24", "uint16", "uint16", "uint16", "uint8", "bool"], [tickToSqrtPriceX96(0n), 0n, 0n, 0n, 0n, 0n, true])];
          if (s === FN_LIQUIDITY.selector) return [true, abiEncode(["uint128"], [10n ** 15n])];
          if (s === FN_FEE.selector) return [true, abiEncode(["uint24"], [100n])];
          if (s === FN_SPACING) return [true, abiEncode(["int24"], [1n])];
          if (s === FN_TICKS) {
            // only answers at the pinned block: a "latest" tick read is a torn cross-block read
            if (tag === "latest") return [false, "0x"];
            return [true, abiEncode(["uint128", "int128"], [10n ** 12n, 10n ** 11n])];
          }
          return [false, "0x"];
        })]);
      },
    };
  };
  const pool = { poolAddress: CLMM, decimals0: 6, decimals1: 6, tickWindow: 4 };

  it("Ethereum: round trip 1 reads Multicall3.getBlockNumber(); every ticks() read is at that block", async () => {
    const rpc = mockRpc();
    const res = await fetchClmmPoolOnChain(rpc, pool, { chainId: 1 });
    assert.ok(res.multiTick, json(res));
    assert.equal(res.multiTick.blockNumber, 0x1234n);
    assert.equal(rpc.log[0].tag, "latest");
    assert.ok(rpc.log[0].sels.includes(`${MULTICALL3_ADDRESS}:${MC_BLOCK}`));
    const tickCalls = rpc.log.filter((c) => c.sels.some((x) => x.endsWith(FN_TICKS)));
    assert.ok(tickCalls.length > 0);
    assert.ok(tickCalls.every((c) => c.tag === "0x1234"), json(rpc.log));
    assert.equal(res.multiTick.ticks.length, 9);
  });

  it("Arbitrum: the pinned block comes from ArbSys.arbBlockNumber() (Multicall3's block.number is L1 there)", async () => {
    const rpc = mockRpc();
    const res = await fetchClmmPoolOnChain(rpc, pool, { chainId: 42161 });
    assert.equal(res.multiTick.blockNumber, 0x5678n);
    assert.ok(rpc.log[0].sels.includes(`${ARBSYS_ADDRESS}:${ARB_BLOCK}`));
    assert.ok(rpc.log.filter((c) => c.sels.some((x) => x.endsWith(FN_TICKS))).every((c) => c.tag === "0x5678"));
  });

  it("an unreadable block number refuses the pool before any ticks() read", async () => {
    const rpc = mockRpc({ blockOk: false });
    await assert.rejects(fetchClmmPoolOnChain(rpc, pool, { chainId: 1 }), { code: "RPC_POOL_READ_FAILED" });
    assert.equal(rpc.log.filter((c) => c.sels.some((x) => x.endsWith(FN_TICKS))).length, 0);
  });

  it("a failed pinned read refuses the pool and never retries at latest", async () => {
    const rpc = mockRpc({ failPinned: true });
    await assert.rejects(fetchClmmPoolOnChain(rpc, pool, { chainId: 1 }), { code: "RPC_POOL_READ_FAILED" });
    assert.equal(rpc.log.filter((c) => c.tag === "latest" && c.sels.some((x) => x.endsWith(FN_TICKS))).length, 0);
  });

  it("multiTick: false keeps the single round trip without a block read", async () => {
    const rpc = mockRpc();
    const res = await fetchClmmPoolOnChain(rpc, { ...pool, multiTick: false }, { chainId: 1 });
    assert.equal(res.multiTick ?? null, null);
    assert.equal(rpc.log.length, 1);
    assert.equal(rpc.log[0].sels.some((x) => x.endsWith(MC_BLOCK)), false);
  });
});

// ---------------------------------------------------------------------------------------------------------------
// P2-5 + follow-ups: lender source input validation
// ---------------------------------------------------------------------------------------------------------------
const realPlan = () => {
  const L = 2_000_000_000_000_000n;
  const sqrtP = tickToSqrtPriceX96(20n);
  const ev = evaluateCurveClmmArb({
    opportunityId: "eth-mt", routeKind: "CURVE_CLMM_ARB", chainName: "ethereum", chainId: 1, pair: "USDC/USDT", tokenA: "USDC", tokenB: "USDT",
    timestampMs: NOW - 1000, minFlashUsdMicro: 10_000n * USDC_1, maxFlashUsdMicro: 5_000_000n * USDC_1, gasCostUsdMicro: 5n * USDC_1,
    curve: { xp: [50_000_000n * WAD, 50_000_000n * WAD], amp: ampFromA(1500n), fee1e10: 1_000_000n, offpegFeeMultiplier: 0n },
    clmm: {
      sqrtPriceX96: sqrtP, decimalsA: 6, decimalsB: 6, activeLiquidityWad: L * 10n ** 12n, feePips: 100n,
      multiTick: { sqrtPriceX96: sqrtP, liquidity: L, tick: 20n, spacing: 1n, lowTick: -44n, highTick: 84n, ticks: [{ tick: 10n, liquidityGross: L, liquidityNet: L - L / 20n }] },
    },
  }, {}, NOW);
  assert.equal(ev.status, "ACTIONABLE", json(ev));
  assert.ok(getPlanSizingModel(ev.plan));
  return ev.plan;
};
const ethRoute = (over = {}) => route({ chainId: 1, ...over });

describe("P2-5: EVK asset() and the loan token are both real addresses", () => {
  const EULER = A(0xe1);
  const rpcWith = (assetOk) => ({
    chainId: 1,
    async call(_m, params) {
      const [calls] = abiDecode(MC_IN, `0x${params[0].data.slice(10)}`);
      return abiEncode(MC_OUT, [calls.map(([, , cd]) => {
        const sel = cd.slice(0, 10);
        if (sel === selector("cash()")) return [true, abiEncode(["uint256"], [9_000_000n])];
        if (sel === selector("asset()")) return assetOk ? [true, abiEncode(["address"], [USDC])] : [false, "0x"];
        return [false, "0x"];
      })]);
    },
  });
  const forms = new Map([["EULER", { provider: EULER }]]);

  it("the reviewer's repro: asset() reverts and loanToken is '' -> EULER is skipped (was accepted with cash())", async () => {
    const res = await readDepegLenderLiquidity(rpcWith(false), { forms, loanToken: "", chainId: 1 });
    assert.deepEqual(res.lenders, []);
    assert.deepEqual(res.skipped, [{ lenderId: "EULER", reason: "LENDER_LIQUIDITY_UNREADABLE" }]);
  });

  it("asset() reverting refuses EULER for a real loan token too; a matching asset() is accepted", async () => {
    assert.deepEqual((await readDepegLenderLiquidity(rpcWith(false), { forms, loanToken: USDC, chainId: 1 })).lenders, []);
    const ok = await readDepegLenderLiquidity(rpcWith(true), { forms, loanToken: USDC, chainId: 1 });
    assert.deepEqual(ok.lenders.map((l) => [l.id, l.capacity]), [["EULER", 9_000_000n]]);
  });

  it("the sizing source vetoes a route whose flash.loanToken is not an address before any RPC call", async () => {
    let calls = 0;
    const rpc = { chainId: 1, call: async () => { calls++; throw new Error("unreachable"); } };
    const plan = realPlan();
    for (const loanToken of ["", "0x", null, A(0), "USDC", 42]) {
      const src = createDepegProductionSizing({
        routes: new Map([["eth-mt", ethRoute({ flash: { kind: "MORPHO", provider: MORPHO, loanToken, amount: "FROM_PLAN" } })]]),
        rpcByChain: new Map([["ethereum", rpc]]), nativeUsdFor: () => 3_000n * USDC_1,
      });
      const out = await src({ plans: [plan] });
      assert.equal(out.byOpportunity["eth-mt"].vetoReason, "LOAN_TOKEN_INVALID", String(loanToken));
    }
    assert.equal(calls, 0);
  });
});

describe("follow-ups: chain-mismatch veto on a real plan, strict scale, EIP-55 providers, trimmed UNIV4 kind", () => {
  it("a real plan whose RPC answers another chain is vetoed LENDER_RPC_CHAIN_MISMATCH, never cached, no lender read", async () => {
    const methods = [];
    const rpc = { call: async (m) => { methods.push(m); if (m === "eth_chainId") return "0x2105"; throw new Error("no lender read expected"); } };
    const src = createDepegProductionSizing({
      routes: new Map([["eth-mt", ethRoute()]]), rpcByChain: new Map([["ethereum", rpc]]), nativeUsdFor: () => 3_000n * USDC_1,
    });
    const plan = realPlan();
    assert.equal((await src({ plans: [plan] })).byOpportunity["eth-mt"].vetoReason, "LENDER_RPC_CHAIN_MISMATCH");
    assert.equal((await src({ plans: [plan] })).byOpportunity["eth-mt"].vetoReason, "LENDER_RPC_CHAIN_MISMATCH");
    assert.deepEqual(methods, ["eth_chainId", "eth_chainId"], "a mismatch is asked again next cycle; no eth_call");
  });

  it("parseFlashUsdMicroToRaw refuses everything BigInt() would coerce", () => {
    for (const ok of [[1n, 1n], [1, 1n], ["1", 1n], ["1000000000000", 10n ** 12n]]) assert.equal(parseFlashUsdMicroToRaw(ok[0]), ok[1]);
    for (const bad of ["", "   ", " 1 ", "0x10", "1e3", "01", "0", "-1", 0, -1, 1.5, 0n, -1n, true, null, undefined, [1], {}]) {
      assert.equal(parseFlashUsdMicroToRaw(bad), null, json(bad));
    }
  });

  it("a FROM_PLAN route with a coercible but non-canonical scale is vetoed LOAN_TOKEN_DECIMALS_UNKNOWN (was sized)", async () => {
    const rpc = { chainId: 1, call: async () => { throw new Error("unreachable"); } };
    for (const scale of [" 1 ", "0x1", true]) {
      const src = createDepegProductionSizing({
        routes: new Map([["eth-mt", ethRoute({ flashUsdMicroToRaw: scale })]]), rpcByChain: new Map([["ethereum", rpc]]), nativeUsdFor: () => 3_000n * USDC_1,
      });
      assert.equal((await src({ plans: [realPlan()] })).byOpportunity["eth-mt"].vetoReason, "LOAN_TOKEN_DECIMALS_UNKNOWN", json(scale));
    }
  });

  it("provider / aToken: EIP-55 mixed case accepted, a bad checksum refused", () => {
    const good = toChecksumAddress("0x52aa899454998be5b000ad077a46bbe360f4e497");
    const bad = good.replace(/[a-f]/, (c) => c.toUpperCase());
    assert.notEqual(good, good.toLowerCase());
    const forms = depegRouteLenderForms(route({ flashLenders: { MORPHO: { provider: good }, BALANCER: { provider: bad } } }));
    assert.equal(forms.forms.get("MORPHO").provider, good.toLowerCase());
    assert.equal(forms.forms.has("BALANCER"), false);
    assert.ok(forms.refused.some((r) => r.lenderId === "BALANCER" && r.reason === "LENDER_PROVIDER_INVALID"));
  });

  it("depegBindableRoute trims route.flash.kind: ' univ4 ' binds as executeUniV4Unlock", () => {
    const rt = route({ flash: { kind: " univ4 ", provider: A(0x44), loanToken: USDC, amount: "FROM_PLAN" } });
    const bound = depegBindableRoute(rt, 5n);
    assert.equal(bound.path, "UNIV4_UNLOCK");
    assert.equal(bound.steps[0].kind, "v4Take");
    assert.equal(bound.steps.at(-1).amountIn, 5n);
  });
});

// W68 live-depth sizing for the rebase arb: the route is sized numerically against an exact quote of the pool read
// on-chain at the witnessed head (V3 ticks pinned to that block), bounded by the vault's capacity, the lender's
// liquidity and the owner's maxFlashLoanUsd; the static config is used only when a read is unavailable, and says so.
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { quoteEvmV3V4ExactTwin } from "../../../univ4_fluid_bot/univ4_fluid_runner.mjs";
import { evaluateRebaseArb, rebaseArbConfigFromEnv, sampleRebaseArbInputs, scanRebaseArb, sqrtPriceX96FromRateWad } from "../../rebase_arb_scanner.mjs";
import {
  FN_BALANCE_OF, FN_MAX_DEPOSIT, FN_POOL_FEE, FN_POOL_LIQUIDITY, FN_POOL_TICK_SPACING, FN_POOL_TICKS,
  quoteV3ExactIn, sizeRebaseRouteExact, sqrtPriceAtTick,
} from "../../rebase_live_depth.mjs";
import { buildOracleRebaseLivePlans } from "../../oracle_rebase_live_plans.mjs";
import { scanPendleArb, pendleArbConfigFromEnv } from "../../pendle_arb_scanner.mjs";
import {
  FN_AGGREGATE3, FN_GET_RATE, FN_GET_POOLED_ETH_BY_SHARES, FN_MC_GET_BLOCK_NUMBER, FN_MC_GET_BLOCK_TIMESTAMP, FN_SLOT0,
  MULTICALL3_ADDRESS, USD_MICRO, abiDecode, abiEncode, createHeadLiveness,
} from "../../rpc_safety.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const NOW_S = 1_800_000_000n;
const NOW_MS = Number(NOW_S * 1_000n);
const E18 = 10n ** 18n;
const VAULT = A(0x2222), POOL = A(0x3333), WETH = A(0x4444), LENDER = A(0x5555);
const PREV = 1_184_000_000_000_000_000n;
const NEW = 1_185_657_600_000_000_000n; // the sample wstETH fixture: +14 bp rebase vs a pool still at 1.184
const SP = sqrtPriceX96FromRateWad(PREV);
let TICK = 1_680n;
while (sqrtPriceAtTick(TICK + 1n) <= SP) TICK += 1n;
const ETH_USD = 3_000n;
/** V3 liquidity whose virtual WETH reserve (L·√P) is `depthUsd` at $3000: the depth D of the closed formula. */
const liquidityFor = (depthUsd) => ((depthUsd * E18) / ETH_USD) * (1n << 96n) / SP;
const ok = (types, vals) => [true, abiEncode(types, vals)];

/**
 * Mock read RPC (chain 1, Multicall3 head fast path). `pool(blockTag)` answers the pool reads; `rpc.log` records every
 * eth_call's block tag. `fail` names reads that revert.
 */
function mockRpc({ depthUsd = 85_000_000n, lenderWeth = 100_000n, bufferWeth = 500n, maxDeposit = 0n, initTicks = new Map(), fail = new Set(), pinnedSqrt = SP, rate = NEW } = {}) {
  const L = liquidityFor(depthUsd);
  const log = [];
  return {
    log,
    verifiedChainId: 1,
    async call(method, params) {
      if (method === "eth_chainId") return "0x1";
      assert.equal(method, "eth_call");
      const tag = params[1];
      log.push(tag);
      const [calls] = abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
      return abiEncode(FN_AGGREGATE3.outTypes, [calls.map(([target, , callData]) => {
        const sel = callData.slice(0, 10);
        const args = `0x${callData.slice(10)}`;
        if (target === MULTICALL3_ADDRESS) {
          return sel === FN_MC_GET_BLOCK_NUMBER.selector ? ok(["uint256"], [100n]) : ok(["uint256"], [NOW_S]);
        }
        if (target === VAULT && sel === FN_GET_POOLED_ETH_BY_SHARES.selector) return ok(["uint256"], [rate]);
        if (target === VAULT && sel === FN_MAX_DEPOSIT.selector) return fail.has("maxDeposit") ? [false, "0x"] : ok(["uint256"], [maxDeposit]);
        if (target === POOL && sel === FN_SLOT0.selector) return ok(FN_SLOT0.outTypes, [tag === "latest" ? SP : pinnedSqrt, TICK, 0n, 0n, 0n, 0n, true]);
        if (target === POOL && sel === FN_POOL_LIQUIDITY.selector) return ok(["uint128"], [L]);
        if (target === POOL && sel === FN_POOL_FEE.selector) return ok(["uint24"], [100n]);
        if (target === POOL && sel === FN_POOL_TICK_SPACING.selector) return ok(["int24"], [1n]);
        if (target === POOL && sel === FN_POOL_TICKS.selector) {
          if (fail.has("ticks")) return [false, "0x"];
          const [t] = abiDecode(["int24"], args);
          const net = initTicks.get(t) ?? 0n;
          return ok(FN_POOL_TICKS.outTypes, [net < 0n ? -net : net, net, 0n, 0n, 0n, 0n, 0n, net !== 0n]);
        }
        if (target === WETH && sel === FN_BALANCE_OF.selector) {
          const [who] = abiDecode(["address"], args);
          if (who === LENDER) return fail.has("lender") ? [false, "0x"] : ok(["uint256"], [lenderWeth * E18]);
          if (who === VAULT) return ok(["uint256"], [bufferWeth * E18]);
        }
        return [false, "0x"];
      })]);
    },
  };
}

function warm() {
  const tracker = createHeadLiveness({ monoMs: () => 1_000 });
  return { admit: (head, o) => tracker.admit(head, { ...o, witnesses: [...(o.witnesses ?? []), { timeS: NOW_S, heldMs: 0n }] }) };
}

const row = (over = {}) => ({
  opportunityId: "wsteth", vaultSymbol: "wstETH", assetSymbol: "WETH", vaultProtocol: "lido_wsteth", rateMethod: "getPooledEthByShares",
  vaultAddress: VAULT, poolAddress: POOL, poolKind: "v3_slot0", token0Decimals: 18, token1Decimals: 18, vaultIsToken0: true,
  maxFlashLoanUsd: "2000000", gasCostUsd: "12", dexSwapFeeBps: 1,
  assetAddress: WETH, assetPriceUsd: "3000", flashLiquidityHolder: LENDER,
  ...over,
});

async function scan(rows, rpcOpts = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-depth-"));
  try {
    const file = path.join(dir, "vaults.json");
    fs.writeFileSync(file, JSON.stringify(rows));
    const rpc = mockRpc(rpcOpts);
    // the rate history is seeded just below the read rate, so the scan sees a (positive) rebase this block
    const prev = (rpcOpts.rate ?? NEW) < PREV ? (rpcOpts.rate ?? NEW) - 10n ** 15n : PREV;
    const rateHistory = new Map(rows.map((r) => [r.opportunityId, { rateWad: prev, lastJumpBlock: 99n, lastJumpPrevRateWad: prev }]));
    const out = await scanRebaseArb({ cfg: rebaseArbConfigFromEnv({ REBASE_ARB_VAULTS_FILE: file }), rpc, nowMs: NOW_MS, rateHistory, headLiveness: warm(), tickCache: new Map() });
    return { out, rpc };
  }
  finally { fs.rmSync(dir, { recursive: true, force: true }); }
}
const usd = (micro) => Number(micro) / 1e6;

describe("W68 live-depth sizing (rebase arb)", () => {
  it("wstETH fixture, on-chain depth $85M: sizes to ~$55k numerically and plans; the static $10M default skipped it", async () => {
    const { out, rpc } = await scan([row()]);
    assert.equal(out.status, "OK");
    const r = out.results[0];
    assert.deepEqual([r.skipReason, r.sizing, r.sizingBinding], [null, "live_onchain", "interior"]);
    assert.ok(Math.abs(usd(r.optimalFlashLoanUsdMicro) - 55_250) < 100, `size ${usd(r.optimalFlashLoanUsdMicro)}`);
    assert.ok(Math.abs(usd(r.netProfitUsdMicro) - 23.91) < 0.1, `net ${usd(r.netProfitUsdMicro)}`);
    assert.equal(r.liveDepthEvidence.blockNumber, 100n);
    assert.equal(out.plans.length, 1);
    assert.deepEqual([out.plans[0].sizing, out.plans[0].flashAssetAddress], ["live_onchain", WETH]);
    assert.equal(out.plans[0].optimalFlashLoanRaw, r.optimalFlashLoanRaw);
    // the tick reads were pinned to the witnessed head block (0x64), never "latest"
    assert.deepEqual(rpc.log, ["latest", "0x64"]);

    const staticTen = (await scan([row({ assetAddress: undefined, dexPoolLiquidityUsd: "10000000", vaultInstantCapacityUsd: "1500000" })])).out.results[0];
    assert.deepEqual([staticTen.sizing, staticTen.sizingFallbackReason, staticTen.skipReason], ["static_fallback", "LIVE_DEPTH_UNCONFIGURED", "NON_POSITIVE_NET_PROFIT"]);
  });

  it("on-chain depth $10M: the exact optimum is smaller and below gas, so the row skips; $42.5M sizes ~$27.6k", async () => {
    const ten = (await scan([row()], { depthUsd: 10_000_000n })).out;
    assert.deepEqual([ten.results[0].skipReason, ten.results[0].sizing, ten.plans.length], ["NON_POSITIVE_NET_PROFIT", "live_onchain", 0]);
    const half = (await scan([row()], { depthUsd: 42_500_000n })).out.results[0];
    assert.equal(half.skipReason, null);
    assert.ok(Math.abs(usd(half.optimalFlashLoanUsdMicro) - 27_625) < 100);
    assert.ok(Math.abs(usd(half.netProfitUsdMicro) - 5.95) < 0.1);
  });

  it("the vault's redeem buffer binds: borrow stops where the redeemed assets reach the on-chain buffer", async () => {
    const r = (await scan([row()], { bufferWeth: 10n })).out.results[0];
    assert.deepEqual([r.skipReason, r.sizingBinding, r.bufferCapped], [null, "vault_capacity", true]);
    assert.ok(r.bufferConsumedUsdMicro <= 30_000n * USD_MICRO);
    assert.ok(usd(r.optimalFlashLoanUsdMicro) > 29_900 && usd(r.optimalFlashLoanUsdMicro) < 30_000);
    assert.equal(r.zeroExcessRevertGuaranteed, true);
  });

  it("the flash lender's liquidity binds", async () => {
    const r = (await scan([row()], { lenderWeth: 5n })).out.results[0];
    assert.deepEqual([r.skipReason, r.sizingBinding], [null, "lender_liquidity"]);
    assert.ok(r.optimalFlashLoanRaw <= 5n * E18 && 5n * E18 - r.optimalFlashLoanRaw <= 5n * E18 / 1_000_000n);
  });

  it("the owner's maxFlashLoanUsd binds and its default is unchanged ($500k)", async () => {
    const r = (await scan([row({ maxFlashLoanUsd: "20000" })])).out.results[0];
    assert.deepEqual([r.skipReason, r.sizingBinding], [null, "max_flash_loan"]);
    assert.ok(r.optimalFlashLoanUsdMicro <= 20_000n * USD_MICRO);
    const dflt = (await scan([row({ maxFlashLoanUsd: undefined })], { depthUsd: 2_000_000_000n })).out.results[0];
    assert.equal(dflt.sizingBinding, "max_flash_loan");
    assert.ok(dflt.optimalFlashLoanUsdMicro <= 500_000n * USD_MICRO);
  });

  it("an initialized tick that pulls liquidity inside the read range shrinks the size; the read range itself binds", async () => {
    const thin = new Map([[TICK + 3n, -(liquidityFor(85_000_000n) * 9n) / 10n]]);
    const r = (await scan([row()], { initTicks: thin })).out.results[0];
    assert.ok(r.optimalFlashLoanUsdMicro < 30_000n * USD_MICRO, `size ${usd(r.optimalFlashLoanUsdMicro)}`);
    const range = (await scan([row({ tickScanCount: 2 })])).out.results[0];
    assert.equal(range.sizingBinding, "pool_range");
  });

  it("static fallback only when a read is unavailable, marked; a pool that moved between the reads refuses the row", async () => {
    const lender = (await scan([row()], { fail: new Set(["lender"]) })).out.results[0];
    assert.deepEqual([lender.sizing, lender.sizingFallbackReason], ["static_fallback", "LIVE_DEPTH_READ_FAILED"]);
    const ticks = (await scan([row()], { fail: new Set(["ticks"]) })).out.results[0];
    assert.deepEqual([ticks.sizing, ticks.sizingFallbackReason], ["static_fallback", "LIVE_DEPTH_READ_FAILED"]);
    // a deposit-direction route on a vault without maxDeposit (wstETH): the capacity read is unavailable
    const dep = (await scan([row()], { rate: 1_182_000_000_000_000_000n, fail: new Set(["maxDeposit"]) })).out.results[0];
    assert.deepEqual([dep.direction, dep.sizing, dep.sizingFallbackReason], ["DEPOSIT_VAULT_SELL_DEX", "static_fallback", "LIVE_DEPTH_READ_FAILED"]);
    const moved = (await scan([row()], { pinnedSqrt: SP + 1n })).out;
    assert.deepEqual([moved.results[0].skipReason, moved.plans.length], ["LIVE_DEPTH_STATE_MISMATCH", 0]);
  });

  it("deposit direction sizes against maxDeposit", async () => {
    const r = (await scan([row()], { rate: 1_182_000_000_000_000_000n, maxDeposit: 4n * E18 })).out.results[0];
    assert.deepEqual([r.skipReason, r.direction, r.sizing, r.sizingBinding], [null, "DEPOSIT_VAULT_SELL_DEX", "live_onchain", "vault_capacity"]);
    assert.ok(r.optimalFlashLoanRaw <= 4n * E18 && 4n * E18 - r.optimalFlashLoanRaw <= 4n * E18 / 1_000_000n);
  });

  it("the copied V3 quoter is bit-exact with the univ4 twin inside the read range", () => {
    for (const [depth, zeroForOne] of [[85_000_000n, false], [5_000_000n, true], [400_000_000n, false]]) {
      const L = liquidityFor(depth);
      const bs = Array.from({ length: 64 }, (_, k) => (zeroForOne ? TICK - BigInt(k) : TICK + BigInt(k) + 1n));
      const ticks = bs.map((b, k) => [sqrtPriceAtTick(b), k === 5 ? (zeroForOne ? L / 3n : -(L / 3n)) : 0n]);
      const limitX96 = sqrtPriceAtTick(zeroForOne ? TICK - 64n : TICK + 65n);
      for (const amt of [1n, 10n ** 15n, 3n * E18, 41n * E18]) {
        const mine = quoteV3ExactIn(amt, { sqrtPriceX96: SP, liquidity: L, zeroForOne, feePpm: 100n, ticks, limitX96 });
        const twin = quoteEvmV3V4ExactTwin(amt, { sqrtPriceX96: SP, liquidity: L, zeroForOne, feePpm: 100n, sqrtPriceLimitX96: limitX96, ticks });
        assert.equal(mine, twin.exhausted ? null : twin.amount_out, `${depth} ${zeroForOne} ${amt}`);
      }
    }
  });

  it("sizeRebaseRouteExact: zero capacity sizes zero with the binding named", () => {
    const quote = (x) => x;
    const sc = { vaultScale: E18, assetScale: E18 };
    assert.deepEqual(sizeRebaseRouteExact({ buyDexRedeem: true, newRateWad: NEW, ...sc, vaultFeeBps: 0n, flashFeeBps: 0n, quote, vaultCapRaw: 0n, lenderRaw: E18, maxFlashRaw: E18 }), { amountRaw: 0n, profitRaw: 0n, drawRaw: 0n, binding: "vault_capacity" });
    assert.equal(sizeRebaseRouteExact({ buyDexRedeem: true, newRateWad: NEW, ...sc, vaultFeeBps: 0n, flashFeeBps: 0n, quote, vaultCapRaw: E18, lenderRaw: 0n, maxFlashRaw: E18 }).binding, "lender_liquidity");
  });

  it("healthy offline fixtures are unchanged and say they are statically sized; Pendle says why", async () => {
    const rs = sampleRebaseArbInputs(NOW_MS).map((i) => evaluateRebaseArb(i, {}));
    assert.deepEqual(rs.map((r) => [r.opportunityId, r.executable, r.sizing]), [
      ["rebase-eth-wsteth-daily-01", true, "static_fallback"], ["rebase-base-susds-drip-02", true, "static_fallback"],
      ["rebase-hyperevm-khype-03", true, "static_fallback"], ["rebase-eth-susde-vesting-04", false, "static_fallback"],
    ]);
    assert.ok(Math.abs(usd(rs[0].optimalFlashLoanUsdMicro) - 55_250) < 100, "the sample's $85M static depth is what the live read now finds");
    const pen = await scanPendleArb({ cfg: pendleArbConfigFromEnv({}), sample: true, nowMs: NOW_MS });
    assert.ok(pen.results.length > 0 && pen.results.every((r) => r.sizing === "static_fallback" && r.sizingFallbackReason === "NO_EXACT_PENDLE_QUOTER"));
    assert.ok(pen.plans.every((p) => p.sizing === "static_fallback"));
  });

  it("live plans bind the exact raw borrow, only in the token it was sized in", () => {
    const MAINNET_WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2";
    const plan = { opportunityId: "wsteth", chainId: 1, sizing: "live_onchain", optimalFlashLoanRaw: 18n * E18, optimalFlashLoanUsdMicro: 55_000n * USD_MICRO, flashAssetAddress: MAINNET_WETH, grossProfitUsdMicro: 70n * USD_MICRO };
    const route = (loanToken) => ({ chainId: 1, path: "FLASH_STEPS", profitToken: MAINNET_WETH, minProfit: "1", flashUsdMicroToRaw: "1", flash: { kind: "BALANCER", provider: A(0xba), loanToken, amount: "FROM_PLAN" }, steps: [{ kind: "erc4626Redeem", vault: VAULT, asset: MAINNET_WETH, receiver: "$EXECUTOR", owner: "$EXECUTOR" }] });
    const run = (p, loanToken) => buildOracleRebaseLivePlans({ accepted: [{ scanner: "rebase_arb", chainId: 1, plan: p }], routes: new Map([["wsteth", route(loanToken)]]), executorByChain: new Map([[1, A(0xe7)]]), nativeUsdMicro: 3_000n * USD_MICRO });
    const wrong = run(plan, A(0x9999));
    assert.equal(wrong.plans.length, 0);
    assert.match(wrong.skipped[0].reason, /ROUTE_INVALID: route flash token is not the token the plan was sized in/);
    const word = (v) => v.toString(16).padStart(64, "0");
    const good = run(plan, MAINNET_WETH);
    assert.equal(good.plans.length, 1);
    assert.ok(good.plans[0].data.includes(word(18n * E18)), "the flash amount is the plan's exact raw borrow");
    // a statically sized plan keeps the USD x flashUsdMicroToRaw binding
    const legacy = run({ ...plan, sizing: "static_fallback" }, MAINNET_WETH);
    assert.ok(legacy.plans[0].data.includes(word(55_000n * USD_MICRO)) && !legacy.plans[0].data.includes(word(18n * E18)));
  });
});

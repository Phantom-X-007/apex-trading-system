// W68 live-depth sizing, cross-vendor review round 2 (PR #763): mixed-decimal share <-> asset conversion (P1-1), live
// plans that fail closed on any route other than the exact FROM_PLAN flash (P1-2), a paused-fee / inconsistent pool that
// refuses its row without aborting the batch + the univ4 quoter guards (P2-3), the raw zero-excess-revert check (P2-4),
// witnessed head facts that bind the static fallback, and the one-block tick prefetch that removes the second round trip.
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { quoteEvmV3V4ExactTwin } from "../../../univ4_fluid_bot/univ4_fluid_runner.mjs";
import { evaluateRebaseArb, poolRateWadFromReserves, rebaseArbConfigFromEnv, scanRebaseArb, sqrtPriceX96FromRateWad } from "../../rebase_arb_scanner.mjs";
import * as depth from "../../rebase_live_depth.mjs";
import { buildOracleRebaseLivePlans } from "../../oracle_rebase_live_plans.mjs";
import {
  FN_AGGREGATE3, FN_CONVERT_TO_ASSETS, FN_GET_POOLED_ETH_BY_SHARES, FN_GET_RATE, FN_GET_RESERVES, FN_MC_GET_BLOCK_NUMBER, FN_SLOT0,
  MULTICALL3_ADDRESS, USD_MICRO, WAD, abiDecode, abiEncode, createHeadLiveness, defineFn, isqrt,
} from "../../rpc_safety.mjs";

const { FN_BALANCE_OF, FN_MAX_DEPOSIT, FN_POOL_FEE, FN_POOL_LIQUIDITY, FN_POOL_TICK_SPACING, FN_POOL_TICKS, quoteV2ExactIn, quoteV3ExactIn, sizeRebaseRouteExact, sqrtPriceAtTick } = depth;
const FN_TICK_BITMAP = defineFn("tickBitmap(int16)", ["int16"], ["uint256"]);
const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const NOW_S = 1_800_000_000n;
const NOW_MS = Number(NOW_S * 1_000n);
const E6 = 10n ** 6n;
const E18 = 10n ** 18n;
const B = 10_000n;
const Q96 = 1n << 96n;
const VAULT = A(0x2222), POOL = A(0x3333), ASSET = A(0x4444), LENDER = A(0x5555), VAULT_B = A(0x2223), POOL_B = A(0x3334);
const ok = (types, vals) => [true, abiEncode(types, vals)];
const tickAt = (sp) => { let lo = -887_272n, hi = 887_272n; while (hi - lo > 1n) { const m = (lo + hi) / 2n; if (sqrtPriceAtTick(m) <= sp) lo = m; else hi = m; } return lo; };

/** Mock chain behind Multicall3. pools[addr] = { sqrt, tick, L, fee, spacing, init: Map(tick -> net), pinned: {...} } */
function mockChain({ pools = {}, v2 = {}, vaults = {}, balances = {}, fail = new Set() } = {}) {
  const log = [];
  return {
    log,
    verifiedChainId: 1,
    async call(method, params) {
      if (method === "eth_chainId") return "0x1";
      const tag = params[1];
      log.push(tag);
      const [calls] = abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
      return abiEncode(FN_AGGREGATE3.outTypes, [calls.map(([target, , cd]) => {
        const s = cd.slice(0, 10);
        const args = `0x${cd.slice(10)}`;
        if (fail.has(`${target}:${s}`)) return [false, "0x"];
        if (target === MULTICALL3_ADDRESS) return s === FN_MC_GET_BLOCK_NUMBER.selector ? ok(["uint256"], [100n]) : ok(["uint256"], [NOW_S]);
        const p0 = pools[target];
        if (p0) {
          const p = tag !== "latest" && p0.pinned ? { ...p0, ...p0.pinned } : p0;
          const sp = p.spacing ?? 1n;
          if (s === FN_SLOT0.selector) return ok(FN_SLOT0.outTypes, [p.sqrt, p.tick, 0n, 0n, 0n, 0n, true]);
          if (s === FN_POOL_LIQUIDITY.selector) return ok(["uint128"], [p.L]);
          if (s === FN_POOL_FEE.selector) return ok(["uint24"], [p.fee ?? 100n]);
          if (s === FN_POOL_TICK_SPACING.selector) return ok(["int24"], [sp]);
          if (s === FN_POOL_TICKS.selector) {
            const [t] = abiDecode(["int24"], args);
            const net = p.init?.get(t) ?? 0n;
            return ok(FN_POOL_TICKS.outTypes, [net < 0n ? -net : net, net, 0n, 0n, 0n, 0n, 0n, p.init?.has(t) ?? false]);
          }
          if (s === FN_TICK_BITMAP.selector) {
            const [w] = abiDecode(["int16"], args);
            let bm = 0n;
            for (const t of p.init?.keys() ?? []) if ((t / sp) >> 8n === w) bm |= 1n << ((t / sp) & 255n);
            return ok(["uint256"], [bm]);
          }
        }
        if (v2[target] && s === FN_GET_RESERVES.selector) return ok(FN_GET_RESERVES.outTypes, [v2[target][0], v2[target][1], 0n]);
        const va = vaults[target];
        if (va && [FN_GET_RATE.selector, FN_CONVERT_TO_ASSETS.selector, FN_GET_POOLED_ETH_BY_SHARES.selector].includes(s)) return ok(["uint256"], [va.rate]);
        if (va && s === FN_MAX_DEPOSIT.selector) return ok(["uint256"], [va.maxDeposit ?? 0n]);
        if (s === FN_BALANCE_OF.selector) {
          const [who] = abiDecode(["address"], args);
          const b = balances[`${target}:${who}`];
          if (b !== undefined) return ok(["uint256"], [b]);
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

/** Scan `rows` against `chain`; `prev` = id -> the previous rate (the history the scan compares the read rate to). */
async function scan(rows, chain, prev, { tickCache = new Map() } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-r2-"));
  try {
    const file = path.join(dir, "vaults.json");
    fs.writeFileSync(file, JSON.stringify(rows));
    const rateHistory = new Map(Object.entries(prev).map(([id, r]) => [id, { rateWad: r, lastJumpBlock: 99n, lastJumpPrevRateWad: r }]));
    return await scanRebaseArb({ cfg: rebaseArbConfigFromEnv({ REBASE_ARB_VAULTS_FILE: file }), rpc: chain, nowMs: NOW_MS, rateHistory, headLiveness: warm(), tickCache });
  } finally { fs.rmSync(dir, { recursive: true, force: true }); }
}

// ---- independent, float-free reference (raw units; FD = the pool fee denominator, 1e4 for V2 bps, 1e6 for V3 ppm) ----
/** Profit of borrowing `a` raw assets, buying shares on a (virtual) constant-product pool, redeeming at `rate`. */
function refBuyProfit(a, { rIn, rOut, rate, aS, vS, f, FD, vf = 0n, ff = 0n }) {
  const shares = (a * (FD - f) * rOut) / (rIn * FD + a * (FD - f));
  const assets = (shares * rate * aS) / (WAD * vS);
  return assets - (assets * vf + B - 1n) / B - a - (a * ff + B - 1n) / B;
}
/** Continuous optimum of the above: (rIn + g a)^2 = (1 - vf) R g rOut rIn / (1 + ff), R = rate aS / (WAD vS). */
function refBuyOpt({ rIn, rOut, rate, aS, vS, f, FD, vf = 0n, ff = 0n }) {
  const s = isqrt(((B - vf) * rate * aS * (FD - f) * rOut * rIn) / (WAD * vS * (B + ff) * FD));
  return s > rIn ? ((s - rIn) * FD) / (FD - f) : 0n;
}
/** Profit of borrowing `a` raw assets, depositing at `rate`, selling the minted shares on the pool. */
function refDepositProfit(a, { rIn, rOut, rate, aS, vS, f, FD, vf = 0n, ff = 0n }) {
  const minted = (a * WAD * vS) / (rate * aS);
  const m = minted - (minted * vf + B - 1n) / B;
  const out = (m * (FD - f) * rOut) / (rIn * FD + m * (FD - f));
  return out - a - (a * ff + B - 1n) / B;
}
function refDepositOpt({ rIn, rOut, rate, aS, vS, f, FD, vf = 0n, ff = 0n }) {
  const s = isqrt(((FD - f) * (B - vf) * WAD * vS * rOut * rIn) / (FD * (B + ff) * rate * aS));
  return s > rIn ? ((s - rIn) * FD * B * rate * aS) / ((FD - f) * (B - vf) * WAD * vS) : 0n;
}
const near = (x, y, relPpm, abs = 0n) => { const d = x > y ? x - y : y - x; return d <= (y < 0n ? -y : y) * relPpm / 1_000_000n + abs; };

const liveRow = (over) => ({
  vaultSymbol: "VLT", assetSymbol: "AST", vaultProtocol: "erc4626", rateMethod: "getRate", vaultAddress: VAULT, poolAddress: POOL,
  maxFlashLoanUsd: "500000", gasCostUsd: "1", assetAddress: ASSET, flashLiquidityHolder: LENDER, ...over,
});

describe("P1-1: shares <-> assets carry both decimals (mixed-decimal pools)", () => {
  it("V2 buy-and-redeem, USDC(6) asset / 18-dec share: the size and profit match the closed-form optimum", async () => {
    const r0 = 10_000_000n * E6, r1 = 9_000_000n * E18; // token0 USDC, token1 share
    const prev = poolRateWadFromReserves(r1, r0, { vaultDecimals: 18, assetDecimals: 6, roundUp: true });
    const rate = (prev * 10_100n) / B; // +100 bp
    const chain = mockChain({ v2: { [POOL]: [r0, r1] }, vaults: { [VAULT]: { rate } }, balances: { [`${ASSET}:${LENDER}`]: 10_000_000n * E6, [`${ASSET}:${VAULT}`]: 500_000n * E6 } });
    const out = await scan([liveRow({ opportunityId: "usdc", poolKind: "v2_reserves", token0Decimals: 6, token1Decimals: 18, vaultIsToken0: false, assetPriceUsd: "1", dexSwapFeeBps: 5 })], chain, { usdc: prev });
    const r = out.results[0];
    const ref = { rIn: r0, rOut: r1, rate, aS: E6, vS: E18, f: 5n, FD: B };
    const aStar = refBuyOpt(ref); // ~ $47,384
    assert.deepEqual([r.skipReason, r.sizing, r.sizingBinding], [null, "live_onchain", "interior"]);
    assert.ok(near(r.optimalFlashLoanRaw, aStar, 100n), `size ${r.optimalFlashLoanRaw} vs ${aStar}`);
    assert.ok(near(r.netProfitUsdMicro, refBuyProfit(aStar, ref) - USD_MICRO, 100n, 2n), `net ${r.netProfitUsdMicro} vs ${refBuyProfit(aStar, ref) - USD_MICRO}`);
    assert.equal(r.netProfitUsdMicro + USD_MICRO, refBuyProfit(r.optimalFlashLoanRaw, ref), "the plan's profit is the exact route profit");
  });

  it("V2 deposit-and-sell, WETH(18) asset / 6-dec share: a thin pool is unprofitable after $50 gas; a deep one matches the optimum", async () => {
    const run = async (wethHuman, gasCostUsd) => {
      const r0 = wethHuman * E18, r1 = ((wethHuman * 9n) / 10n) * E6; // token0 WETH, token1 share (1.111 WETH / share)
      const pool = poolRateWadFromReserves(r1, r0, { vaultDecimals: 6, assetDecimals: 18 });
      const rate = (pool * 9_900n) / B; // vault 100 bp cheaper than the pool
      const chain = mockChain({ v2: { [POOL]: [r0, r1] }, vaults: { [VAULT]: { rate, maxDeposit: 1_000_000n * E18 } }, balances: { [`${ASSET}:${LENDER}`]: 1_000_000n * E18, [`${ASSET}:${VAULT}`]: 0n } });
      const out = await scan([liveRow({ opportunityId: "eth6", poolKind: "v2_reserves", token0Decimals: 18, token1Decimals: 6, vaultIsToken0: false, assetPriceUsd: "3000", dexSwapFeeBps: 30, gasCostUsd })], chain, { eth6: rate });
      return { r: out.results[0], ref: { rIn: r1, rOut: r0, rate, aS: E18, vS: E6, f: 30n, FD: B } };
    };
    const thin = (await run(10n, "50")).r; // the reviewer's case: was EXECUTABLE with a $29,949.94 "profit"
    assert.deepEqual([thin.direction, thin.executable, thin.skipReason], ["DEPOSIT_VAULT_SELL_DEX", false, "NON_POSITIVE_NET_PROFIT"]);
    assert.ok(thin.netProfitUsdMicro < 0n);
    const { r, ref } = await run(10_000n, "1");
    const aStar = refDepositOpt(ref);
    assert.deepEqual([r.skipReason, r.sizingBinding], [null, "interior"]);
    // a 6-dec share mints in 1e-6-share stairs (~1.1e12 wei of profit each): near the optimum, sizes within ~0.5% are
    // profit-equivalent below that stair, so the PROFIT is the binding check
    assert.ok(near(r.optimalFlashLoanRaw, aStar, 5_000n), `size ${r.optimalFlashLoanRaw} vs ${aStar}`);
    const usd = (raw) => (raw * 3_000n * USD_MICRO) / E18;
    assert.ok(near(r.netProfitUsdMicro, usd(refDepositProfit(aStar, ref)) - USD_MICRO, 1_000n, 10n), `net ${r.netProfitUsdMicro}`);
  });

  it("V3 sUSDS(18) / USDC(6), both directions: sized against the virtual reserves' closed form (was a $0.00005 borrow with a $49M 'profit')", async () => {
    const PREV = 1_062_000_000_000_000_000n;
    const SP = sqrtPriceX96FromRateWad(PREV, { token0Decimals: 18, token1Decimals: 6, vaultIsToken0: true });
    const L = (18_000_000n * E6 * Q96) / SP; // $18M of virtual USDC (token1)
    const x = (L * Q96) / SP, y = (L * SP) / Q96; // virtual reserves: shares (token0), USDC (token1)
    for (const [rate, buy] of [[1_063_911_600_000_000_000n, true], [1_060_000_000_000_000_000n, false]]) {
      const chain = mockChain({
        pools: { [POOL]: { sqrt: SP, tick: tickAt(SP), L, fee: 100n, spacing: 1n } }, vaults: { [VAULT]: { rate, maxDeposit: 400_000n * E6 } },
        balances: { [`${ASSET}:${LENDER}`]: 10_000_000n * E6, [`${ASSET}:${VAULT}`]: 400_000n * E6 },
      });
      const out = await scan([liveRow({ opportunityId: "susds", poolKind: "v3_slot0", token0Decimals: 18, token1Decimals: 6, vaultIsToken0: true, assetPriceUsd: "1", gasCostUsd: "0.12", rateMethod: "convertToAssets" })], chain, { susds: buy ? PREV : rate });
      const r = out.results[0];
      const ref = buy ? { rIn: y, rOut: x, rate, aS: E6, vS: E18, f: 100n, FD: 1_000_000n } : { rIn: x, rOut: y, rate, aS: E6, vS: E18, f: 100n, FD: 1_000_000n };
      const aStar = buy ? refBuyOpt(ref) : refDepositOpt(ref);
      const refNet = (buy ? refBuyProfit(aStar, ref) : refDepositProfit(aStar, ref)) - 120_000n;
      assert.deepEqual([r.direction, r.skipReason, r.sizingBinding], [buy ? "BUY_DEX_REDEEM_VAULT" : "DEPOSIT_VAULT_SELL_DEX", null, "interior"]);
      assert.ok(aStar > 10_000n * E6 && near(r.optimalFlashLoanRaw, aStar, 2_000n), `size ${r.optimalFlashLoanRaw} vs ${aStar}`);
      assert.ok(near(r.netProfitUsdMicro, refNet, 5_000n, 10n), `net ${r.netProfitUsdMicro} vs ${refNet}`);
      assert.ok(r.netProfitUsdMicro < r.optimalFlashLoanUsdMicro / 100n, "profit is a fraction of the spread, not a decimals artifact");
    }
  });

  it("property: across decimals {6, 8, 18, 24} x {6, 8, 18, 24}, both directions, with fees, the exact sizer agrees with the reference", () => {
    let seed = 0x9e3779b97f4a7c15n;
    const rnd = (n) => { seed = (seed * 6364136223846793005n + 1442695040888963407n) & ((1n << 64n) - 1n); return (seed >> 33n) % n; };
    const decs = [6n, 8n, 18n, 24n];
    for (let i = 0; i < 64; i++) {
      const vD = decs[Number(rnd(4n))], aD = decs[Number(rnd(4n))], vS = 10n ** vD, aS = 10n ** aD;
      const buy = rnd(2n) === 0n;
      const depthShares = 1_000n + rnd(10_000_000n); // whole shares in the pool
      const pWad = WAD + rnd(WAD / 4n); // pool: 1.00 .. 1.25 asset per share
      const edgeBp = 10n + rnd(190n);
      const rate = buy ? (pWad * (B + edgeBp)) / B : (pWad * (B - edgeBp)) / B;
      const rShares = depthShares * vS, rAssets = (depthShares * pWad * aS) / WAD;
      const f = 1n + rnd(30n), vf = rnd(5n), ff = rnd(9n);
      const ref = buy ? { rIn: rAssets, rOut: rShares, rate, aS, vS, f, FD: B, vf, ff } : { rIn: rShares, rOut: rAssets, rate, aS, vS, f, FD: B, vf, ff };
      const quote = (a) => quoteV2ExactIn(a, ref.rIn, ref.rOut, f);
      const cap = rAssets * 10n;
      const got = sizeRebaseRouteExact({ buyDexRedeem: buy, newRateWad: rate, vaultScale: vS, assetScale: aS, vaultFeeBps: vf, flashFeeBps: ff, quote, vaultCapRaw: cap, lenderRaw: cap, maxFlashRaw: cap });
      const prof = buy ? refBuyProfit : refDepositProfit;
      const label = `#${i} buy=${buy} vD=${vD} aD=${aD} edge=${edgeBp} f=${f} vf=${vf} ff=${ff}`;
      assert.equal(got.profitRaw, got.amountRaw === 0n ? 0n : prof(got.amountRaw, ref), `${label}: the sizer's profit is the reference's at its size`);
      const aStar = buy ? refBuyOpt(ref) : refDepositOpt(ref);
      // tolerance: the output's raw-unit stair (one share unit's worth of asset, both ends) + 1 ppm of the profit
      const stair = buy ? (rate * aS) / (WAD * vS) : rAssets / rShares;
      const best = aStar > 0n ? prof(aStar, ref) : 0n;
      assert.ok(got.profitRaw >= best - (2n * stair + 4n + best / 1_000_000n), `${label}: ${got.profitRaw} < reference optimum ${best}`);
      assert.ok(got.profitRaw >= 0n);
    }
  });
});

describe("P1-2: a live-sized plan binds only the exact FROM_PLAN flash in the token it was sized in", () => {
  const WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2";
  const USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48";
  const plan = { opportunityId: "wsteth", chainId: 1, sizing: "live_onchain", optimalFlashLoanRaw: 18n * E18, optimalFlashLoanUsdMicro: 55_000n * USD_MICRO, flashAssetAddress: WETH, grossProfitUsdMicro: 70n * USD_MICRO };
  const flashRoute = (loanToken, amount = "FROM_PLAN") => ({ chainId: 1, path: "FLASH_STEPS", profitToken: loanToken, minProfit: "1", flashUsdMicroToRaw: "1", flash: { kind: "BALANCER", provider: A(0xba), loanToken, amount }, steps: [{ kind: "erc4626Redeem", vault: VAULT, asset: loanToken, receiver: "$EXECUTOR", owner: "$EXECUTOR" }] });
  const batchRoute = { chainId: 1, path: "BATCH_STEPS", profitToken: USDC, minProfit: "1", steps: [{ kind: "erc4626Deposit", vault: VAULT, asset: USDC, amountIn: "1000000000", receiver: "$EXECUTOR" }, { kind: "erc4626Redeem", vault: VAULT, asset: USDC, receiver: "$EXECUTOR", owner: "$EXECUTOR" }] };
  const run = (p, route) => buildOracleRebaseLivePlans({ accepted: [{ scanner: "rebase_arb", chainId: 1, plan: p }], routes: new Map([["wsteth", route]]), executorByChain: new Map([[1, A(0xe7)]]), nativeUsdMicro: 3_000n * USD_MICRO });

  it("BATCH_STEPS, a fixed flash amount, and a missing / stringified / zero size all fail closed ROUTE_INVALID", () => {
    const cases = [
      ["BATCH_STEPS route", plan, batchRoute],
      ["fixed flash amount", plan, flashRoute(USDC, "999000000")],
      ["stringified size (JSON round trip)", { ...plan, optimalFlashLoanRaw: String(18n * E18) }, flashRoute(USDC)],
      ["missing size", { ...plan, optimalFlashLoanRaw: undefined }, flashRoute(WETH)],
      ["zero size", { ...plan, optimalFlashLoanRaw: 0n }, flashRoute(WETH)],
      ["missing sized token", { ...plan, flashAssetAddress: null }, flashRoute(WETH)],
      ["other token", plan, flashRoute(USDC)],
    ];
    for (const [label, p, route] of cases) {
      const out = run(p, route);
      assert.equal(out.plans.length, 0, `${label}: bound a plan`);
      assert.match(out.skipped[0].reason, /^ROUTE_INVALID/, label);
    }
    const good = run(plan, flashRoute(WETH));
    assert.equal(good.plans.length, 1);
    assert.ok(good.plans[0].data.includes((18n * E18).toString(16).padStart(64, "0")));
  });
});

// the wstETH fixture of w68_live_depth_sizing.test.mjs: +14 bp rebase vs a pool still at 1.184, $85M of virtual WETH
const PREV = 1_184_000_000_000_000_000n;
const NEW = 1_185_657_600_000_000_000n;
const SP = sqrtPriceX96FromRateWad(PREV);
const TICK = tickAt(SP);
const LIQ = ((85_000_000n * E18) / 3_000n) * Q96 / SP;
const wstRow = (over = {}) => liveRow({ opportunityId: "wsteth", rateMethod: "getPooledEthByShares", poolKind: "v3_slot0", token0Decimals: 18, token1Decimals: 18, vaultIsToken0: true, maxFlashLoanUsd: "2000000", gasCostUsd: "12", assetPriceUsd: "3000", dexSwapFeeBps: 1, ...over });
const wstPool = (over = {}) => ({ sqrt: SP, tick: TICK, L: LIQ, fee: 100n, spacing: 1n, init: new Map(), ...over });
const wstChain = ({ pool = wstPool(), pool2 = null, lender = 100_000n * E18, fail = new Set() } = {}) => mockChain({
  pools: { [POOL]: pool, ...(pool2 ? { [POOL_B]: pool2 } : {}) }, vaults: { [VAULT]: { rate: NEW }, [VAULT_B]: { rate: NEW } },
  balances: { [`${ASSET}:${LENDER}`]: lender, [`${ASSET}:${VAULT}`]: 500n * E18, [`${ASSET}:${VAULT_B}`]: 500n * E18 }, fail,
});
const twoRows = (over2) => [wstRow(), wstRow({ opportunityId: "second", vaultAddress: VAULT_B, poolAddress: POOL_B, ...over2 })];

describe("P2-3: a bad pool or row refuses ITSELF; the quoter keeps univ4's guards", () => {
  it("a paused dynamic-fee pool (fee() = 1e6 ppm, or one that rounds to 10,000 bp) skips its row; the healthy row still plans", async () => {
    for (const fee of [1_000_000n, 999_901n]) {
      const out = await scan(twoRows(), wstChain({ pool2: wstPool({ fee }) }), { wsteth: PREV, second: PREV });
      assert.equal(out.status, "OK", `fee ${fee}: ${out.error} ${out.summary?.detail}`);
      assert.deepEqual(out.results.map((r) => r.skipReason), [null, "LIVE_DEPTH_FEE_INVALID"]);
      assert.deepEqual(out.plans.map((p) => p.opportunityId), ["wsteth"]);
    }
  });

  it("a row whose evaluation throws (bad config) is skipped with the error code; it never aborts the batch", async () => {
    const out = await scan(twoRows({ vaultFeeBps: 20_000 }), wstChain({ pool2: wstPool() }), { wsteth: PREV, second: PREV });
    assert.equal(out.status, "OK");
    assert.deepEqual(out.results.map((r) => [r.opportunityId, r.skipReason]), [["wsteth", null], ["second", "INVALID_INPUT"]]);
    assert.equal(out.plans.length, 1);
  });

  it("quoteV3ExactIn rejects a fee >= 100%, a limit on the wrong side and ticks behind the price (Probe 6: no negative output)", () => {
    const L = 10n ** 22n;
    const pool = { sqrtPriceX96: sqrtPriceAtTick(105n), liquidity: L, zeroForOne: false, feePpm: 100n, ticks: [], limitX96: sqrtPriceAtTick(120n) };
    assert.ok(quoteV3ExactIn(10n ** 18n, pool) > 0n);
    assert.throws(() => quoteV3ExactIn(1n, { ...pool, feePpm: 1_000_000n }), /INVALID_INPUT/);
    assert.throws(() => quoteV3ExactIn(1n, { ...pool, limitX96: sqrtPriceAtTick(100n) }), /INVALID_INPUT/);
    assert.throws(() => quoteV3ExactIn(1n, { ...pool, zeroForOne: true }), /INVALID_INPUT/); // limit above the price
    const behind = [101n, 102n, 103n, 106n].map((t) => [sqrtPriceAtTick(t), t === 102n ? -(L / 2n) : 0n]);
    assert.throws(() => quoteV3ExactIn(1n, { ...pool, ticks: behind }), /INVALID_INPUT/);
    // the boundary state: a oneForZero stop exactly at the price is legitimate (crossed with no input)
    assert.ok(quoteV3ExactIn(10n ** 18n, { ...pool, ticks: [[sqrtPriceAtTick(105n), L / 2n]] }) > quoteV3ExactIn(10n ** 18n, pool));
  });

  it("slot0 whose price is outside its tick refuses the row; the exact boundary state (tick = b - 1, price = sqrtAtTick(b)) sizes", async () => {
    const bad = await scan([wstRow()], wstChain({ pool: wstPool({ tick: TICK - 5n }) }), { wsteth: PREV });
    assert.deepEqual([bad.status, bad.results[0].skipReason, bad.plans.length], ["OK", "LIVE_DEPTH_SLOT0_INCONSISTENT", 0]);
    const edge = sqrtPriceAtTick(TICK + 1n);
    const good = await scan([wstRow()], wstChain({ pool: wstPool({ sqrt: edge, tick: TICK }) }), { wsteth: PREV });
    assert.deepEqual([good.results[0].skipReason, good.results[0].sizing], [null, "live_onchain"]);
  });
});

describe("P2-4: zero-excess-revert compares the raw draw to the raw on-chain capacity", () => {
  it("a vault_capacity-bound plan at 4e18 + 1 wei of maxDeposit is guaranteed (USD floor vs ceil said it was not)", () => {
    const evalCap = (vaultCapRaw) => evaluateRebaseArb({
      opportunityId: "cap", chain: "ethereum", vaultProtocol: "erc4626", vaultSymbol: "vETH", assetSymbol: "WETH",
      prevRateWad: 1_182_000_000_000_000_000n, newRateWad: 1_182_000_000_000_000_000n, poolSqrtPriceX96: SP, token0Decimals: 18, token1Decimals: 18, vaultIsToken0: true,
      maxFlashLoanUsdMicro: 500_000n * USD_MICRO, gasCostUsdMicro: USD_MICRO, dexSwapFeeBps: 1n,
      liveDepth: {
        direction: "DEPOSIT_VAULT_SELL_DEX", vaultCapRaw, lenderRaw: 100n * E18, assetDecimals: 18, vaultDecimals: 18, assetPriceUsdMicro: 3_000n * USD_MICRO,
        assetAddress: ASSET, dexSwapFeeBps: 1n, quote: (sharesIn) => (sharesIn * 1_183_800_000_000_000_000n) / E18, evidence: { blockNumber: 100n },
      },
    });
    for (const cap of [4n * E18 + 1n, 4_000_000_007_777_777_777n]) { // the second: an executable plan the USD check called unsafe
      const res = evalCap(cap);
      assert.deepEqual([res.executable, res.sizingBinding, res.zeroExcessRevertGuaranteed], [true, "vault_capacity", true], `cap ${cap}`);
      assert.ok(res.optimalFlashLoanRaw <= cap && cap - res.optimalFlashLoanRaw <= cap / 1_000_000n);
    }
    assert.equal(evalCap(4n * E18 + 1n).optimalFlashLoanRaw, 4n * E18 + 1n, "a deposit's own cap is exact (no bisection)");
  });
});

describe("follow-up: when the pinned tick read fails, the head read's own facts still bind (no static default replaces them)", () => {
  const failTicks = new Set([`${POOL}:${FN_POOL_TICKS.selector}`]);
  const staticRich = { dexPoolLiquidityUsd: "85000000", vaultInstantCapacityUsd: "1500000" }; // static config that WOULD plan
  it("the static config alone plans this row (the control)", async () => {
    const r = (await scan([wstRow(staticRich)], wstChain({ fail: failTicks }), { wsteth: PREV })).results[0];
    assert.deepEqual([r.sizing, r.sizingFallbackReason, r.skipReason], ["static_fallback", "LIVE_DEPTH_READ_FAILED", null]);
  });
  it("zero liquidity, zero lender balance and a pool fee above the spread each skip; a small lender caps the size", async () => {
    const cases = [
      [wstChain({ pool: wstPool({ L: 0n }), fail: failTicks }), "ZERO_DEX_LIQUIDITY"],
      [wstChain({ lender: 0n, fail: failTicks }), "ZERO_FLASH_LOAN_CAPACITY"],
      [wstChain({ pool: wstPool({ fee: 3_000n }), fail: failTicks }), "INSIDE_NO_ARB_FEE_BAND"], // 30 bp fee > 14 bp spread
    ];
    for (const [chain, reason] of cases) {
      const r = (await scan([wstRow(staticRich)], chain, { wsteth: PREV })).results[0];
      assert.deepEqual([r.sizing, r.skipReason], ["static_fallback", reason]);
    }
    const small = (await scan([wstRow(staticRich)], wstChain({ lender: 5n * E18, fail: failTicks }), { wsteth: PREV })).results[0];
    assert.equal(small.sizing, "static_fallback");
    assert.ok(small.optimalFlashLoanUsdMicro <= 15_000n * USD_MICRO, `static size ${small.optimalFlashLoanUsdMicro} exceeds the $15k the lender holds`);
  });
});

describe("latency: one-block tick prefetch, one batched pinned read, Uniswap's own swap stops", () => {
  const init = () => new Map([[TICK + 2n, -(LIQ / 10n)], [TICK + 9n, -(LIQ / 5n)], [TICK + 30n, LIQ / 7n], [TICK - 3n, LIQ / 9n]]);

  it("the next scan sizes from the head read alone (1 eth_call, not 2) and identically", async () => {
    const tickCache = new Map();
    const pool = wstPool({ init: init() });
    const cold = wstChain({ pool });
    const a = await scan([wstRow()], cold, { wsteth: PREV }, { tickCache });
    assert.deepEqual(cold.log, ["latest", "0x64"]);
    const warmChain = wstChain({ pool });
    const b = await scan([wstRow()], warmChain, { wsteth: PREV }, { tickCache });
    assert.deepEqual(warmChain.log, ["latest"], "the bitmap and initialized ticks came with the head read");
    assert.equal(b.results[0].liveDepthEvidence.pinnedTickRead, false);
    assert.deepEqual([b.results[0].optimalFlashLoanRaw, b.results[0].netProfitUsdMicro], [a.results[0].optimalFlashLoanRaw, a.results[0].netProfitUsdMicro]);
    assert.ok(a.results[0].skipReason === null && a.results[0].optimalFlashLoanRaw > 0n);
  });

  it("an LP's new tick that the prefetch did not carry forces the pinned read, and is priced", async () => {
    const tickCache = new Map();
    const pool = wstPool({ init: init() });
    await scan([wstRow()], wstChain({ pool }), { wsteth: PREV }, { tickCache });
    const moved = wstPool({ init: new Map([...init(), [TICK + 1n, -(LIQ / 2n)]]) });
    const chain = wstChain({ pool: moved });
    const w = (await scan([wstRow()], chain, { wsteth: PREV }, { tickCache })).results[0];
    assert.deepEqual(chain.log, ["latest", "0x64"]);
    const fresh = (await scan([wstRow()], wstChain({ pool: moved }), { wsteth: PREV })).results[0];
    assert.equal(w.optimalFlashLoanRaw, fresh.optimalFlashLoanRaw);
  });

  it("two V3 rows with a dislocation share ONE pinned multicall", async () => {
    const chain = wstChain({ pool2: wstPool() });
    const out = await scan(twoRows(), chain, { wsteth: PREV, second: PREV });
    assert.deepEqual(out.results.map((r) => r.skipReason), [null, null]);
    assert.deepEqual(chain.log, ["latest", "0x64"]);
  });

  it("the quote stops exactly where TickBitmap.nextInitializedTickWithinOneWord stops, and matches the univ4 twin there", () => {
    let seed = 12345n;
    const rnd = (n) => { seed = (seed * 6364136223846793005n + 1442695040888963407n) & ((1n << 64n) - 1n); return (seed >> 33n) % n; };
    for (let i = 0; i < 40; i++) {
      const sp = [1n, 10n, 60n][Number(rnd(3n))];
      const zeroForOne = rnd(2n) === 0n;
      const tick = rnd(200_000n) - 100_000n;
      const count = 64;
      const bounds = depth.v3Boundaries(tick, sp, zeroForOne, count);
      const initSet = new Set(bounds.filter(() => rnd(6n) === 0n));
      const info = bounds.slice(0, -1).map((b) => ({ net: initSet.has(b) ? 1n : 0n, initialized: initSet.has(b) }));
      // reference walk of Uniswap's swap loop over a bitmap
      const isInit = (c) => initSet.has(c * sp);
      const ref = [];
      let t = tick;
      const end = bounds[count];
      for (;;) {
        const c = t / sp - (t % sp < 0n ? 1n : 0n);
        let next;
        if (zeroForOne) {
          const start = c - (((c % 256n) + 256n) % 256n);
          next = start;
          for (let k = c; k >= start; k--) if (isInit(k)) { next = k; break; }
        } else {
          const start = c + 1n, last = start - (((start % 256n) + 256n) % 256n) + 255n;
          next = last;
          for (let k = start; k <= last; k++) if (isInit(k)) { next = k; break; }
        }
        const nt = next * sp;
        if (zeroForOne ? nt <= end : nt >= end) break;
        ref.push(nt);
        t = zeroForOne ? nt - 1n : nt;
      }
      const stops = depth.v3OnChainStops(bounds, sp, zeroForOne, info);
      assert.deepEqual(stops.map((s) => s[0]), ref.map((x) => sqrtPriceAtTick(x)), `#${i} sp=${sp} z=${zeroForOne} tick=${tick}`);
    }
    // bit-exact with the univ4 twin on Uniswap's stops, and never above the every-boundary quote's rounding by more than a few wei
    const L = LIQ;
    for (const zeroForOne of [false, true]) {
      const bounds = depth.v3Boundaries(TICK, 1n, zeroForOne, 64);
      const info = bounds.slice(0, -1).map((b) => (b === (zeroForOne ? TICK - 3n : TICK + 9n) ? { net: zeroForOne ? L / 3n : -(L / 3n), initialized: true } : { net: 0n, initialized: false }));
      const stops = depth.v3OnChainStops(bounds, 1n, zeroForOne, info);
      const every = bounds.slice(0, -1).map((b, k) => [sqrtPriceAtTick(b), info[k].net]);
      const limitX96 = sqrtPriceAtTick(bounds[64]);
      for (const amt of [1n, 10n ** 15n, 3n * E18, 20n * E18]) {
        const pool = { sqrtPriceX96: SP, liquidity: L, zeroForOne, feePpm: 100n, limitX96 };
        const mine = quoteV3ExactIn(amt, { ...pool, ticks: stops });
        const twin = quoteEvmV3V4ExactTwin(amt, { ...pool, sqrtPriceLimitX96: limitX96, ticks: stops });
        assert.equal(mine, twin.exhausted ? null : twin.amount_out);
        const all = quoteV3ExactIn(amt, { ...pool, ticks: every });
        if (mine !== null) assert.ok(mine >= all && mine - all <= 64n, `${zeroForOne} ${amt}: ${mine} vs ${all}`);
      }
    }
  });
});

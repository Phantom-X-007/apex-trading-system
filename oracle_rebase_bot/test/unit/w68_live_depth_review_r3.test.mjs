// W68 live-depth sizing, cross-vendor review round 3 (PR #763): only an UNAVAILABLE read falls back to static sizing.
// P1: a bad row config (tickScanCount 0 / 999, assetPriceUsd "0" / "-3000" / "NaN" / 0) or a pool whose tickSpacing no V3
// factory allows (0, -10, 200,000) refuses its row; it never sizes from the static defaults ($10M pool, $250k buffer,
// $500k flash, 1 bp) with the head read's vetoes dropped. P2: the tick cache only ever holds a valid spacing and in-range
// ticks, a row's error evicts its pool, and one pool's prefetch entry can never fail the shared head multicall.
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { rebaseArbConfigFromEnv, scanRebaseArb, sqrtPriceX96FromRateWad } from "../../rebase_arb_scanner.mjs";
import {
  FN_BALANCE_OF, FN_MAX_DEPOSIT, FN_POOL_FEE, FN_POOL_LIQUIDITY, FN_POOL_TICK_SPACING, FN_POOL_TICKS, FN_TICK_BITMAP, MAX_TICK, MIN_TICK, sqrtPriceAtTick,
} from "../../rebase_live_depth.mjs";
import {
  FN_AGGREGATE3, FN_GET_POOLED_ETH_BY_SHARES, FN_MC_GET_BLOCK_NUMBER, FN_SLOT0, MULTICALL3_ADDRESS, abiDecode, abiEncode, createHeadLiveness,
} from "../../rpc_safety.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const NOW_S = 1_800_000_000n;
const NOW_MS = Number(NOW_S * 1_000n);
const E18 = 10n ** 18n;
const Q96 = 1n << 96n;
const VAULT = A(0x2222), POOL = A(0x3333), VAULT_B = A(0x2223), POOL_B = A(0x3334), ASSET = A(0x4444), LENDER = A(0x5555);
const ok = (types, vals) => [true, abiEncode(types, vals)];
const tickAt = (sp) => { let lo = -887_272n, hi = 887_272n; while (hi - lo > 1n) { const m = (lo + hi) / 2n; if (sqrtPriceAtTick(m) <= sp) lo = m; else hi = m; } return lo; };

// the wstETH fixture of w68_live_depth_review_r2: +14 bp rebase vs a pool still at 1.184, $85M of virtual WETH
const PREV = 1_184_000_000_000_000_000n;
const NEW = 1_185_657_600_000_000_000n;
const SP = sqrtPriceX96FromRateWad(PREV);
const TICK = tickAt(SP);
const LIQ = ((85_000_000n * E18) / 3_000n) * Q96 / SP;

/** Mock chain behind Multicall3. pools[addr] = { sqrt, tick, L, fee, spacing, init: Map(tick -> net), bitmap?: word -> bits } */
function mockChain({ pools = {}, rate = NEW, lender = 100_000n * E18, fail = new Set() } = {}) {
  const log = [];
  return {
    log,
    verifiedChainId: 1,
    async call(method, params) {
      if (method === "eth_chainId") return "0x1";
      log.push(params[1]);
      const [calls] = abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
      return abiEncode(FN_AGGREGATE3.outTypes, [calls.map(([target, , cd]) => {
        const s = cd.slice(0, 10);
        const args = `0x${cd.slice(10)}`;
        if (fail.has(`${target}:${s}`)) return [false, "0x"];
        if (target === MULTICALL3_ADDRESS) return s === FN_MC_GET_BLOCK_NUMBER.selector ? ok(["uint256"], [100n]) : ok(["uint256"], [NOW_S]);
        const p = pools[target];
        if (p) {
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
            if (p.bitmap) return ok(["uint256"], [p.bitmap(w)]);
            let bm = 0n;
            for (const t of p.init?.keys() ?? []) if ((t / sp) >> 8n === w) bm |= 1n << ((t / sp) & 255n);
            return ok(["uint256"], [bm]);
          }
        }
        if ((target === VAULT || target === VAULT_B) && s === FN_GET_POOLED_ETH_BY_SHARES.selector) return ok(["uint256"], [rate]);
        if ((target === VAULT || target === VAULT_B) && s === FN_MAX_DEPOSIT.selector) return ok(["uint256"], [1_000n * E18]);
        if (target === ASSET && s === FN_BALANCE_OF.selector) {
          const [who] = abiDecode(["address"], args);
          return ok(["uint256"], [who === LENDER ? lender : 500n * E18]);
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

async function scan(rows, chain, { tickCache = new Map() } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-r3-"));
  try {
    const file = path.join(dir, "vaults.json");
    fs.writeFileSync(file, JSON.stringify(rows));
    const rateHistory = new Map(rows.map((r) => [r.opportunityId, { rateWad: PREV, lastJumpBlock: 99n, lastJumpPrevRateWad: PREV }]));
    return await scanRebaseArb({ cfg: rebaseArbConfigFromEnv({ REBASE_ARB_VAULTS_FILE: file }), rpc: chain, nowMs: NOW_MS, rateHistory, headLiveness: warm(), tickCache });
  } finally { fs.rmSync(dir, { recursive: true, force: true }); }
}

// a static config that WOULD plan this row on its own: a refusal below is the live-depth guard, not the static numbers
const staticRich = { dexPoolLiquidityUsd: "85000000", vaultInstantCapacityUsd: "1500000" };
const wstRow = (over = {}) => ({
  opportunityId: "wsteth", vaultSymbol: "wstETH", assetSymbol: "WETH", vaultProtocol: "lido_wsteth", rateMethod: "getPooledEthByShares",
  vaultAddress: VAULT, poolAddress: POOL, poolKind: "v3_slot0", token0Decimals: 18, token1Decimals: 18, vaultIsToken0: true,
  maxFlashLoanUsd: "2000000", gasCostUsd: "12", dexSwapFeeBps: 1, assetAddress: ASSET, assetPriceUsd: "3000", flashLiquidityHolder: LENDER, ...staticRich, ...over,
});
const pool = (over = {}) => ({ sqrt: SP, tick: TICK, L: LIQ, fee: 100n, spacing: 1n, init: new Map(), ...over });
const twoRows = (over2) => [wstRow(), wstRow({ opportunityId: "second", vaultAddress: VAULT_B, poolAddress: POOL_B, ...over2 })];
const keyOf = (p) => `1:${p.toLowerCase()}`;

describe("P1: a bad live-depth row config refuses its row (never a static-default plan)", () => {
  const BAD = [
    ["tickScanCount 0", { tickScanCount: 0 }],
    ["tickScanCount 999", { tickScanCount: 999 }],
    ['assetPriceUsd "0"', { assetPriceUsd: "0" }],
    ['assetPriceUsd "-3000"', { assetPriceUsd: "-3000" }],
    ['assetPriceUsd "NaN"', { assetPriceUsd: "NaN" }],
    ["assetPriceUsd 0 (numeric: was 'unconfigured' by truthiness)", { assetPriceUsd: 0 }],
  ];
  it("each bad value skips the row INVALID_INPUT; the healthy row in the same batch still plans live", async () => {
    for (const [label, over] of BAD) {
      const tickCache = new Map();
      const out = await scan(twoRows(over), mockChain({ pools: { [POOL]: pool(), [POOL_B]: pool() } }), { tickCache });
      assert.equal(out.status, "OK", label);
      const [good, bad] = out.results;
      assert.deepEqual([good.skipReason, good.sizing], [null, "live_onchain"], label);
      assert.deepEqual([bad.skipReason, bad.executable], ["INVALID_INPUT", false], label);
      assert.deepEqual(out.plans.map((p) => p.opportunityId), ["wsteth"], label);
      assert.equal(tickCache.has(keyOf(POOL_B)), false, `${label}: a refused row's pool is not cached`);
    }
  });
  it("the head read's vetoes are not lost to a bad config: zero liquidity / zero lender + bad config refuses, no plan", async () => {
    for (const [label, over] of BAD) {
      for (const chain of [mockChain({ pools: { [POOL]: pool({ L: 0n }) } }), mockChain({ pools: { [POOL]: pool() }, lender: 0n })]) {
        const out = await scan([wstRow(over)], chain);
        assert.deepEqual([out.status, out.results[0].skipReason, out.plans.length], ["OK", "INVALID_INPUT", 0], label);
      }
    }
  });
  it("control: the same row with a valid config plans live; with no live-depth config at all it stays static", async () => {
    const live = (await scan([wstRow()], mockChain({ pools: { [POOL]: pool() } }))).results[0];
    assert.deepEqual([live.skipReason, live.sizing], [null, "live_onchain"]);
    const { assetPriceUsd, ...unconfigured } = wstRow();
    const st = (await scan([unconfigured], mockChain({ pools: { [POOL]: pool() } }))).results[0];
    assert.deepEqual([st.sizing, st.sizingFallbackReason], ["static_fallback", "LIVE_DEPTH_UNCONFIGURED"]);
    assert.equal(assetPriceUsd, "3000");
  });
});

describe("P1: a tickSpacing no V3 factory allows refuses the row before it reaches the tick cache", () => {
  it("tickSpacing 0, -10 and 200,000 each skip LIVE_DEPTH_POOL_INVALID; the healthy row plans; nothing is cached", async () => {
    for (const spacing of [0n, -10n, 200_000n]) {
      const tickCache = new Map();
      const out = await scan(twoRows(), mockChain({ pools: { [POOL]: pool(), [POOL_B]: pool({ spacing }) } }), { tickCache });
      assert.equal(out.status, "OK", `spacing ${spacing}`);
      assert.deepEqual(out.results.map((r) => r.skipReason), [null, "LIVE_DEPTH_POOL_INVALID"], `spacing ${spacing}`);
      assert.deepEqual(out.plans.map((p) => p.opportunityId), ["wsteth"]);
      assert.deepEqual([tickCache.has(keyOf(POOL)), tickCache.has(keyOf(POOL_B))], [true, false]);
    }
  });
  it("the largest V3 spacing (16,383) still sizes live; its 64-spacing read range past MAX_TICK falls back (TICK_RANGE_EDGE)", async () => {
    const out = await scan([wstRow({ tickScanCount: 4 })], mockChain({ pools: { [POOL]: pool({ spacing: 16_383n }) } }));
    assert.deepEqual([out.results[0].skipReason, out.results[0].sizing], [null, "live_onchain"]);
    const edge = (await scan([wstRow()], mockChain({ pools: { [POOL]: pool({ spacing: 16_383n }) } }))).results[0];
    assert.deepEqual([edge.sizing, edge.sizingFallbackReason], ["static_fallback", "LIVE_DEPTH_READ_FAILED"]);
  });
});

describe("P2: one pool's tick cache entry can never fail the shared head multicall", () => {
  it("Probe A: spacing 200,000 + bitmap bit 45 (tick 9,000,000 > int24): four scans all OK, the healthy row plans every time", async () => {
    const tickCache = new Map();
    const weird = pool({ spacing: 200_000n, bitmap: () => 1n << 45n });
    for (let n = 1; n <= 4; n++) {
      const out = await scan(twoRows(), mockChain({ pools: { [POOL]: pool(), [POOL_B]: weird } }), { tickCache });
      assert.equal(out.status, "OK", `scan ${n}: ${out.error} ${out.summary?.detail}`);
      assert.deepEqual(out.results.map((r) => r.skipReason), [null, "LIVE_DEPTH_POOL_INVALID"], `scan ${n}`);
      assert.deepEqual(out.plans.map((p) => p.opportunityId), ["wsteth"], `scan ${n}`);
    }
  });
  it("a poisoned entry already in the cache (spacing 200,000 / tick 9,000,000) is dropped, not sent; the batch reads in one call", async () => {
    for (const poison of [
      { tick: TICK, spacing: 200_000n, count: 64, init: [9_000_000n] },
      { tick: TICK, spacing: 1n, count: 64, init: [9_000_000n] },
      { tick: 9_000_000n, spacing: 1n, count: 64, init: [] },
      { tick: TICK, spacing: 1n, count: 999, init: [] },
      { tick: TICK, spacing: 1n, count: 64, init: "x" },
    ]) {
      const tickCache = new Map([[keyOf(POOL_B), poison]]);
      const chain = mockChain({ pools: { [POOL]: pool(), [POOL_B]: pool() } });
      const out = await scan(twoRows(), chain, { tickCache });
      assert.equal(out.status, "OK", `${JSON.stringify(poison, (k, v) => (typeof v === "bigint" ? `${v}` : v))}: ${out.summary?.detail}`);
      assert.deepEqual(out.results.map((r) => r.skipReason), [null, null]);
      assert.equal(out.plans.length, 2);
      assert.equal(tickCache.get(keyOf(POOL_B)).spacing, 1n, "the entry is rebuilt from the pool's real head read");
      assert.ok(tickCache.get(keyOf(POOL_B)).init.every((t) => t >= MIN_TICK && t <= MAX_TICK));
    }
  });
  it("a bitmap bit outside [MIN_TICK, MAX_TICK] is never cached (spacing 16,383 near the top of the range)", async () => {
    const sp = 16_383n;
    const tick = 819_000n; // compressed 49; bit 51 -> 835,533 (in range), bit 60 -> 982,980 (> MAX_TICK)
    const top = pool({ sqrt: sqrtPriceAtTick(tick), tick, spacing: sp, bitmap: (w) => (w === 0n ? (1n << 51n) | (1n << 60n) : 0n) });
    const tickCache = new Map();
    await scan([wstRow()], mockChain({ pools: { [POOL]: top } }), { tickCache });
    const entry = tickCache.get(keyOf(POOL));
    assert.ok(entry, "the pool was cached");
    // first scan: no prefetch yet, so the entry's ticks come from the pinned read; seed a bitmap-carrying second scan
    const again = await scan([wstRow()], mockChain({ pools: { [POOL]: top } }), { tickCache });
    assert.equal(again.status, "OK");
    const init = tickCache.get(keyOf(POOL))?.init ?? [];
    assert.ok(init.includes(51n * sp), `in-range tick cached: ${init}`);
    assert.ok(!init.includes(60n * sp), `out-of-range tick cached: ${init}`);
  });
  it("an error from a cached pool's row evicts its entry (no stale spacing / ticks are prefetched again)", async () => {
    const tickCache = new Map();
    await scan(twoRows(), mockChain({ pools: { [POOL]: pool(), [POOL_B]: pool() } }), { tickCache });
    assert.ok(tickCache.has(keyOf(POOL_B)));
    const out = await scan(twoRows(), mockChain({ pools: { [POOL]: pool(), [POOL_B]: pool({ fee: 1_000_000n }) } }), { tickCache });
    assert.deepEqual(out.results.map((r) => r.skipReason), [null, "LIVE_DEPTH_FEE_INVALID"]);
    assert.deepEqual([tickCache.has(keyOf(POOL)), tickCache.has(keyOf(POOL_B))], [true, false]);
  });
  it("latency kept: the warm scan of two healthy V3 rows is still ONE eth_call", async () => {
    const tickCache = new Map();
    const init = new Map([[TICK + 2n, -(LIQ / 10n)], [TICK - 3n, LIQ / 9n]]);
    const pools = { [POOL]: pool({ init }), [POOL_B]: pool({ init }) };
    const cold = mockChain({ pools });
    await scan(twoRows(), cold, { tickCache });
    assert.deepEqual(cold.log, ["latest", "0x64"]);
    const hot = mockChain({ pools });
    const out = await scan(twoRows(), hot, { tickCache });
    assert.deepEqual(hot.log, ["latest"]);
    assert.deepEqual(out.results.map((r) => [r.skipReason, r.sizing]), [[null, "live_onchain"], [null, "live_onchain"]]);
  });
});

describe("P1: a genuinely unavailable read still falls back, bound by what the head read witnessed", () => {
  it("a failed pinned tick read sizes from the static config; zero liquidity still vetoes it", async () => {
    const fail = new Set([`${POOL}:${FN_POOL_TICKS.selector}`]);
    const r = (await scan([wstRow()], mockChain({ pools: { [POOL]: pool() }, fail }))).results[0];
    assert.deepEqual([r.sizing, r.sizingFallbackReason, r.skipReason], ["static_fallback", "LIVE_DEPTH_READ_FAILED", null]);
    const z = (await scan([wstRow()], mockChain({ pools: { [POOL]: pool({ L: 0n }) }, fail }))).results[0];
    assert.deepEqual([z.sizing, z.skipReason], ["static_fallback", "ZERO_DEX_LIQUIDITY"]);
  });
});

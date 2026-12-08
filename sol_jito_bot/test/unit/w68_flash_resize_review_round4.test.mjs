// W68 PR #766 fix round 4 (lane-b): cross-vendor round-3 review findings.
//   P1-1 runtime caps: createSolLiveRuntime reads SOL_JITO_MAX_BORROW_LAMPORTS / SOL_JITO_RESIZE_BUDGET_MS (strict; malformed
//        refuses preflight) AND cfg.jitoConfig caps; runCycle bounds every borrow by min(runtime cap, per-call cap), so a
//        caller that omits the per-call cap can no longer send a 50 SOL borrow past a 12 SOL operator cap.
//   P1-2 producer caps: the producer searches only sizes <= min(producer max, operator cap, jitoConfig cap), so the
//        documented 12 SOL cap on a deep pool yields an executable <= 12 SOL candidate instead of only refused 50 SOL ones.
//   Follow-up: a plan refusal is "CODE: detail", never "CODE: CODE: detail" (asserted in w68_sol_3hop_review_fixes).
// Throwaway keypairs, in-memory fakes only; nothing here can reach a network.

import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import * as S from "../../sol_live_tx_signer.mjs";
import * as X from "../../sol_live_executor.mjs";
import * as P from "../../live_opportunity_producer.mjs";
import { loadRunnerConfig, runScanOnce } from "../../sol_jito_runner.mjs";
import { FAKE_FALLBACK_RPC_URL, FAKE_JUPITER_BASE, FAKE_RPC_URL, createFakeSolanaNetwork, pubkeyFor, tokenAccountData } from "../helpers/fake_solana_network.mjs";

const SEED = crypto.createHash("sha256").update("w68-flash-resize-round4-throwaway-seed").digest();
const SIGNER = S.solanaSignerFromSeed(SEED);
const PAYER = SIGNER.publicKey;
const WSOL_ATA = S.getAssociatedTokenAddress({ owner: PAYER, mint: S.WSOL_MINT });
const JITOSOL = "J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn";
const POOL = pubkeyFor("w68-resize-r4-orca-pool");
const SOL = 1_000_000_000n;
const FEE = 5_000n;
const MIN_PROFIT = 50_000n;
const TIP = 60_000n;
const SLOT = 310_000_100;
const PRODUCER_BORROW = 10n * SOL;
const CAP_12 = 12n * SOL;
const KLEND_ENV = {
  SOL_JITO_KLEND_LENDING_MARKET_AUTHORITY: pubkeyFor("klend-lma"),
  SOL_JITO_KLEND_WSOL_RESERVE: pubkeyFor("klend-wsol-reserve"),
  SOL_JITO_KLEND_WSOL_LIQUIDITY_SUPPLY: pubkeyFor("klend-wsol-supply"),
  SOL_JITO_KLEND_WSOL_FEE_RECEIVER: pubkeyFor("klend-wsol-fee"),
};
const ARMED_ENV = Object.freeze({
  SOL_JITO_LIVE_ARMED: "1",
  APEX_SOL_PRIVATE_KEY: JSON.stringify([...SEED, ...SIGNER.publicKeyBytes]),
  SOL_RPC_PRIMARY_URL: FAKE_RPC_URL,
  SOL_RPC_FALLBACK_URL: FAKE_FALLBACK_RPC_URL,
  SOL_JITO_BLOCK_ENGINE_REGIONS: "frankfurt",
  SOL_JITO_JUPITER_API_URL: FAKE_JUPITER_BASE,
  SOL_JITO_KLEND_FLASH_FEE_BPS: "0",
  SOL_JITO_LIVE_SLIPPAGE_BPS: "30",
  ...KLEND_ENV,
});
const ENV0 = Object.freeze({ SOL_JITO_LIVE_ARMED: "0" });

const liquidityReader = (lamports = 100n * SOL) => async () => ({ flashLoanFeeSf: 0n, availableLiquidityLamports: lamports });

/** A live-producer 2-hop candidate whose re-size range reaches 50 SOL (a linear edge pushes the search to its ceiling). */
const candidate = (extra = {}) => ({
  kind: "SOL_LST_CLMM_ARB", opportunityId: `w68-r4-${crypto.randomUUID().slice(0, 8)}`, executable: true, lstMint: JITOSOL, dexVenue: "orca_whirlpool",
  direction: "CLMM_BUY_LST_SANCTUM_UNSTAKE", borrowSolLamports: PRODUCER_BORROW, netProfitLamports: 1n, jito: { optimalTipLamports: TIP },
  producer: { borrowRange: { min: 1n * SOL, max: 50n * SOL, step: 10_000_000n } }, ...extra,
});

function borrowOf(ixs) {
  const borrowIx = ixs.find((ix) => ix.programId === S.KLEND_PROGRAM_ID);
  return Buffer.from(borrowIx.data).readBigUInt64LE(8);
}

const sentBorrow = (net, i = 0) => {
  const tx = S.decodeV0Transaction(net.calls.sentBundles[i].txs[0]);
  return borrowOf(tx.message.compiledInstructions.map((c) => ({ programId: tx.message.staticAccountKeys[c.programIdIndex], data: c.data })));
};

/**
 * Synchronous fake Jupiter: WSOL -> LST 1:1, LST -> WSOL +100 bp (linear: net grows with size, so the re-size runs into its
 * cap). `impactK` adds a quadratic impact (a^2 / K) so the optimum is interior and the search needs its second wave.
 */
const linearNetJupiter = ({ impactK = null } = {}) => ({
  quote: (q) => {
    const a = BigInt(q.amount);
    const out = q.inputMint === S.WSOL_MINT ? a : (a * 10_100n) / 10_000n - (impactK === null ? 0n : (a * a) / impactK);
    return { inputMint: q.inputMint, outputMint: q.outputMint, inAmount: String(a), outAmount: String(out), swapMode: "ExactIn", platformFee: null, contextSlot: SLOT,
      otherAmountThreshold: String((out * (10_000n - BigInt(q.slippageBps))) / 10_000n), slippageBps: Number(q.slippageBps),
      routePlan: [{ swapInfo: { ammKey: POOL, label: "Whirlpool", inputMint: q.inputMint, outputMint: q.outputMint }, percent: 100 }] };
  },
  swapInstructions: (body) => {
    const q = body.quoteResponse;
    const ro = (pubkey) => ({ pubkey, isSigner: false, isWritable: false });
    const tail = Buffer.alloc(19);
    tail.writeBigUInt64LE(BigInt(q.inAmount), 0);
    tail.writeBigUInt64LE(BigInt(q.outAmount), 8);
    tail.writeUInt16LE(q.slippageBps, 16);
    const ata = (mint) => S.getAssociatedTokenAddress({ owner: PAYER, mint });
    const accounts = [ro(S.SPL_TOKEN_PROGRAM_ID), { pubkey: PAYER, isSigner: true, isWritable: false }, { pubkey: ata(q.inputMint), isSigner: false, isWritable: true },
      { pubkey: ata(q.outputMint), isSigner: false, isWritable: true }, ro(S.JUPITER_V6_PROGRAM_ID), ro(q.outputMint), ro(S.JUPITER_V6_PROGRAM_ID),
      ro(pubkeyFor("w68-jup-event-authority")), ro(S.JUPITER_V6_PROGRAM_ID), { pubkey: POOL, isSigner: false, isWritable: true }];
    const data = Buffer.concat([S.anchorDiscriminator("route"), Buffer.from([1, 0, 0, 0, 17, 1, 100, 0, 1]), tail]).toString("base64");
    return { swapInstruction: { programId: S.JUPITER_V6_PROGRAM_ID, accounts, data }, setupInstructions: [], addressLookupTableAddresses: [] };
  },
});

/** Armed runtime on the fake network; `envExtra` lands in the RUNTIME env, `cfgEnv` feeds loadRunnerConfig (cfg.jitoConfig). */
async function armedRuntime(t, { envExtra = {}, cfgEnv = {}, wrapFetch = (f) => f, jupiter = linearNetJupiter() } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-resize-r4-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const net = createFakeSolanaNetwork({
    jupiter,
    simulate: (ctx) => {
      const keys = ctx.tx.message.staticAccountKeys;
      const ixs = ctx.tx.message.compiledInstructions.map((c) => ({ programId: keys[c.programIdIndex], data: c.data }));
      const borrow = borrowOf(ixs);
      const swap = ixs.filter((ix) => ix.programId === S.JUPITER_V6_PROGRAM_ID).at(-1);
      const d = Buffer.from(swap.data);
      const out = d.readBigUInt64LE(d.length - 19 + 8);
      const tipPaid = ctx.tx.message.compiledInstructions.at(-1).data.readBigUInt64LE(4);
      const post = new Map(ctx.pre);
      post.set(PAYER, { ...ctx.pre.get(PAYER), lamports: ctx.pre.get(PAYER).lamports - tipPaid - FEE });
      const wsol = ctx.pre.get(WSOL_ATA).data.readBigUInt64LE(64);
      post.set(WSOL_ATA, { lamports: 2_039_280n, owner: S.SPL_TOKEN_PROGRAM_ID, data: tokenAccountData({ mint: S.WSOL_MINT, owner: PAYER, amount: wsol + out - borrow }) });
      return { post, unitsConsumed: 300_000 };
    },
  });
  net.setAccount(PAYER, { lamports: 5n * SOL });
  net.setAccount(WSOL_ATA, { lamports: 2_039_280n, owner: S.SPL_TOKEN_PROGRAM_ID, data: tokenAccountData({ mint: S.WSOL_MINT, owner: PAYER, amount: 2n * SOL }) });
  const cfg = loadRunnerConfig({ ...ENV0, ...cfgEnv }, { stateDir: dir });
  const rt = await X.createSolLiveRuntime({
    env: { ...ARMED_ENV, ...envExtra }, cfg, fetchImpl: wrapFetch(net.fetch), signerLockDir: dir, haltPaths: [], klendFlashFeeReader: liquidityReader(),
  });
  t.after(() => rt.release());
  return { rt, net, dir };
}

const JC = Object.freeze({ minProfitLamports: MIN_PROFIT, microLamportsPerCu: 0n });

// ---------------------------------------------------------------------------------------------------------------------
// P1-1: the runtime itself honours the operator borrow cap
// ---------------------------------------------------------------------------------------------------------------------

test("P1-1 repro: env SOL_JITO_MAX_BORROW_LAMPORTS=12 SOL bounds a runCycle that passes NO per-call cap", async (t) => {
  const { rt, net } = await armedRuntime(t, { envExtra: { SOL_JITO_MAX_BORROW_LAMPORTS: String(CAP_12) } });
  const res = await rt.runCycle({ candidates: [candidate()], jitoConfig: { ...JC } });
  assert.equal(res.results[0].status, "SENT", JSON.stringify(res.results[0], (k, v) => (typeof v === "bigint" ? String(v) : v)));
  const borrow = sentBorrow(net);
  assert.ok(borrow <= CAP_12, `sent borrow ${borrow} must stay <= the 12 SOL env cap (was 50 SOL before round 4)`);
  assert.ok(borrow > PRODUCER_BORROW, `the re-size still ran up to the cap (${borrow})`);
  assert.equal(rt.resizeLimits.maxBorrowLamports, CAP_12);
});

test("P1-1 repro: a LARGER per-call cap (40 SOL) cannot raise the runtime's 12 SOL env cap", async (t) => {
  const { rt, net } = await armedRuntime(t, { envExtra: { SOL_JITO_MAX_BORROW_LAMPORTS: String(CAP_12) } });
  const res = await rt.runCycle({ candidates: [candidate()], jitoConfig: { ...JC, maxBorrowLamports: 40n * SOL } });
  assert.equal(res.results[0].status, "SENT", JSON.stringify(res.results[0], (k, v) => (typeof v === "bigint" ? String(v) : v)));
  assert.ok(sentBorrow(net) <= CAP_12, `sent borrow ${sentBorrow(net)} > 12 SOL`);
});

test("P1-1: a SMALLER per-call cap still tightens the runtime cap; cfg.jitoConfig caps the runtime too (min of both)", async (t) => {
  const tighter = await armedRuntime(t, { envExtra: { SOL_JITO_MAX_BORROW_LAMPORTS: String(CAP_12) } });
  const r1 = await tighter.rt.runCycle({ candidates: [candidate()], jitoConfig: { ...JC, maxBorrowLamports: 11n * SOL } });
  assert.equal(r1.results[0].status, "SENT");
  assert.ok(sentBorrow(tighter.net) <= 11n * SOL);

  // Config-only cap (no runtime env key): cfg.jitoConfig.maxBorrowLamports bounds a cap-less runCycle.
  const cfgOnly = await armedRuntime(t, { cfgEnv: { SOL_JITO_MAX_BORROW_LAMPORTS: String(CAP_12) } });
  const r2 = await cfgOnly.rt.runCycle({ candidates: [candidate()], jitoConfig: { ...JC } });
  assert.equal(r2.results[0].status, "SENT");
  assert.ok(sentBorrow(cfgOnly.net) <= CAP_12, `config-only cap: sent ${sentBorrow(cfgOnly.net)}`);
  assert.equal(cfgOnly.rt.resizeLimits.maxBorrowLamports, CAP_12);

  // Env 20 SOL + config 12 SOL: neither raises the other's ceiling.
  const both = await armedRuntime(t, { envExtra: { SOL_JITO_MAX_BORROW_LAMPORTS: String(20n * SOL) }, cfgEnv: { SOL_JITO_MAX_BORROW_LAMPORTS: String(CAP_12) } });
  const r3 = await both.rt.runCycle({ candidates: [candidate()], jitoConfig: { ...JC } });
  assert.equal(r3.results[0].status, "SENT");
  assert.ok(sentBorrow(both.net) <= CAP_12, `env 20 + cfg 12: sent ${sentBorrow(both.net)}`);
  assert.equal(both.rt.resizeLimits.maxBorrowLamports, CAP_12);
});

test("P1-1: a malformed per-call cap is passed through and refused (INVALID_BORROW_CAP), never replaced by the runtime cap", async (t) => {
  const { rt, net } = await armedRuntime(t, { envExtra: { SOL_JITO_MAX_BORROW_LAMPORTS: String(CAP_12) } });
  const res = await rt.runCycle({ candidates: [candidate()], jitoConfig: { ...JC, maxBorrowLamports: "-5" } });
  assert.equal(res.results[0].status, "SKIPPED");
  assert.match(res.results[0].reason, /^INVALID_BORROW_CAP/);
  assert.equal(net.calls.sentBundles.length, 0);
  assert.equal(X.effectiveCycleBorrowCap(CAP_12, "12.5"), "12.5");
  assert.equal(X.effectiveCycleBorrowCap(CAP_12, undefined), CAP_12);
  assert.equal(X.effectiveCycleBorrowCap(null, null), null);
  assert.equal(X.effectiveCycleBorrowCap(CAP_12, 40n * SOL), CAP_12);
  assert.equal(X.effectiveCycleBorrowCap(CAP_12, 5n * SOL), 5n * SOL);
  assert.equal(X.effectiveCycleBorrowCap(null, 5n * SOL), 5n * SOL);
});

test("P1-1 repro: malformed env SOL_JITO_MAX_BORROW_LAMPORTS / SOL_JITO_RESIZE_BUDGET_MS refuse the armed preflight", async (t) => {
  for (const [key, bad] of [
    ["SOL_JITO_MAX_BORROW_LAMPORTS", "12.5"],
    ["SOL_JITO_MAX_BORROW_LAMPORTS", "1e10"],
    ["SOL_JITO_MAX_BORROW_LAMPORTS", "0"],
    ["SOL_JITO_MAX_BORROW_LAMPORTS", "12 SOL"],
    ["SOL_JITO_RESIZE_BUDGET_MS", "5"],
    ["SOL_JITO_RESIZE_BUDGET_MS", "400.5"],
  ]) {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-resize-r4-bad-"));
    t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
    let keyLoaded = false;
    await assert.rejects(
      X.createSolLiveRuntime({
        env: { ...ARMED_ENV, [key]: bad }, cfg: loadRunnerConfig(ENV0, { stateDir: dir }), fetchImpl: async () => { throw new Error("no network"); },
        signerLockDir: dir, haltPaths: [], keyLoader: () => { keyLoaded = true; throw new Error("must not load a key"); },
      }),
      (err) => err?.code === "ARMED_PREFLIGHT_REFUSED" && err.problems.some((p) => p.startsWith("SOL_LIVE_RISK_CONFIG_INVALID") && p.includes(key)),
      `${key}=${bad}`,
    );
    assert.equal(keyLoaded, false, "refused before the key is read");
  }
  // A malformed cfg.jitoConfig cap (direct runtime init with a hand-built cfg) refuses as well.
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-resize-r4-badcfg-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const cfg = loadRunnerConfig(ENV0, { stateDir: dir });
  for (const jitoConfig of [{ ...cfg.jitoConfig, maxBorrowLamports: "12.5" }, { ...cfg.jitoConfig, resizeBudgetMs: 5_000 }]) {
    await assert.rejects(
      X.createSolLiveRuntime({ env: { ...ARMED_ENV }, cfg: { ...cfg, jitoConfig }, signerLockDir: dir, haltPaths: [], keyLoader: () => { throw new Error("must not load a key"); } }),
      (err) => err?.code === "ARMED_PREFLIGHT_REFUSED" && err.problems.some((p) => p.startsWith("SOL_LIVE_RISK_CONFIG_INVALID")),
    );
  }
});

test("P1-1: runtime resize limits = min of env and cfg.jitoConfig; budget = per-call ?? runtime", () => {
  assert.deepEqual(X.resolveRuntimeResizeLimits({ env: {}, cfg: {} }), { maxBorrowLamports: null, resizeBudgetMs: null });
  assert.deepEqual(
    X.resolveRuntimeResizeLimits({ env: { SOL_JITO_MAX_BORROW_LAMPORTS: "20000000000", SOL_JITO_RESIZE_BUDGET_MS: "300" }, cfg: { jitoConfig: { maxBorrowLamports: CAP_12, resizeBudgetMs: 250 } } }),
    { maxBorrowLamports: CAP_12, resizeBudgetMs: 250 },
  );
  assert.deepEqual(
    X.resolveRuntimeResizeLimits({ env: { SOL_JITO_MAX_BORROW_LAMPORTS: " 5000000000 ", SOL_JITO_RESIZE_BUDGET_MS: "" }, cfg: { jitoConfig: { maxBorrowLamports: CAP_12 } } }),
    { maxBorrowLamports: 5n * SOL, resizeBudgetMs: null },
  );
  assert.throws(() => X.resolveRuntimeResizeLimits({ env: { SOL_JITO_MAX_BORROW_LAMPORTS: "-1" } }), RangeError);
  assert.throws(() => X.resolveRuntimeResizeLimits({ cfg: { jitoConfig: "x" } }), RangeError);
  // One parser everywhere: the executor re-exports the producer's, the runner's config uses it.
  assert.equal(X.parseMaxBorrowLamportsEnv, P.parseMaxBorrowLamportsEnv);
});

test("P1-1: the runtime budget (env) reaches the re-size when runCycle omits it; a per-call budget wins", async (t) => {
  // Quotes answer after 40 ms (one round trip = 2 sequential legs = ~80 ms). Runtime budget 50 ms: wave 2 can never start
  // (it needs elapsed * 2 <= budget). Per-call 1000 ms: wave 2 runs. Before round 4 the runtime env budget was ignored (400 ms
  // default), so the cap-less run made as many quotes as the per-call run.
  const slowQuotes = (fetchImpl) => async (url, init) => {
    if (String(url).includes("/quote")) await new Promise((r) => setTimeout(r, 40));
    return fetchImpl(url, init);
  };
  const quotes = (net) => net.calls.jupiter.filter((c) => c.path.endsWith("/quote")).length;
  // Quadratic impact (optimum ~35 SOL, inside the 1..50 SOL range) so a full search needs wave 2.
  const jupiter = () => linearNetJupiter({ impactK: 7_000_000_000_000n });
  const runtimeBudget = await armedRuntime(t, { envExtra: { SOL_JITO_RESIZE_BUDGET_MS: "50" }, wrapFetch: slowQuotes, jupiter: jupiter() });
  const a = await runtimeBudget.rt.runCycle({ candidates: [candidate()], jitoConfig: { ...JC } });
  const perCall = await armedRuntime(t, { envExtra: { SOL_JITO_RESIZE_BUDGET_MS: "50" }, wrapFetch: slowQuotes, jupiter: jupiter() });
  const b = await perCall.rt.runCycle({ candidates: [candidate()], jitoConfig: { ...JC, resizeBudgetMs: 1_000 } });
  assert.ok(["SENT", "SKIPPED", "REFUSED"].includes(a.results[0].status), JSON.stringify(a.results[0]));
  assert.equal(b.results[0].status, "SENT", JSON.stringify(b.results[0], (k, v) => (typeof v === "bigint" ? String(v) : v)));
  assert.ok(quotes(runtimeBudget.net) < quotes(perCall.net), `runtime 50 ms budget made ${quotes(runtimeBudget.net)} quotes, per-call 1000 ms made ${quotes(perCall.net)}`);
  assert.equal(runtimeBudget.rt.resizeLimits.resizeBudgetMs, 50);
});

// ---------------------------------------------------------------------------------------------------------------------
// P1-2: the producer searches only sizes the executor accepts
// ---------------------------------------------------------------------------------------------------------------------

const Q64 = 1n << 64n;
const HEAD = 310_000_102n;
const KAMINO_MAIN = "7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF";
const MIN_SQRT = 4_295_048_016n;

function isqrt(n) {
  if (n < 2n) return n;
  let x = n;
  let y = (x + 1n) / 2n;
  while (y < x) {
    x = y;
    y = (x + n / x) / 2n;
  }
  return x;
}

/** Deep single-range CLMM buy view (SOL in, JitoSOL out) at `dexPx` SOL per LST: a discount the producer searches to 50 SOL. */
const deepBuyView = (dexPx) => ({
  sqrtPriceX64: isqrt((Q64 * Q64 * ((SOL * SOL) / dexPx)) / SOL).toString(),
  liquidity: (1_000_000_000_000_000n).toString(),
  ticks: [],
  aToB: true,
  feePpm: "400",
  sqrtPriceLimitX64: (MIN_SQRT + 1n).toString(),
});

const deepDoc = () => ({
  schema: P.POOL_SNAPSHOT_SCHEMA,
  asOfMs: 1,
  slot: (HEAD - 1n).toString(),
  kaminoWsolReserve: { lendingMarket: KAMINO_MAIN, availableLiquidityLamports: (100_000n * SOL).toString(), flashLoanFeeSf: "0", referralFeeBps: "0", slot: (HEAD - 1n).toString() },
  lsts: [{
    lstSymbol: "JitoSOL",
    sanctum: { venue: "sanctum_infinity", navSolPerLst: "1162000000", unstakeFeeBp: "4", mintFeeBp: "4", reserveSolLamports: (2_500n * SOL).toString(), slot: (HEAD - 2n).toString() },
    pools: [{ dexVenue: "orca_whirlpool", kind: "clmm", slot: (HEAD - 1n).toString(), buy: deepBuyView(1_157_800_000n) }],
  }],
});

const fakeRpc = () => ({
  redactedUrls: ["https://rpc.fake-solana.test/"],
  async fetchChainHead() {
    return { slot: HEAD, blockHeight: 289_500_044n, blockhash: "FakeBlockhash1111111111111111111111111111111", lastValidBlockHeight: 289_500_194n, recentFeeSamples: 1, p50MicroLamportsPerCu: 0n, p75MicroLamportsPerCu: 25_000n };
  },
});

async function scanWith(t, env) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-resize-r4-scan-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const config = loadRunnerConfig(env, { stateDir: dir });
  const producer = P.createLiveOpportunityProducer({ source: P.createStaticPoolSnapshotSource(deepDoc()), config: P.loadProducerConfig(env), env });
  return runScanOnce({ env, config, rpcClient: fakeRpc(), opportunityProducer: producer, obligations: [] });
}

test("P1-2 repro: env 12 SOL cap + deep pool -> the producer emits an executable <= 12 SOL candidate (was 0 executable)", async (t) => {
  // Control: with no cap the deep pool searches past 12 SOL (so the cap is what bounds the size below).
  const uncapped = await scanWith(t, { ...ENV0 });
  assert.equal(uncapped.lstSummary.executableCount, 1);
  assert.ok(uncapped.lstSummary.best.borrowSolLamports > CAP_12, `control borrow ${uncapped.lstSummary.best.borrowSolLamports} must exceed 12 SOL`);

  const capped = await scanWith(t, { ...ENV0, SOL_JITO_MAX_BORROW_LAMPORTS: String(CAP_12) });
  assert.equal(capped.status.liveProducer.producedThisCycle, 1);
  assert.equal(capped.lstSummary.executableCount, 1, JSON.stringify(capped.lstSummary.results?.map((r) => r.reason)));
  const best = capped.lstSummary.best;
  assert.ok(best.borrowSolLamports <= CAP_12 && best.borrowSolLamports >= P.DEFAULT_PRODUCER_MIN_BORROW_LAMPORTS, `borrow ${best.borrowSolLamports}`);
});

test("P1-2: the producer clamps to min(producer max, operator env cap, jitoConfig cap) before the min-borrow check", () => {
  const doc = deepDoc();
  const base = P.loadProducerConfig({});
  assert.equal(base.operatorMaxBorrowLamports, null);
  const jc = { minProfitLamports: 50_000n, microLamportsPerCu: 25_000n };
  const run = (config, jitoConfig = jc) => P.produceFromSnapshot({ doc, headSlot: HEAD, config, jitoConfig });

  const opCfg = P.loadProducerConfig({ SOL_JITO_MAX_BORROW_LAMPORTS: String(CAP_12) });
  assert.equal(opCfg.operatorMaxBorrowLamports, CAP_12);
  const op = run(opCfg);
  assert.equal(op.producedCount, 1);
  assert.ok(op.lstOpportunities[0].borrowSolLamports <= CAP_12);
  assert.equal(op.lstOpportunities[0].producer.borrowRange.max, CAP_12, "the executor's re-size range is the clamped one");

  const viaJitoConfig = run(base, { ...jc, maxBorrowLamports: 7n * SOL });
  assert.equal(viaJitoConfig.producedCount, 1);
  assert.ok(viaJitoConfig.lstOpportunities[0].borrowSolLamports <= 7n * SOL);
  // Neither source raises the other: operator 12 SOL + jitoConfig 40 SOL -> 12 SOL.
  const both = run(opCfg, { ...jc, maxBorrowLamports: 40n * SOL });
  assert.ok(both.lstOpportunities[0].borrowSolLamports <= CAP_12);

  // A legal cap below minBorrowLamports does not fail startup; the pair refuses with a clear reason, nothing is emitted.
  const tiny = P.loadProducerConfig({ SOL_JITO_MAX_BORROW_LAMPORTS: "500000000" });
  assert.equal(tiny.operatorMaxBorrowLamports, 500_000_000n);
  const none = run(tiny);
  assert.equal(none.producedCount, 0);
  assert.ok(none.rejections.counts.BORROW_CAP_BELOW_MIN_BORROW >= 1, JSON.stringify(none.rejections.counts));
  // A malformed jitoConfig cap refuses the pair (never searched unbounded).
  const bad = run(base, { ...jc, maxBorrowLamports: "12.5" });
  assert.equal(bad.producedCount, 0);
  assert.ok(bad.rejections.counts.INVALID_PRODUCER_CONFIG >= 1);
  // Malformed operator env refuses the producer config (startup).
  for (const v of ["12.5", "1e10", "0", "-1", "12 SOL"]) {
    assert.throws(() => P.loadProducerConfig({ SOL_JITO_MAX_BORROW_LAMPORTS: v }), RangeError, v);
  }
});

test("P1-2: the 3-hop producer search is clamped to the operator cap as well", () => {
  const reserve = { lendingMarket: KAMINO_MAIN, availableLiquidityLamports: 100_000n * SOL, flashLoanFeeSf: 0n, referralFeeBps: 0n };
  const opCfg = P.loadProducerConfig({ SOL_JITO_MAX_BORROW_LAMPORTS: String(CAP_12) });
  assert.deepEqual(P.producerSearchMaxBorrow({ config: opCfg, reserve }), { ok: true, maxBorrow: CAP_12 });
  assert.deepEqual(P.producerSearchMaxBorrow({ config: P.loadProducerConfig({}), jitoConfig: { maxBorrowLamports: 3n * SOL }, reserve }), { ok: true, maxBorrow: 3n * SOL });
  assert.deepEqual(P.producerSearchMaxBorrow({ config: opCfg, reserve: { ...reserve, availableLiquidityLamports: 5n * SOL } }), { ok: true, maxBorrow: 5n * SOL });
  assert.equal(P.producerSearchMaxBorrow({ config: opCfg, reserve: { ...reserve, availableLiquidityLamports: SOL / 2n } }).reason, "KLEND_LIQUIDITY_BELOW_MIN_BORROW");
  // evaluateTriangularCycle goes through the same helper: a cap below the minimum refuses the cycle before any search.
  const cycle = { id: "tri-r4", tokens: ["WSOL", "JitoSOL", "mSOL", "WSOL"], hops: [
    { poolKey: "a", venue: "orca_whirlpool", from: "WSOL", to: "JitoSOL", type: "clmm", slot: HEAD - 1n, computeUnits: 100_000n },
    { poolKey: "b", venue: "orca_whirlpool", from: "JitoSOL", to: "mSOL", type: "clmm", slot: HEAD - 1n, computeUnits: 100_000n },
    { poolKey: "c", venue: "orca_whirlpool", from: "mSOL", to: "WSOL", type: "clmm", slot: HEAD - 1n, computeUnits: 100_000n },
  ] };
  const r = P.evaluateTriangularCycle({ cycle, reserve, snapshotSlot: HEAD - 1n, headSlot: HEAD, config: P.loadProducerConfig({ SOL_JITO_MAX_BORROW_LAMPORTS: "1" }), jitoConfig: {} });
  assert.equal(r.ok, false);
  assert.equal(r.reason, "BORROW_CAP_BELOW_MIN_BORROW");
});

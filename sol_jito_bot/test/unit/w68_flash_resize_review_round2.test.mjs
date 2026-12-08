// W68 PR #766 fix round 2 (lane-b): cross-vendor review findings on the execution-time flash re-size.
//   P1-1 caps: runCycle forwards jitoConfig.maxBorrowLamports; the FINAL borrow of every path is bounded (BORROW_EXCEEDS_CAP /
//        KLEND_INSUFFICIENT_LIQUIDITY); malformed live liquidity refuses; the scanner caps and clamps producer candidates.
//   P1-2 slots + budget: leg slot parity, no winner older than the newest observed slot, 2-hop minContextSlot pin, probes
//        aborted at the budget, swap-instructions in parallel.
//   P1-3 quote cap + 429: <= 16 quotes, tip share checked on whatever is built, HTTP 429 short-circuits (client cooldown,
//        "stop" classification).
// Fix round 3 (end of file): every observed contextSlot counts (a newer leg-1 slot whose leg 2 then fails still makes an older
//   winner stale: Run A no-route 400, Run B budget abort); a producer candidate without borrowRange is still held to 50 SOL;
//   SOL_JITO_MAX_BORROW_LAMPORTS / SOL_JITO_RESIZE_BUDGET_MS are parsed strictly; the 400 ms default runs wave 2 at 75 ms/quote.
// Throwaway keypairs, in-memory fakes only; nothing here can reach a network.

import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import * as S from "../../sol_live_tx_signer.mjs";
import * as X from "../../sol_live_executor.mjs";
import { DEFAULT_PRODUCER_MAX_BORROW_LAMPORTS } from "../../live_opportunity_producer.mjs";
import * as Scanner from "../../lst_clmm_scanner.mjs";

const { SAMPLE_LST_CLMM_OPPORTUNITIES, evaluateLstClmmArb } = Scanner;
import { classifyLiveResult, loadRunnerConfig } from "../../sol_jito_runner.mjs";
import { FAKE_FALLBACK_RPC_URL, FAKE_JUPITER_BASE, FAKE_RPC_URL, createFakeSolanaNetwork, pubkeyFor, tokenAccountData } from "../helpers/fake_solana_network.mjs";

const SEED = crypto.createHash("sha256").update("w68-flash-resize-round2-throwaway-seed").digest();
const SIGNER = S.solanaSignerFromSeed(SEED);
const PAYER = SIGNER.publicKey;
const WSOL_ATA = S.getAssociatedTokenAddress({ owner: PAYER, mint: S.WSOL_MINT });
const JITOSOL = "J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn";
const POOL = pubkeyFor("w68-resize-r2-orca-pool");
const SOL = 1_000_000_000n;
const FEE = 5_000n;
const MIN_PROFIT = 50_000n;
const TIP = 60_000n;
const SLOT = 310_000_100;
const PRODUCER_BORROW = 10n * SOL;
const RANGE = Object.freeze({ min: 1n * SOL, max: 50n * SOL, step: 10_000_000n });
const IMPACT_K = 7_000_000_000_000n;
const ENV = {
  SOL_JITO_KLEND_LENDING_MARKET_AUTHORITY: pubkeyFor("klend-lma"),
  SOL_JITO_KLEND_WSOL_RESERVE: pubkeyFor("klend-wsol-reserve"),
  SOL_JITO_KLEND_WSOL_LIQUIDITY_SUPPLY: pubkeyFor("klend-wsol-supply"),
  SOL_JITO_KLEND_WSOL_FEE_RECEIVER: pubkeyFor("klend-wsol-fee"),
};

const sleep = (ms, signal) =>
  new Promise((resolve, reject) => {
    if (!ms) return resolve();
    const t = setTimeout(resolve, ms);
    signal?.addEventListener?.("abort", () => {
      clearTimeout(t);
      reject(Object.assign(new Error("aborted"), { name: "AbortError" }));
    }, { once: true });
  });

/** Leg 2 (LST -> WSOL) out for a LST input: `edgeBp` minus a quadratic impact (impactK = null: linear). */
const impactOut = ({ edgeBp = 100n, impactK = IMPACT_K } = {}) => (a) => (a * (10_000n + edgeBp)) / 10_000n - (impactK === null ? 0n : (a * a) / impactK);

/**
 * Fake Jupiter as a fetch: WSOL -> LST is 1:1, LST -> WSOL is `leg2Out(lstIn)`. `slotFor(q, i)` is the quote's
 * contextSlot (i = quote call index; null omits it), `delayMs(q)` delays a quote (aborts on the request signal),
 * `status(q, i)` can answer 429. Counts quotes, swap-instructions calls and their peak concurrency.
 */
function fakeJupiterFetch({ leg2Out = impactOut(), slotFor = () => SLOT, delayMs = () => 0, swapDelayMs = 0, status = () => 200 } = {}) {
  const stats = { quotes: 0, quoteAmounts: [], swaps: 0, swapsInFlight: 0, maxSwapsInFlight: 0, slots: [] };
  const ro = (pubkey) => ({ pubkey, isSigner: false, isWritable: false });
  const json = (body, code = 200, headers = {}) => new Response(JSON.stringify(body), { status: code, headers: { "content-type": "application/json", ...headers } });
  const fetchImpl = async (url, init = {}) => {
    const u = new URL(String(url));
    assert.ok(u.href.startsWith(FAKE_JUPITER_BASE), `unexpected fetch ${u.href}`);
    if (u.pathname.endsWith("/quote")) {
      const q = Object.fromEntries(u.searchParams);
      const i = stats.quotes++;
      stats.quoteAmounts.push(BigInt(q.amount));
      const code = status(q, i);
      if (code === 429) return json({ error: "rate limited" }, 429, { "retry-after": "2" });
      // Round 3: a slot can be observed on a leg whose answer is then an error (e.g. HTTP 400 no route at this size).
      if (code !== 200) {
        await sleep(delayMs(q, i), init.signal);
        return json({ error: "no route" }, code);
      }
      await sleep(delayMs(q, i), init.signal);
      const a = BigInt(q.amount);
      const out = q.inputMint === S.WSOL_MINT ? a : leg2Out(a);
      const slot = slotFor(q, i);
      if (slot !== null) stats.slots.push(slot);
      return json({
        inputMint: q.inputMint, outputMint: q.outputMint, inAmount: String(a), outAmount: String(out), swapMode: "ExactIn", platformFee: null,
        ...(slot === null ? {} : { contextSlot: slot }),
        otherAmountThreshold: String((out * (10_000n - BigInt(q.slippageBps))) / 10_000n), slippageBps: Number(q.slippageBps),
        routePlan: [{ swapInfo: { ammKey: POOL, label: "Whirlpool", inputMint: q.inputMint, outputMint: q.outputMint }, percent: 100 }],
      });
    }
    if (u.pathname.endsWith("/swap-instructions")) {
      stats.swaps += 1;
      stats.swapsInFlight += 1;
      stats.maxSwapsInFlight = Math.max(stats.maxSwapsInFlight, stats.swapsInFlight);
      try {
        await sleep(swapDelayMs, init.signal);
        const q = JSON.parse(init.body).quoteResponse;
        const tail = Buffer.alloc(19);
        tail.writeBigUInt64LE(BigInt(q.inAmount), 0);
        tail.writeBigUInt64LE(BigInt(q.outAmount), 8);
        tail.writeUInt16LE(q.slippageBps, 16);
        const ata = (mint) => S.getAssociatedTokenAddress({ owner: PAYER, mint });
        const accounts = [ro(S.SPL_TOKEN_PROGRAM_ID), { pubkey: PAYER, isSigner: true, isWritable: false }, { pubkey: ata(q.inputMint), isSigner: false, isWritable: true },
          { pubkey: ata(q.outputMint), isSigner: false, isWritable: true }, ro(S.JUPITER_V6_PROGRAM_ID), ro(q.outputMint), ro(S.JUPITER_V6_PROGRAM_ID),
          ro(pubkeyFor("w68-jup-event-authority")), ro(S.JUPITER_V6_PROGRAM_ID), { pubkey: POOL, isSigner: false, isWritable: true }];
        const data = Buffer.concat([S.anchorDiscriminator("route"), Buffer.from([1, 0, 0, 0, 17, 1, 100, 0, 1]), tail]).toString("base64");
        return json({ swapInstruction: { programId: S.JUPITER_V6_PROGRAM_ID, accounts, data }, setupInstructions: [], addressLookupTableAddresses: [] });
      } finally {
        stats.swapsInFlight -= 1;
      }
    }
    return json({ error: "unknown path" }, 404);
  };
  return { fetchImpl, stats };
}

const liquidityReader = (lamports = 100n * SOL) => async () => ({ flashLoanFeeSf: 0n, availableLiquidityLamports: lamports });

const candidate = (extra = {}) => ({
  kind: "SOL_LST_CLMM_ARB", opportunityId: `w68-r2-${crypto.randomUUID().slice(0, 8)}`, executable: true, lstMint: JITOSOL, dexVenue: "orca_whirlpool",
  direction: "CLMM_BUY_LST_SANCTUM_UNSTAKE", borrowSolLamports: PRODUCER_BORROW, netProfitLamports: 1n, jito: { optimalTipLamports: TIP },
  producer: { borrowRange: { ...RANGE } }, ...extra,
});

function borrowOf(ixs) {
  const borrowIx = ixs.find((ix) => ix.programId === S.KLEND_PROGRAM_ID);
  return Buffer.from(borrowIx.data).readBigUInt64LE(8);
}

/** Resolves and builds one plan against the fake Jupiter fetch; returns `{ built, err, stats, ms }` (never throws). */
async function buildPlan({ cand = candidate(), jup = fakeJupiterFetch(), cfg = {}, nowFn = undefined } = {}) {
  const jupiter = X.createJupiterSwapClient({ baseUrl: FAKE_JUPITER_BASE, fetchImpl: jup.fetchImpl, ...(nowFn ? { nowFn } : {}) });
  const plan = X.resolveSolExecution(cand, {
    rpc: null, jupiter, klendWsol: X.readKlendWsolReserveConfig(ENV),
    cfg: { minProfitLamports: MIN_PROFIT, flashFeeBps: "0", slippageBps: 30n, microLamportsPerCu: 0n, klendFlashFeeReader: liquidityReader(), ...cfg },
  });
  assert.equal(plan.ok, true, String(plan.reason));
  const t0 = performance.now();
  try {
    const built = await plan.build({ payer: PAYER, tipAccount: S.JITO_TIP_ACCOUNTS[0] });
    return { built, err: null, stats: jup.stats, ms: performance.now() - t0, jupiter, plan };
  } catch (err) {
    return { built: null, err, stats: jup.stats, ms: performance.now() - t0, jupiter, plan };
  }
}

/** Armed runtime on the fake network (simulation credits the WSOL leg), with a fake Jupiter answering inside it. */
async function armedRuntime(t, { jupiter, klendFlashFeeReader = liquidityReader() }) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-resize-r2-"));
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
  const env = {
    SOL_JITO_LIVE_ARMED: "1", APEX_SOL_PRIVATE_KEY: JSON.stringify([...SEED, ...SIGNER.publicKeyBytes]),
    SOL_RPC_PRIMARY_URL: FAKE_RPC_URL, SOL_RPC_FALLBACK_URL: FAKE_FALLBACK_RPC_URL,
    SOL_JITO_BLOCK_ENGINE_REGIONS: "frankfurt", SOL_JITO_JUPITER_API_URL: FAKE_JUPITER_BASE, SOL_JITO_KLEND_FLASH_FEE_BPS: "0", SOL_JITO_LIVE_SLIPPAGE_BPS: "30", ...ENV,
  };
  const rt = await X.createSolLiveRuntime({ env, cfg: loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: dir }), fetchImpl: net.fetch, signerLockDir: dir, haltPaths: [], klendFlashFeeReader });
  t.after(() => rt.release());
  return { rt, net };
}

/** Synchronous Jupiter for createFakeSolanaNetwork: linear edge (net grows with size, so a search runs into its cap). */
const linearNetJupiter = () => {
  return {
    quote: (q) => {
      // WSOL -> LST 1:1, LST -> WSOL +100 bp.
      const a = BigInt(q.amount);
      const out = q.inputMint === S.WSOL_MINT ? a : (a * 10_100n) / 10_000n;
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
  };
};

// ---------------------------------------------------------------------------------------------------------------------
// P1-1 caps
// ---------------------------------------------------------------------------------------------------------------------

test("P1-1a: an armed runCycle honours jitoConfig.maxBorrowLamports (forwarded to the executor, bounds the re-size)", async (t) => {
  const { rt, net } = await armedRuntime(t, { jupiter: linearNetJupiter() });
  const res = await rt.runCycle({ candidates: [candidate()], jitoConfig: { minProfitLamports: MIN_PROFIT, microLamportsPerCu: 0n, maxBorrowLamports: 12n * SOL } });
  assert.equal(res.results[0].status, "SENT", JSON.stringify(res.results[0]));
  const tx = S.decodeV0Transaction(net.calls.sentBundles[0].txs[0]);
  const borrow = borrowOf(tx.message.compiledInstructions.map((c) => ({ programId: tx.message.staticAccountKeys[c.programIdIndex], data: c.data })));
  assert.ok(borrow <= 12n * SOL, `sent borrow ${borrow} must stay <= the 12 SOL cap`);
  assert.ok(borrow > PRODUCER_BORROW, `the re-size still ran up to the cap (${borrow})`);
});

test("P1-1b: every fallback path is bounded on the FINAL borrow (cap, 50 SOL re-size cap, live KLend liquidity)", async () => {
  // Tampered range 60..200 SOL with an 80 SOL producer size: the range is empty under the 50 SOL cap -> refused, not 80 SOL.
  const tampered = await buildPlan({ jup: fakeJupiterFetch({ leg2Out: impactOut({ impactK: null }) }), cand: candidate({ borrowSolLamports: 80n * SOL, producer: { borrowRange: { min: 60n * SOL, max: 200n * SOL, step: SOL } } }) });
  assert.equal(tampered.err?.code, "BORROW_EXCEEDS_CAP", String(tampered.err ?? `built ${tampered.built && borrowOf(tampered.built.instructions)}`));
  // A malformed range keeps the producer's size, which is still held to the 50 SOL cap.
  const malformed = await buildPlan({ jup: fakeJupiterFetch({ leg2Out: impactOut({ impactK: null }) }), cand: candidate({ borrowSolLamports: 80n * SOL, producer: { borrowRange: { min: "x", max: 1n, step: 1n } } }) });
  assert.equal(malformed.err?.code, "BORROW_EXCEEDS_CAP", String(malformed.err ?? `built ${malformed.built && borrowOf(malformed.built.instructions)}`));
  // Re-size off: the operator's cap and the live liquidity still bound the producer's size.
  const capped = await buildPlan({ jup: fakeJupiterFetch({ leg2Out: impactOut({ impactK: null }) }), cfg: { resizeBorrow: false, maxBorrowLamports: 5n * SOL } });
  assert.equal(capped.err?.code, "BORROW_EXCEEDS_CAP");
  const shallow = await buildPlan({ jup: fakeJupiterFetch({ leg2Out: impactOut({ impactK: null }) }), cfg: { resizeBorrow: false, klendFlashFeeReader: liquidityReader(5n * SOL) } });
  assert.equal(shallow.err?.code, "KLEND_INSUFFICIENT_LIQUIDITY");
  // No producer range at all (a scanner candidate): same ceiling.
  const plain = await buildPlan({ cand: candidate({ producer: undefined }), cfg: { klendFlashFeeReader: liquidityReader(5n * SOL) } });
  assert.equal(plain.err?.code, "KLEND_INSUFFICIENT_LIQUIDITY");
  // Re-size on with cap 5 SOL and 5 SOL of liquidity: the search stays inside and a size <= 5 SOL is built.
  const inside = await buildPlan({ cfg: { maxBorrowLamports: 5n * SOL, klendFlashFeeReader: liquidityReader(5n * SOL) } });
  assert.equal(inside.err, null, String(inside.err));
  assert.ok(borrowOf(inside.built.instructions) <= 5n * SOL);
  // Never a quote above the ceiling.
  assert.ok(inside.stats.quoteAmounts.every((a) => a <= 5n * SOL), "no quote above the ceiling");
  // A malformed operator cap refuses the plan (never ignored).
  const badCap = X.resolveSolExecution(candidate(), { rpc: null, jupiter: X.createJupiterSwapClient({ baseUrl: FAKE_JUPITER_BASE, fetchImpl: fakeJupiterFetch().fetchImpl }),
    klendWsol: X.readKlendWsolReserveConfig(ENV), cfg: { minProfitLamports: MIN_PROFIT, flashFeeBps: "0", maxBorrowLamports: "-5" } });
  assert.equal(badCap.ok, false);
  assert.match(badCap.reason, /^INVALID_BORROW_CAP/);
});

test("P1-1b scanner: producer candidates are capped at 50 SOL and their borrowRange is validated and clamped, never forwarded verbatim", () => {
  assert.equal(Scanner.LIVE_PRODUCER_BORROW_CAP_LAMPORTS, DEFAULT_PRODUCER_MAX_BORROW_LAMPORTS, "scanner cap = producer default = executor re-size cap");
  assert.equal(Scanner.LIVE_PRODUCER_BORROW_CAP_LAMPORTS, X.RESIZE_MAX_BORROW_LAMPORTS);
  const base = { ...SAMPLE_LST_CLMM_OPPORTUNITIES[0], borrowSolLamports: 40n * SOL };
  const ok = evaluateLstClmmArb({ ...base, producer: { snapshotSlot: 1, borrowRange: { min: SOL, max: 200n * SOL, step: SOL } } }, {});
  assert.equal(ok.executable, true, ok.reason);
  assert.equal(ok.producer.borrowRange.max, 50n * SOL, "range clamped to the cap");
  const over = evaluateLstClmmArb({ ...base, borrowSolLamports: 80n * SOL, producer: { borrowRange: { min: 60n * SOL, max: 200n * SOL, step: SOL } } }, {});
  assert.equal(over.executable, false);
  assert.ok(["BORROW_EXCEEDS_CAP", "INVALID_LST_ARB_INPUT"].includes(over.reason), over.reason);
  const big = evaluateLstClmmArb({ ...base, borrowSolLamports: 80n * SOL, producer: { borrowRange: { min: SOL, max: 200n * SOL, step: SOL } } }, {});
  assert.equal(big.reason, "BORROW_EXCEEDS_CAP");
  const bad = evaluateLstClmmArb({ ...base, producer: { borrowRange: { min: "x", max: SOL, step: SOL } } }, {});
  assert.equal(bad.reason, "INVALID_LST_ARB_INPUT");
  // The operator's cap bounds every candidate (with or without a producer).
  const cfgCap = evaluateLstClmmArb(base, { maxBorrowLamports: 5n * SOL });
  assert.equal(cfgCap.reason, "BORROW_EXCEEDS_CAP");
});

test("P1-1c: present but malformed live KLend liquidity refuses the build (fail closed), it never removes the bound", async () => {
  const { createSnapshotKlendFlashFeeReader } = await import("../../sol_jito_runner.mjs");
  const { POOL_SNAPSHOT_SCHEMA } = await import("../../live_opportunity_producer.mjs");
  const reserve = ENV.SOL_JITO_KLEND_WSOL_RESERVE;
  for (const bad of ["-1", "NaN", "1.5", "abc"]) {
    const doc = { schema: POOL_SNAPSHOT_SCHEMA, asOfMs: 1_000, slot: 100,
      kaminoWsolReserve: { address: reserve, lendingMarket: X.KAMINO_MAIN_MARKET, flashLoanFeeSf: "0", slot: 100, availableLiquidityLamports: bad } };
    const reader = createSnapshotKlendFlashFeeReader({ latestSnapshot: () => doc, maxAgeMs: 2_000, nowFn: () => 1_000 });
    const r = await buildPlan({ cfg: { klendFlashFeeReader: reader } });
    assert.equal(r.err?.code, "KLEND_LIQUIDITY_TELEMETRY_INVALID", `${bad}: ${String(r.err ?? "built")}`);
  }
});

// ---------------------------------------------------------------------------------------------------------------------
// P1-2 slots, budget, parallel swap-instructions
// ---------------------------------------------------------------------------------------------------------------------

test("P1-2: split legs (15-slot skew) or a missing contextSlot refuse; a 2-hop plan pins minContextSlot to its legs", async () => {
  const split = fakeJupiterFetch({ slotFor: (q) => (q.inputMint === S.WSOL_MINT ? SLOT : SLOT + 15) });
  const noResize = await buildPlan({ cand: candidate({ producer: undefined }), jup: split });
  assert.equal(noResize.err?.code, "QUOTE_SLOT_SPLIT", String(noResize.err ?? "built"));
  const resized = await buildPlan({ jup: fakeJupiterFetch({ slotFor: (q) => (q.inputMint === S.WSOL_MINT ? SLOT : SLOT + 15) }) });
  assert.ok(resized.err, "every round trip split -> nothing usable");
  const missing = await buildPlan({ cand: candidate({ producer: undefined }), jup: fakeJupiterFetch({ slotFor: () => null }) });
  assert.equal(missing.err?.code, "QUOTE_SLOT_MISSING");
  // One slot of skew is tolerated, and the plan pins the newer leg's slot.
  const ok = await buildPlan({ cand: candidate({ producer: undefined }), jup: fakeJupiterFetch({ slotFor: (q) => (q.inputMint === S.WSOL_MINT ? SLOT : SLOT + 1) }) });
  assert.equal(ok.err, null, String(ok.err));
  assert.equal(ok.built.minContextSlot, BigInt(SLOT + 1));
});

test("P1-2: a wave-1 winner older than the newest observed slot never wins; the built legs are fresh", async () => {
  // Net peaks exactly at the producer's size, so the old search kept the producer's t=0 quote even after later quotes saw a
  // newer slot. Quotes after the first wave answer 5 slots later.
  const lstAt = (b) => (b * 9_970n) / 10_000n;
  const peak = lstAt(PRODUCER_BORROW);
  const leg2Out = (a) => (a * 10_100n) / 10_000n - (a > peak ? a - peak : peak - a) / 40n;
  let firstWaveQuotes = null;
  const jup = fakeJupiterFetch({ leg2Out, slotFor: (_q, i) => (firstWaveQuotes !== null && i >= firstWaveQuotes ? SLOT + 5 : SLOT) });
  // Mark the wave boundary once the first wave's 8 quotes are issued.
  const inner = jup.fetchImpl;
  jup.fetchImpl = async (url, init) => {
    if (String(url).includes("/quote") && jup.stats.quotes === 8 && firstWaveQuotes === null) firstWaveQuotes = 8;
    return inner(url, init);
  };
  const r = await buildPlan({ jup, cfg: { resizeNowFn: () => 0 } });
  assert.equal(r.err, null, String(r.err));
  assert.ok(r.stats.slots.includes(SLOT + 5), "a later wave observed the newer slot");
  assert.equal(r.built.minContextSlot, BigInt(SLOT + 5), "the built legs are priced at the newest slot");
});

test("P1-2: the budget bounds in-flight probes (aborted at the deadline) and swap-instructions run in parallel", async () => {
  // Probes take 2 s per quote; the producer's own round trip is fast. Budget 250 ms: probes are aborted, the build goes on.
  const jup = fakeJupiterFetch({ delayMs: (q) => (BigInt(q.amount) === PRODUCER_BORROW || q.inputMint !== S.WSOL_MINT ? 5 : 2_000), swapDelayMs: 60 });
  const r = await buildPlan({ jup, cfg: { resizeBudgetMs: 250 } });
  assert.equal(r.err, null, String(r.err));
  assert.ok(r.ms < 1_000, `build took ${Math.round(r.ms)} ms; probes must not outlive the 250 ms budget`);
  assert.equal(borrowOf(r.built.instructions), PRODUCER_BORROW);
  assert.equal(r.stats.maxSwapsInFlight, 2, "both swap-instructions calls in flight together");
});

// ---------------------------------------------------------------------------------------------------------------------
// P1-3 quote cap, tip share, 429
// ---------------------------------------------------------------------------------------------------------------------

test("P1-3: nothing feasible -> <= 16 quotes, no re-quote of the producer's size, and the #748 tip-share cap refuses the build", async () => {
  // Linear 100 bp edge, a narrow range around 10 SOL and a tip at ~86 % of the surplus: the floor holds, the tip share does not.
  const surplus10 = (lst) => (lst * 10_100n) / 10_000n;
  const out = surplus10((PRODUCER_BORROW * 9_970n) / 10_000n);
  const tip = ((out - PRODUCER_BORROW - FEE) * 86n) / 100n;
  const jup = fakeJupiterFetch({ leg2Out: impactOut({ impactK: null }) });
  const r = await buildPlan({ jup, cand: candidate({ jito: { optimalTipLamports: tip }, producer: { borrowRange: { min: 9_900_000_000n, max: 10_100_000_000n, step: 10_000_000n } } }) });
  assert.equal(r.err?.code, "TIP_SHARE_EXCEEDS_CAP", String(r.err ?? "built"));
  assert.ok(r.stats.quotes <= 2 * X.DEFAULT_RESIZE_MAX_EVALUATIONS, `${r.stats.quotes} quotes`);
  // Same tip, no re-size: the tip share is enforced on the plain build too.
  const plain = await buildPlan({ jup: fakeJupiterFetch({ leg2Out: impactOut({ impactK: null }) }), cand: candidate({ producer: undefined, jito: { optimalTipLamports: tip } }) });
  assert.equal(plain.err?.code, "TIP_SHARE_EXCEEDS_CAP");
  assert.equal(plain.stats.quotes, 2);
});

test("P1-3: HTTP 429 short-circuits the search, cools the client down (Retry-After) and stops the candidate walk", async () => {
  let clock = 1_000_000;
  const nowFn = () => clock;
  const jup = fakeJupiterFetch({ status: () => 429 });
  const r = await buildPlan({ jup, nowFn });
  assert.equal(r.err?.code, "JUPITER_RATE_LIMITED", String(r.err ?? "built"));
  assert.ok(r.stats.quotes <= 4, `${r.stats.quotes} requests into an active 429`);
  // Inside the Retry-After window the client sends nothing.
  const before = jup.stats.quotes;
  await assert.rejects(
    r.jupiter.quote({ inputMint: S.WSOL_MINT, outputMint: JITOSOL, amount: SOL, slippageBps: 30n }),
    { code: "JUPITER_RATE_LIMITED" },
  );
  assert.equal(jup.stats.quotes, before, "no request during the cooldown");
  clock += 2_001;
  await assert.rejects(r.jupiter.quote({ inputMint: S.WSOL_MINT, outputMint: JITOSOL, amount: SOL, slippageBps: 30n }), { code: "JUPITER_RATE_LIMITED" });
  assert.equal(jup.stats.quotes, before + 1, "after Retry-After the client asks again");
  // The runner stops its top-K walk on a build-stage 429 / transport failure; a no-route 4xx stays candidate-local.
  assert.equal(classifyLiveResult({ status: "REFUSED", stage: "build", reason: "JUPITER_RATE_LIMITED" }), "stop");
  assert.equal(classifyLiveResult({ status: "REFUSED", stage: "build", reason: "JUPITER_TRANSPORT_ERROR" }), "stop");
  assert.equal(classifyLiveResult({ status: "REFUSED", stage: "build", reason: "JUPITER_HTTP_400" }), "next");
  assert.equal(classifyLiveResult({ status: "REFUSED", stage: "build", reason: "PROFIT_FLOOR_UNREACHABLE" }), "next");
});

test("follow-up: when the probes are infeasible but the producer's size is, the second wave searches around the producer", async () => {
  // Feasible only in [36, 46] SOL with the best net at 42 SOL; producer 40 SOL sits above both golden points (19.7 / 31.3 SOL),
  // which are infeasible: the old contraction moved to [1, 31.3] SOL, away from the only feasible region.
  const producer = 40n * SOL;
  const score = (b) => (b >= 36n * SOL && b <= 46n * SOL ? 1_000_000n - (b > 42n * SOL ? b - 42n * SOL : 42n * SOL - b) / 10_000n : null);
  const r = await X.resizeFlashBorrow({ producerBorrow: producer, lo: RANGE.min, hi: RANGE.max, step: RANGE.step, nowFn: () => 0,
    evaluate: async (b) => ({ score: score(b) }) });
  assert.equal(r.reason, "RESIZED");
  assert.ok(r.borrowLamports > producer && r.borrowLamports <= 46n * SOL, `moved toward the feasible peak: ${r.borrowLamports}`);
});

test("latency: wave-1 probes may finish alongside a slow producer round trip (no extra latency), later ones abort at the budget", async () => {
  // Every round trip takes 150 ms against a 60 ms budget: the producer's own round trip is needed anyway, so the probes
  // running beside it are kept, and the search does not start a second wave it could not finish.
  const gain = (b) => (b * 697n) / 100_000n - ((b * 997n) / 1_000n) ** 2n / IMPACT_K;
  const t0 = performance.now();
  const r = await X.resizeFlashBorrow({ producerBorrow: PRODUCER_BORROW, lo: RANGE.min, hi: RANGE.max, step: RANGE.step, budgetMs: 60,
    evaluate: async (b, { signal }) => {
      await sleep(150, signal);
      return { score: gain(b) };
    } });
  const ms = performance.now() - t0;
  assert.equal(r.reason, "RESIZED", "a wave-1 probe beat the producer's size");
  assert.equal(r.waves, 1);
  assert.equal(r.evaluations, 4);
  assert.ok(ms < 400, `${Math.round(ms)} ms: about one round trip, not two`);
});

// ---------------------------------------------------------------------------------------------------------------------
// Fix round 3 (Gemini round-2 review at 0bd8dcc9)
// ---------------------------------------------------------------------------------------------------------------------

/** Producer's own round trip: leg 1 borrows PRODUCER_BORROW (1:1), leg 2 sells leg 1's 30 bp minimum out. */
const PRODUCER_LEG2_IN = (PRODUCER_BORROW * 9_970n) / 10_000n;
const isProducerQuote = (q) => BigInt(q.amount) === (q.inputMint === S.WSOL_MINT ? PRODUCER_BORROW : PRODUCER_LEG2_IN);

test("round 3 P1-2 Run A: a probe whose leg 1 saw a newer slot and whose leg 2 then failed (HTTP 400) makes the producer's old round trip stale", async () => {
  // Producer round trip priced at SLOT; every probe's leg 1 answers at SLOT + 8, its leg 2 has no route (HTTP 400).
  const jup = fakeJupiterFetch({ slotFor: (q) => (isProducerQuote(q) ? SLOT : SLOT + 8), status: (q) => (isProducerQuote(q) || q.inputMint === S.WSOL_MINT ? 200 : 400) });
  const r = await buildPlan({ jup });
  // Before the fix: built at minContextSlot 310000100 although 310000108 had been observed.
  assert.equal(r.built, null, `must not build the 8-slot-stale round trip (built minContextSlot ${r.built?.minContextSlot})`);
  assert.equal(r.err?.code, "QUOTE_SLOT_STALE", String(r.err));
  assert.ok(r.stats.slots.includes(SLOT + 8), "the newer slot was observed");
  assert.ok(r.stats.quotes <= 2 * X.DEFAULT_RESIZE_MAX_EVALUATIONS, `${r.stats.quotes} quotes`);
  // The one re-quote of the stale winner is at the producer's size (and, here, still stale -> refused).
  assert.equal(r.stats.quoteAmounts.filter((a) => a === PRODUCER_BORROW).length, 2, "exactly one re-quote of the stale winner");

  // When the re-quote answers at the newer slot, the fresh legs are built and pinned to it.
  let producerQuotes = 0;
  const jup2 = fakeJupiterFetch({
    slotFor: (q) => (isProducerQuote(q) ? (producerQuotes++ < 2 ? SLOT : SLOT + 8) : SLOT + 8),
    status: (q) => (isProducerQuote(q) || q.inputMint === S.WSOL_MINT ? 200 : 400),
  });
  const r2 = await buildPlan({ jup: jup2 });
  assert.equal(r2.err, null, String(r2.err));
  assert.equal(r2.built.minContextSlot, BigInt(SLOT + 8));
  assert.equal(r2.built.sizing.reason, "RESIZED_REQUOTED");
  assert.equal(borrowOf(r2.built.instructions), PRODUCER_BORROW);
});

test("round 3 P1-2 Run B: a probe whose leg 1 saw a newer slot and whose leg 2 was aborted at the budget makes the producer's round trip stale", async () => {
  // Probe leg 1 is fast and newer (SLOT + 8); probe leg 2 takes 2 s and is aborted at the 250 ms budget (JUPITER_ABORTED).
  const jup = fakeJupiterFetch({
    slotFor: (q) => (isProducerQuote(q) ? SLOT : SLOT + 8),
    delayMs: (q) => (isProducerQuote(q) || q.inputMint === S.WSOL_MINT ? 5 : 2_000),
  });
  const r = await buildPlan({ jup, cfg: { resizeBudgetMs: 250 } });
  assert.equal(r.built, null, `must not build the 8-slot-stale round trip (built minContextSlot ${r.built?.minContextSlot})`);
  assert.equal(r.err?.code, "QUOTE_SLOT_STALE", String(r.err));
  assert.ok(r.ms < 1_000, `${Math.round(r.ms)} ms: aborted probes never outlive the budget`);
});

test("round 3 P1-2 unit: resizeFlashBorrow counts a slot observed by a failed evaluation (observeSlot)", async () => {
  const r = await X.resizeFlashBorrow({
    producerBorrow: PRODUCER_BORROW, lo: RANGE.min, hi: RANGE.max, step: RANGE.step, maxEvaluations: 4, nowFn: () => 0,
    evaluate: async (b, { observeSlot } = {}) => {
      if (b === PRODUCER_BORROW) return { feasible: true, score: 5n, slot: 100n, maxSlot: 100n };
      observeSlot?.(108n); // leg 1 answered at a newer slot ...
      throw Object.assign(new Error("no route"), { code: "JUPITER_HTTP_400" }); // ... then leg 2 failed locally
    },
  });
  assert.equal(r.reason, "QUOTE_SLOT_STALE");
  assert.equal(r.result, null);
});

test("round 3 P1-1: a producer candidate WITHOUT borrowRange is still held to the 50 SOL cap (same predicate as the scanner)", async () => {
  const noRange = await buildPlan({ jup: fakeJupiterFetch({ leg2Out: impactOut({ impactK: null }) }), cand: candidate({ borrowSolLamports: 80n * SOL, producer: { snapshotSlot: 1 } }) });
  assert.equal(noRange.err?.code, "BORROW_EXCEEDS_CAP", String(noRange.err ?? `built ${noRange.built && borrowOf(noRange.built.instructions)}`));
  assert.equal(noRange.stats.quotes, 0, "refused before any quote");
  // Scanner parity: the scanner refuses the same candidate.
  const scan = evaluateLstClmmArb({ ...SAMPLE_LST_CLMM_OPPORTUNITIES[0], borrowSolLamports: 80n * SOL, producer: { snapshotSlot: 1 } }, {});
  assert.equal(scan.reason, "BORROW_EXCEEDS_CAP");
  assert.equal(X.producerBorrowCapApplies({ producer: { snapshotSlot: 1 } }, {}), true);
  assert.equal(X.producerBorrowCapApplies({ producer: { snapshotSlot: 1 } }, { resizeBorrow: false }), false);
  assert.equal(X.producerBorrowCapApplies({}, {}), false);
  // A plain scanner candidate (no producer) at 80 SOL is bounded by the operator cap and live liquidity only.
  const plain = await buildPlan({ jup: fakeJupiterFetch({ leg2Out: impactOut({ impactK: null }) }), cand: candidate({ borrowSolLamports: 80n * SOL, producer: undefined }) });
  assert.equal(plain.err, null, String(plain.err));
  assert.equal(borrowOf(plain.built.instructions), 80n * SOL);
});

test("round 3: SOL_JITO_MAX_BORROW_LAMPORTS and SOL_JITO_RESIZE_BUDGET_MS are parsed strictly into jitoConfig", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-resize-r3-env-"));
  try {
    const load = (env) => loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0", ...env }, { stateDir: dir }).jitoConfig;
    const none = load({});
    assert.equal("maxBorrowLamports" in none, false, "unset = no operator cap");
    assert.equal("resizeBudgetMs" in none, false, "unset = executor default");
    assert.equal(X.DEFAULT_RESIZE_BUDGET_MS, 400, "default budget = one Solana slot");
    assert.equal(load({ SOL_JITO_MAX_BORROW_LAMPORTS: "12000000000" }).maxBorrowLamports, 12n * SOL);
    assert.equal(load({ SOL_JITO_MAX_BORROW_LAMPORTS: " 12000000000 " }).maxBorrowLamports, 12n * SOL);
    for (const bad of ["12.5", "1e10", "-1", "0", "12 SOL", "0x10", "+5", "99999999999999999999999"]) {
      assert.throws(() => load({ SOL_JITO_MAX_BORROW_LAMPORTS: bad }), RangeError, `SOL_JITO_MAX_BORROW_LAMPORTS=${bad}`);
    }
    assert.equal(load({ SOL_JITO_RESIZE_BUDGET_MS: "400" }).resizeBudgetMs, 400);
    assert.equal(load({ SOL_JITO_RESIZE_BUDGET_MS: "50" }).resizeBudgetMs, 50);
    assert.equal(load({ SOL_JITO_RESIZE_BUDGET_MS: "1000" }).resizeBudgetMs, 1_000);
    for (const bad of ["49", "1001", "abc", "400.5", "-400", "4e2"]) {
      assert.throws(() => load({ SOL_JITO_RESIZE_BUDGET_MS: bad }), RangeError, `SOL_JITO_RESIZE_BUDGET_MS=${bad}`);
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("round 3: env.example documents both new keys", () => {
  const text = fs.readFileSync(new URL("../../env.example", import.meta.url), "utf8");
  assert.match(text, /SOL_JITO_MAX_BORROW_LAMPORTS=/);
  assert.match(text, /SOL_JITO_RESIZE_BUDGET_MS=400/);
});

test("round 3 budget: at 75 ms per quote a 250 ms budget skips wave 2, the 400 ms default runs it (deterministic clock)", async () => {
  const gain = (b) => (b * 697n) / 100_000n - ((b * 997n) / 1_000n) ** 2n / IMPACT_K;
  // Model clock: one wave = one round trip = 2 quotes x 75 ms = 150 ms (the wave's round trips run in parallel); wave 1 is
  // the first four evaluations.
  const runModel = async (budgetMs) => {
    let calls = 0;
    let clock = 0;
    return X.resizeFlashBorrow({ producerBorrow: PRODUCER_BORROW, lo: RANGE.min, hi: RANGE.max, step: RANGE.step, budgetMs, nowFn: () => clock,
      evaluate: async (b) => {
        calls += 1;
        clock = calls <= 4 ? 150 : 300;
        return { score: gain(b) };
      } });
  };
  const short = await runModel(250);
  const dflt = await runModel(X.DEFAULT_RESIZE_BUDGET_MS);
  assert.equal(short.waves, 1, "150 ms wave 1 x 2 > 250 ms: wave 2 skipped");
  assert.equal(dflt.waves, 2, "150 ms wave 1 x 2 <= 400 ms: wave 2 runs");
  assert.ok(gain(dflt.borrowLamports) > gain(short.borrowLamports), "wave 2 raises the net on this curve");
});

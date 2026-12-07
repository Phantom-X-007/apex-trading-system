/**
 * W68 Stage 1 hot-path micro-benchmarks for `sol_jito_bot` (offline: fake network, no key but the public test seed, no sends
 * beyond the in-process fake Block Engine). Prints one JSON document.
 *
 *   node sol_jito_bot/test/bench/hot_path.bench.mjs                # this checkout
 *   node sol_jito_bot/test/bench/hot_path.bench.mjs --root <dir>   # another copy of the folder (before / after comparisons)
 *
 * Sections
 *   breaker        createSolanaSafetyBreaker().recordSuccess() / check(): the per-scan cost paid BEFORE any candidate is priced.
 *   blockhash      createBlockhashLeaderCache().refreshBlockhash() against an RPC with a fixed per-call latency.
 *   journal        the pre-send journal bookkeeping one submit() performs (intentStatus + pending + recentFailedOnchain, twice).
 *   armedCycle     one armed Jupiter LST round trip through runtime.runCycle with a fixed latency on EVERY network request:
 *                  wall time to the Block Engine and the ordered request trace (how many round trips run one after another).
 */

import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { performance } from "node:perf_hooks";
import { fileURLToPath, pathToFileURL } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const rootArg = process.argv.indexOf("--root");
const ROOT = path.resolve(rootArg > 0 ? process.argv[rootArg + 1] : path.join(here, "..", ".."));
const load = (rel) => import(pathToFileURL(path.join(ROOT, rel)).href);

const safety = await load("sol_rpc_safety.mjs");
const cacheMod = await load("blockhash_leader_cache.mjs");
const B = await load("jito_bundle_broadcaster.mjs");
const S = await load("sol_live_tx_signer.mjs");
const X = await load("sol_live_executor.mjs");
const runner = await load("sol_jito_runner.mjs");
const fake = await load("test/helpers/fake_solana_network.mjs");

const tmpDirs = [];
const tmp = (prefix) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), prefix));
  tmpDirs.push(dir);
  return dir;
};
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const round = (n, d = 3) => Math.round(n * 10 ** d) / 10 ** d;
function stats(samples) {
  const s = [...samples].sort((a, b) => a - b);
  const at = (q) => s[Math.min(s.length - 1, Math.floor(q * (s.length - 1)))];
  return { n: s.length, medianMs: round(at(0.5)), p95Ms: round(at(0.95)), meanMs: round(s.reduce((a, b) => a + b, 0) / s.length) };
}
function time(fn, n) {
  const out = [];
  for (let i = 0; i < n; i += 1) {
    const t0 = performance.now();
    fn();
    out.push(performance.now() - t0);
  }
  return stats(out);
}

// --- breaker ---------------------------------------------------------------------------------------------------------------
function benchBreaker() {
  const dir = tmp("solbench-breaker-");
  const breaker = safety.createSolanaSafetyBreaker({ statePath: path.join(dir, "breaker_state.json"), haltPath: path.join(dir, "HALT") });
  breaker.recordSuccess();
  const statePath = path.join(dir, "breaker_state.json");
  const before = fs.statSync(statePath).mtimeMs;
  const recordSuccess = time(() => breaker.recordSuccess(), 300);
  const check = time(() => breaker.check(), 300);
  return { recordSuccess, check, stateFileRewrittenOnHealthyScan: fs.statSync(statePath).mtimeMs !== before };
}

// --- blockhash refresh -----------------------------------------------------------------------------------------------------
async function benchBlockhash(latencyMs = 20) {
  let height = 1_000n;
  const rpc = {
    async getLatestBlockhash() {
      await sleep(latencyMs);
      height += 1n;
      return { blockhash: "BenchBlockhash1111111111111111111111111111111", lastValidBlockHeight: height + 150n, contextSlot: height };
    },
    async getBlockHeight() {
      await sleep(latencyMs);
      return height;
    },
  };
  const cache = cacheMod.createBlockhashLeaderCache({ rpc, env: { SOL_JITO_LIVE_ARMED: "0" } });
  const out = [];
  for (let i = 0; i < 25; i += 1) {
    const t0 = performance.now();
    const r = await cache.refreshBlockhash();
    out.push(performance.now() - t0);
    if (!r.ok) throw new Error("blockhash refresh failed in bench");
  }
  return { rpcLatencyMs: latencyMs, refreshBlockhash: stats(out), fresh: cache.getBlockhash().ok };
}

// --- journal ---------------------------------------------------------------------------------------------------------------
function benchJournal(entries) {
  const dir = tmp("solbench-journal-");
  const now = Date.now();
  for (let i = 0; i < entries; i += 1) {
    const txSignature = S.base58Encode(crypto.createHash("sha512").update(`bench-sig-${i}`).digest());
    const entry = {
      schema: "apex.sol_jito.pre_send_journal.v1",
      txSignature,
      intentKey: B.makeIntentKey("bench", i),
      state: i % 3 === 0 ? "EXPIRED" : "LANDED",
      createdAtMs: now - 1_000,
      updatedAtMs: now - 500,
      recentBlockhash: "x",
      lastValidBlockHeight: "1",
      layout: "flash_arb",
      reduceOnly: false,
      bundleId: null,
      endpoint: null,
      detail: null,
      txBase64: "AA==",
      meta: {},
    };
    fs.writeFileSync(path.join(dir, `${txSignature}.json`), JSON.stringify(entry));
  }
  const t0 = performance.now();
  const journal = B.createPreSendJournal({ dir });
  const loadMs = performance.now() - t0;
  const key = B.makeIntentKey("bench", "fresh-intent");
  const perSubmit = time(() => {
    for (let pass = 0; pass < 2; pass += 1) {
      journal.intentStatus(key);
      journal.pending();
      journal.recentFailedOnchain();
    }
  }, 200);
  return { entries, loadMs: round(loadMs, 1), bookkeepingPerSubmit: perSubmit };
}

// --- armed cycle trace -----------------------------------------------------------------------------------------------------
async function benchArmedCycle(latencyMs = 25) {
  const SIGNER = S.solanaSignerFromSeed(fake.seedFor("sol-operator"));
  const PAYER = SIGNER.publicKey;
  const JITOSOL = "J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn";
  const WSOL_ATA = S.getAssociatedTokenAddress({ owner: PAYER, mint: S.WSOL_MINT });
  const LST_ATA = S.getAssociatedTokenAddress({ owner: PAYER, mint: JITOSOL });
  const POOL = fake.pubkeyFor("bench-orca-jitosol-pool");
  const BORROW = 10_000_000_000n;
  const tokenAcct = (mint, amount) => ({ lamports: 2_039_280n, owner: S.SPL_TOKEN_PROGRAM_ID, data: fake.tokenAccountData({ mint, owner: PAYER, amount }) });
  const ro = (pubkey) => ({ pubkey, isSigner: false, isWritable: false });
  const quotes = [];
  const jupiter = {
    quote(q) {
      const amount = BigInt(q.amount);
      const out = q.inputMint === S.WSOL_MINT ? amount : (amount * 10_060n) / 10_000n;
      const r = {
        inputMint: q.inputMint,
        outputMint: q.outputMint,
        inAmount: String(amount),
        outAmount: String(out),
        swapMode: "ExactIn",
        platformFee: null,
        contextSlot: 310_000_100, // Jupiter's priced-at slot (W68 #766: required on 2-hop legs)
        otherAmountThreshold: String((out * (10_000n - BigInt(q.slippageBps))) / 10_000n),
        slippageBps: Number(q.slippageBps),
        routePlan: [{ swapInfo: { ammKey: POOL, label: "Whirlpool", inputMint: q.inputMint, outputMint: q.outputMint }, percent: 100 }],
      };
      quotes.push(r);
      return r;
    },
    swapInstructions({ quoteResponse: q }) {
      const tail = Buffer.alloc(19);
      tail.writeBigUInt64LE(BigInt(q.inAmount), 0);
      tail.writeBigUInt64LE(BigInt(q.outAmount), 8);
      tail.writeUInt16LE(q.slippageBps, 16);
      const ata = (mint) => S.getAssociatedTokenAddress({ owner: PAYER, mint });
      const accounts = [
        ro(S.SPL_TOKEN_PROGRAM_ID),
        { pubkey: PAYER, isSigner: true, isWritable: false },
        { pubkey: ata(q.inputMint), isSigner: false, isWritable: true },
        { pubkey: ata(q.outputMint), isSigner: false, isWritable: true },
        ro(S.JUPITER_V6_PROGRAM_ID),
        ro(q.outputMint),
        ro(S.JUPITER_V6_PROGRAM_ID),
        ro(fake.pubkeyFor("bench-jup-event-auth")),
        ro(S.JUPITER_V6_PROGRAM_ID),
        { pubkey: POOL, isSigner: false, isWritable: true },
      ];
      const data = Buffer.concat([S.anchorDiscriminator("route"), Buffer.from([1, 0, 0, 0, 17, 1, 100, 0, 1]), tail]).toString("base64");
      return { swapInstruction: { programId: S.JUPITER_V6_PROGRAM_ID, accounts, data }, setupInstructions: [], addressLookupTableAddresses: [] };
    },
  };
  const net = fake.createFakeSolanaNetwork({
    slot: 310_001_000n,
    jupiter,
    simulate: (ctx) => {
      const [q1, q2] = quotes.slice(-2);
      const post = new Map(ctx.pre);
      const tipPaid = ctx.tx.message.compiledInstructions.at(-1).data.readBigUInt64LE(4);
      post.set(PAYER, { ...ctx.pre.get(PAYER), lamports: ctx.pre.get(PAYER).lamports - tipPaid - 5_000n });
      post.set(WSOL_ATA, tokenAcct(S.WSOL_MINT, ctx.pre.get(WSOL_ATA).data.readBigUInt64LE(64) + BigInt(q2.outAmount) - BORROW));
      post.set(LST_ATA, tokenAcct(JITOSOL, ctx.pre.get(LST_ATA).data.readBigUInt64LE(64) + BigInt(q1.outAmount) - BigInt(q2.inAmount)));
      return { post, unitsConsumed: 320_000 };
    },
  });
  net.setAccount(PAYER, { lamports: 5_000_000_000n });
  net.setAccount(WSOL_ATA, tokenAcct(S.WSOL_MINT, 2_000_000_000n));
  net.setAccount(LST_ATA, tokenAcct(JITOSOL, 10_000n));

  // Every request pays `latencyMs`; the trace records when each one STARTS, relative to the cycle start.
  let t0 = 0;
  let tracing = false;
  const trace = [];
  const fetchImpl = async (url, init = {}) => {
    const u = new URL(String(url));
    const body = typeof init.body === "string" ? JSON.parse(init.body) : null;
    const label = u.href.startsWith(fake.FAKE_JUPITER_BASE) ? `jupiter${u.pathname.slice(u.pathname.lastIndexOf("/"))}` : body?.method ?? "?";
    if (tracing) trace.push({ atMs: round(performance.now() - t0, 1), call: label });
    await sleep(latencyMs);
    return net.fetch(url, init);
  };
  const env = {
    SOL_JITO_LIVE_ARMED: "1",
    APEX_SOL_PRIVATE_KEY: JSON.stringify([...fake.seedFor("sol-operator"), ...SIGNER.publicKeyBytes]),
    SOL_RPC_PRIMARY_URL: fake.FAKE_RPC_URL,
    SOL_JITO_BLOCK_ENGINE_REGIONS: "frankfurt",
    SOL_JITO_JUPITER_API_URL: fake.FAKE_JUPITER_BASE,
    SOL_JITO_KLEND_LENDING_MARKET_AUTHORITY: fake.pubkeyFor("bench-klend-lma"),
    SOL_JITO_KLEND_WSOL_RESERVE: fake.pubkeyFor("bench-klend-wsol-reserve"),
    SOL_JITO_KLEND_WSOL_LIQUIDITY_SUPPLY: fake.pubkeyFor("bench-klend-wsol-supply"),
    SOL_JITO_KLEND_WSOL_FEE_RECEIVER: fake.pubkeyFor("bench-klend-wsol-fee"),
    SOL_JITO_KLEND_FLASH_FEE_BPS: "1",
    SOL_JITO_LIVE_SLIPPAGE_BPS: "30",
  };
  const rt = await X.createSolLiveRuntime({
    env,
    cfg: runner.loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: tmp("solbench-state-") }),
    fetchImpl,
    signerLockDir: tmp("solbench-lock-"),
    haltPaths: [],
    klendFlashFeeReader: async () => ({ expectedFlashFeeBps: 1n, flashLoanFeeSf: S.KLEND_FRACTION_ONE / 10_000n }),
  });
  try {
    const cand = {
      kind: "SOL_LST_CLMM_ARB",
      opportunityId: "bench-2hop",
      executable: true,
      lstMint: JITOSOL,
      dexVenue: "orca_whirlpool",
      direction: "CLMM_BUY_LST_SANCTUM_UNSTAKE",
      borrowSolLamports: BORROW,
      grossProfitBeforeTipLamports: 20_000_000n,
      netProfitLamports: 10_000_000n,
    };
    tracing = true;
    t0 = performance.now();
    const res = await rt.runCycle({ candidates: [cand], jitoConfig: { minProfitLamports: 50_000n, microLamportsPerCu: 0n } });
    tracing = false;
    const row = res.results[0];
    if (row?.status !== "SENT") throw new Error(`bench cycle did not send: ${JSON.stringify(row)}`);
    const sendAt = trace.find((c) => c.call === "sendBundle")?.atMs ?? null;
    const before = trace.filter((c) => sendAt !== null && c.atMs < sendAt);
    return {
      latencyPerRequestMs: latencyMs,
      msFromCycleStartToSendBundleRequest: sendAt,
      requestsBeforeSendBundle: before.length,
      // Requests that start >= 80 % of one latency after the previous one are sequential hops (each costs a full round trip).
      sequentialRoundTripsBeforeSendBundle: before.filter((c, i) => i === 0 || c.atMs - before[i - 1].atMs >= latencyMs * 0.8).length,
      trace: trace.map((c) => `${c.atMs}:${c.call}`),
    };
  } finally {
    rt.release();
  }
}

const result = {
  root: path.basename(path.dirname(ROOT)) === "" ? ROOT : path.relative(process.cwd(), ROOT) || ".",
  node: process.version,
  breaker: benchBreaker(),
  blockhash: await benchBlockhash(20),
  journal: [benchJournal(1_000), benchJournal(10_000)],
  armedCycle: await benchArmedCycle(25),
};
for (const dir of tmpDirs) fs.rmSync(dir, { recursive: true, force: true });
process.stdout.write(`${JSON.stringify(result, null, 2)}\n`);

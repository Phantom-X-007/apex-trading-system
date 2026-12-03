// Kit v2.4 (PR-M3): the four PR #260 hardening items, Algebra dynamic-fee decay telemetry (zero extra RPC), the Felix
// CDP direct-EOA liquidation + zombie-trove keeper, and the 16-file launch seal. Mock chains and stub providers only:
// nothing leaves the process, nothing is broadcast, the contract and its bytecode are untouched.
import { describe, test } from "node:test";
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { ethers } from "ethers";
import {
  loadConfig, createKeeper, makeIndexRpc, nextAlgebraFeeState, algebraDecayView, virtualExecutorOverrides, ALGEBRA_REGIMES, WOOFI_REVERIFY_MS,
  INDEX_RPC_TIMEOUT_MS, Breaker, MAX_CHARGED_TX, parseBreakerState,
} from "../../keeper_engine.mjs";
import { IFACE, WOOFI, HYPERLEND, MULTICALL3, TOKENS, loadArtifact, readManyMulticall, sanitizeLogText } from "../../hyperevm_common.mjs";
import {
  loadFelixConfig, parseFelixBranches, encodeTroveReadCalls, decodeTroveReads, evaluateTroveCandidate, buildBatchLiquidationPlan, felixProfitCheck,
  createFelixKeeper, collCompCapRaw, usdToE18, felixRevertReason, FELIX_IFACE, TROVE_STATUS, FELIX_SMALL_BLOCK_GAS_CAP, FELIX_MODE_DRY_RUN,
  FELIX_MODE_ARMED, DEFAULT_FELIX_BRANCHES, VIRTUAL_LIQUIDATOR, TROVE_READS_PER_TROVE, FELIX_MIN_OPERATOR_FLOOR_WEI, pickPrice, safeDetail,
  buildProceedsProbe, decodeProceedsProbe, PENDING_TX_SCHEMA, pickBranchHead, branchHeadCalls, branchHeadReads, FEED_KIND,
  SEND_ELIGIBLE_FEED_KINDS, LEGACY_FEED_BLOCK_REASON,
  isValidMinedReceipt, RPC_ERROR_CODES, felixErr, STANDARD_PANIC_CODES,
} from "../../felix_cdp_keeper.mjs";
import { SEALED_FILES, verifyLaunchLock } from "../../verify_launch_lock.mjs";
import { executorArtifact } from "../helpers.mjs";

const KIT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const SEALED_BYTECODE_SHA256 = "776128b76448c32277cc9bb3704d949f493cef7c18bbe875264e0c2ee2875642";
const E18 = 10n ** 18n;
const gwei = (n) => ethers.parseUnits(String(n), "gwei");
const lc = (a) => String(a).toLowerCase();
const rand = () => ethers.Wallet.createRandom().address;
const tmp = (tag) => fs.mkdtempSync(path.join(os.tmpdir(), `apex-v24-${tag}-`));
const art = loadArtifact() || executorArtifact();
const XI = new ethers.Interface(art.abi);
const VIRTUAL_EXECUTOR = "0x00000000000000000000000000000000a9e7c0de";
const MC3 = new ethers.Interface([
  "function aggregate3((address target,bool allowFailure,bytes callData)[] calls) payable returns ((bool success,bytes returnData)[] returnData)",
]);
const STR = new ethers.Interface(["error Error(string)"]);
const sq = (price, d0, d1) => BigInt(Math.round(Math.sqrt(price / 10 ** (d0 - d1)) * 2 ** 48)) * 2n ** 48n;
const js = (v) => JSON.stringify(v, (k, x) => (typeof x === "bigint" ? x.toString() : x));

/**
 * A mock chain. `views(to, data, tx)` answers every eth_call (a hex string; null = a revert without data; an Error =
 * thrown as is). With `multicall`, Multicall3 has code and aggregate3 is decoded and answered call by call (each inner
 * call may fail on its own). `extra[method]` overrides any method. `stats` counts methods, aggregate3 and inner calls.
 */
function chain({ views = () => null, codes = {}, multicall = false, extra = {}, stats = {}, block = null } = {}) {
  const CODES = Object.fromEntries(Object.entries(codes).map(([a, c]) => [lc(a), c]));
  if (multicall) CODES[lc(MULTICALL3)] = "0x6080604052";
  const call = async (method, params = []) => {
    stats[method] = (stats[method] || 0) + 1;
    if (extra[method]) return extra[method](params);
    if (method === "eth_getCode") return CODES[lc(params[0])] ?? "0x";
    if (method === "eth_chainId") return "0x3e7";
    if (method === "eth_getBlockByNumber") {
      return block ? block() : { number: "0x64", timestamp: ethers.toQuantity(Math.floor(Date.now() / 1000)), baseFeePerGas: ethers.toQuantity(gwei(0.1)), gasLimit: ethers.toQuantity(3_000_000) };
    }
    if (method === "eth_call") {
      const tx = params[0];
      if (multicall && lc(tx.to) === lc(MULTICALL3)) {
        stats.aggregate3 = (stats.aggregate3 || 0) + 1;
        const [calls] = MC3.decodeFunctionData("aggregate3", tx.data);
        const rows = calls.map((c) => {
          stats.inner = (stats.inner || 0) + 1;
          try {
            const v = views(lc(c.target), c.callData, tx);
            return v == null || v instanceof Error ? [false, "0x"] : [true, v];
          } catch {
            return [false, "0x"];
          }
        });
        return MC3.encodeFunctionResult("aggregate3", [rows]);
      }
      stats.plainCalls = (stats.plainCalls || 0) + 1;
      const v = views(lc(tx.to), tx.data, tx);
      if (v instanceof Error) throw v;
      if (v == null) throw Object.assign(new Error("execution reverted"), { code: 3, data: "0x" });
      return v;
    }
    throw new Error(`unexpected ${method}`);
  };
  return {
    call,
    stats,
    async batch(reqs) {
      return Promise.all(reqs.map(async ([m, p]) => {
        try {
          return { ok: true, result: await call(m, p) };
        } catch (err) {
          return { ok: false, error: { message: err.message, data: err.data } };
        }
      }));
    },
  };
}

function mkKeeper({ rpc, env = {}, indexRpc = null, now = () => Date.now(), cachePath = null, mids = { HYPE: 40, BTC: 90_000 }, poolsList = [] }) {
  const dir = tmp("k");
  const config = loadConfig({ APEX_MAX_DAILY_GAS_HYPE: "10", APEX_MAX_DAILY_PRIORITY_SPEND_USD: "10000", APEX_MORPHO_SCAN: "0", ...env });
  const k = createKeeper({
    rpc, indexRpc, config, artifact: art, mids: async () => mids, stateDir: dir, borrowerCachePath: cachePath || path.join(dir, "b.json"), now, poolsList, log: () => {},
  });
  return { k, dir, config };
}

// =================================================================================================================
// 1. PR #260 hardening items
// =================================================================================================================
describe("PR #260 item 1: the index RPC is kept even when it is also a scan endpoint", () => {
  test("makeIndexRpc builds the 30 s index client for a URL that is ALSO in APEX_HYPEREVM_RPC_URLS; unset / dead -> null", async () => {
    const archive = "https://archive.example.net/v1/INDEXKEY123";
    const scanUrls = ["https://fast.example.net/SCANKEY", archive];             // the same endpoint listed in both
    const made = [];
    const factory = (u, o) => {
      made.push([u, o]);
      return { url: u, timeoutMs: o.timeoutMs };
    };
    const verified = [];
    const verify = async (urls) => {
      verified.push(...urls);
      return urls.filter((u) => scanUrls.includes(u));
    };
    const idx = await makeIndexRpc(archive, { verify, factory });
    assert.ok(idx, "an index URL that is also a scan URL still gets its own index client");
    assert.equal(idx.url, archive);
    assert.equal(made.length, 1);
    assert.equal(made[0][1].timeoutMs, INDEX_RPC_TIMEOUT_MS);
    assert.equal(INDEX_RPC_TIMEOUT_MS, 30_000);
    assert.deepEqual(verified, [archive], "it must still answer chain 999 (verified like every endpoint)");
    assert.equal(await makeIndexRpc("", { verify, factory }), null);
    assert.equal(await makeIndexRpc("  ", { verify, factory }), null);
    assert.equal(await makeIndexRpc("https://dead.example.net", { verify: async () => [], factory }), null, "not chain 999: not used");
    assert.equal(await makeIndexRpc("https://boom.example.net", { verify: async () => { throw new Error("socket hang up"); }, factory }), null);
    assert.equal(made.length, 1);
  });

  test("the ws keeper no longer drops the index RPC when its URL is in the scan list", () => {
    const src = fs.readFileSync(path.join(KIT, "hyperevm_ws_keeper.mjs"), "utf-8");
    assert.ok(!src.includes("!urls.includes(INDEX_RPC_URL)"), "the overlap guard is gone");
    assert.match(src, /makeIndexRpc\(INDEX_RPC_URL, \{ verify: verifiedEndpoints \}\)/);
  });
});

describe("PR #260 item 2: Borrow-log chunk sizing (scan-RPC cap, near-head halving, negative cursors)", () => {
  const env = { APEX_HYPERLEND_START_BLOCK: "1000", APEX_HYPERLEND_LOG_CHUNK_BLOCKS: "200000", APEX_LOG_CHUNK_BLOCKS: "500" };
  function logsChain({ maxRange = Infinity } = {}) {
    const calls = [];
    return {
      calls,
      batch: async () => [],
      call: async (method, params) => {
        if (method !== "eth_getLogs") throw new Error(`unexpected ${method}`);
        assert.equal(lc(params[0].address), lc(HYPERLEND.pool));
        const f = Number(BigInt(params[0].fromBlock));
        const t = Number(BigInt(params[0].toBlock));
        const ok = t - f + 1 <= maxRange;
        calls.push({ f, t, span: t - f + 1, ok });
        if (!ok) throw new Error("block range too large");
        return [];
      },
    };
  }

  test("without an index RPC the range starts AND stays at APEX_LOG_CHUNK_BLOCKS (no halving down from 200k)", async () => {
    const scan = logsChain();
    const { k } = mkKeeper({ rpc: scan, env: { ...env, APEX_INDEX_BACKFILL_BLOCKS: "100000" } });
    const r = await k.refreshBorrowers(300_000);
    assert.equal(r.via, "rpc");
    assert.equal(r.errors, 0, "no request was wasted on a range the scan RPC cannot serve");
    assert.equal(scan.calls[0].f, 200_000);
    assert.equal(scan.calls[0].span, 500, "the first range is APEX_LOG_CHUNK_BLOCKS, not APEX_HYPERLEND_LOG_CHUNK_BLOCKS");
    assert.equal(r.requests, 20);
    assert.ok(scan.calls.every((c) => c.span <= 500), "it never grows past the cap after clean ranges");
    assert.equal(r.chunk, 500);

    // a persisted 200k chunk is clamped to the scan-RPC cap on load
    const cachePath = path.join(tmp("cap"), "borrowers_cache.json");
    fs.writeFileSync(cachePath, js({ schema: "APEX_HYPERLEND_BORROWERS_V2", pool: HYPERLEND.pool, start_block: 200_000, last_block: 250_000, chunk: 200_000, borrowers: [] }));
    const k2 = mkKeeper({ rpc: logsChain(), env, cachePath }).k;
    k2.loadBorrowerCache();
    assert.equal(k2.state.hlChunk, 500);
    // with an index RPC the wide ranges stay available
    const k3 = mkKeeper({ rpc: logsChain(), indexRpc: logsChain(), env, cachePath }).k;
    k3.loadBorrowerCache();
    assert.equal(k3.state.lastBlockIndexed, 0, "a partial-history cursor is re-indexed from the start through the index RPC");
    const r3 = await k3.refreshBorrowers(300_000);
    assert.equal(r3.chunk, 200_000);
  });

  test("near the head a failing range halves the span it ASKED for (8k -> 4k -> 2k), never the same window twice", async () => {
    const cachePath = path.join(tmp("head"), "borrowers_cache.json");
    fs.writeFileSync(cachePath, js({ schema: "APEX_HYPERLEND_BORROWERS_V2", pool: HYPERLEND.pool, start_block: 1000, last_block: 292_000, chunk: 200_000, borrowers: [] }));
    const idx = logsChain({ maxRange: 3_000 });
    const { k } = mkKeeper({ rpc: logsChain(), indexRpc: idx, env, cachePath });
    k.loadBorrowerCache();
    assert.equal(k.state.lastBlockIndexed, 292_000);
    const r = await k.refreshBorrowers(300_000);
    assert.equal(r.complete, true, js(r));
    assert.deepEqual(idx.calls.slice(0, 3).map((c) => [c.span, c.ok]), [[8_000, false], [4_000, false], [2_000, true]]);
    const failed = idx.calls.filter((c) => !c.ok);
    for (let i = 1; i < failed.length; i++) {
      assert.ok(failed[i].span < failed[i - 1].span || failed[i].f !== failed[i - 1].f, "no failing window is asked for again unchanged");
    }
    assert.equal(r.errors, 2, "two failures, not the ~7 a halving of the unclipped 200k chunk would cost");
  });

  test("a near-head range already at the floor that fails ends the run (no retry of the same window)", async () => {
    const cachePath = path.join(tmp("floor"), "borrowers_cache.json");
    fs.writeFileSync(cachePath, js({ schema: "APEX_HYPERLEND_BORROWERS_V2", pool: HYPERLEND.pool, start_block: 1000, last_block: 299_700, chunk: 200_000, borrowers: [] }));
    const idx = logsChain({ maxRange: 100 });
    const { k } = mkKeeper({ rpc: logsChain(), indexRpc: idx, env, cachePath });
    k.loadBorrowerCache();
    const r = await k.refreshBorrowers(300_000);
    assert.equal(idx.calls.length, 1, js(idx.calls));
    assert.equal(idx.calls[0].span, 300);
    assert.equal(r.lastBlock, 299_700, "the cursor did not move");
    assert.equal(k.state.hlIndexContinue, false);
  });

  test("loadBorrowerCache rejects negative block cursors (borrowers kept, re-indexed from the start block)", async () => {
    const u = lc(rand());
    for (const [start, last] of [[-5, -1], [0, -1], [1000, -3], [-1000, 5000]]) {
      const cachePath = path.join(tmp("neg"), "borrowers_cache.json");
      fs.writeFileSync(cachePath, js({ schema: "APEX_HYPERLEND_BORROWERS_V2", pool: HYPERLEND.pool, start_block: start, last_block: last, chunk: 500, borrowers: [u] }));
      const { k } = mkKeeper({ rpc: logsChain(), indexRpc: logsChain(), env, cachePath });
      k.loadBorrowerCache();
      assert.equal(k.state.lastBlockIndexed, 0, `start ${start} last ${last} is rejected`);
      assert.equal(k.state.hlIndexStart, null);
      assert.match(k.state.hlCacheNote, /re-indexing/);
      assert.deepEqual(k.state.borrowers, [u], "the borrower list is kept");
    }
    const good = path.join(tmp("pos"), "borrowers_cache.json");
    fs.writeFileSync(good, js({ schema: "APEX_HYPERLEND_BORROWERS_V2", pool: HYPERLEND.pool, start_block: 0, last_block: 0, chunk: 500, borrowers: [] }));
    const g = mkKeeper({ rpc: logsChain(), indexRpc: logsChain(), env, cachePath: good }).k;
    g.loadBorrowerCache();
    assert.equal(g.state.hlIndexStart, 0, "block 0 is a valid cursor");
  });
});

describe("PR #260 item 3: Error(string) revert reasons are redacted BEFORE they are cut", () => {
  test("a URL with an API key inside a revert string never reaches the reason, even where the 120-char cut falls inside it", async () => {
    let next = null;
    const rpc = chain({ views: (to) => (to === lc(VIRTUAL_EXECUTOR) ? next : null) });
    const { k } = mkKeeper({ rpc });
    k.state.exec = { address: VIRTUAL_EXECUTOR, from: rand(), overrides: null, virtual: true };
    const args = [rand(), TOKENS.WHYPE.address, E18, { minProfit: ethers.MaxUint256, steps: [] }];
    const revert = (msg) => Object.assign(new Error("execution reverted"), { data: STR.encodeErrorResult("Error", [msg]) });
    next = revert("oracle https://rpc.example.org/v2/SECRETKEY0123456789 timed out");
    const r1 = await k.simulate("executeMorphoFlashArb", args);
    assert.equal(r1.ok, false);
    assert.ok(!r1.reason.includes("SECRETKEY"), r1.reason);
    assert.match(r1.reason, /^REVERT: oracle https:\/\/rpc\.example\.org\/\*\*\* timed out$/);
    // the key starts at char 111: cutting first would keep "https://h.example.net/ABCDEFGHI" (part of the key)
    const long = `${"x".repeat(80)} https://h.example.net/ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789`;
    assert.ok(`REVERT: ${long}`.slice(0, 120).includes("ABCDEF"), "the fixture is one a cut-then-redact would leak");
    next = revert(long);
    const r2 = await k.simulate("executeMorphoFlashArb", args);
    assert.ok(r2.reason.length <= 120);
    assert.ok(!/ABCDEF/.test(r2.reason), r2.reason);
    assert.ok(r2.reason.includes("https://h.example.net/***"), r2.reason);
    next = revert("transferFrom reverted");
    assert.deepEqual(await k.simulate("executeMorphoFlashArb", args), { ok: false, reason: "REVERT: transferFrom reverted" }, "plain strings unchanged");
  });
});

describe("PR #260 item 4: a verified WOOFi is re-verified hourly and fails closed", () => {
  function wooChain(st, hits) {
    return chain({
      codes: { [WOOFI.router]: "0x60806040" },
      views: (to, data) => {
        const sel = data.slice(0, 10);
        if (to === lc(WOOFI.router) && sel === IFACE.wooRouter.getFunction("wooPool").selector) {
          hits.wooPool = (hits.wooPool || 0) + 1;
          return IFACE.wooRouter.encodeFunctionResult("wooPool", [st.pool]);
        }
        if (to === lc(WOOFI.pool) && sel === IFACE.wooPool.getFunction("paused").selector) {
          hits.paused = (hits.paused || 0) + 1;
          return IFACE.wooPool.encodeFunctionResult("paused", [st.paused]);
        }
        if (st.exec && to === lc(st.exec)) {
          const tx = XI.parseTransaction({ data });
          if (tx?.name === "whitelistedTarget") return XI.encodeFunctionResult("whitelistedTarget", [st.whitelisted]);
        }
        return null;
      },
    });
  }

  test("ok -> no re-read for 59 min -> re-read at 61 min -> router repointed: off for good, router dropped from the virtual whitelist", async () => {
    const st = { pool: WOOFI.pool, paused: false };
    const hits = {};
    let t = 10_000_000;
    const { k } = mkKeeper({ rpc: wooChain(st, hits), now: () => t });
    k.state.whitelistBase = [HYPERLEND.pool];
    k.state.exec = { address: VIRTUAL_EXECUTOR, from: rand(), overrides: null, virtual: true };
    assert.equal((await k.checkWoofi()).ok, true);
    const withRouter = virtualExecutorOverrides(art, [HYPERLEND.pool, WOOFI.router]).overrides;
    const withoutRouter = virtualExecutorOverrides(art, [HYPERLEND.pool]).overrides;
    assert.deepEqual(k.state.exec.overrides, withRouter);
    assert.equal(hits.wooPool, 1);
    assert.equal(WOOFI_REVERIFY_MS, 3_600_000);
    t += 59 * 60_000;
    await k.recheckWoofi();
    assert.equal(hits.wooPool, 1, "no re-read inside the hour");
    t += 2 * 60_000;
    await k.recheckWoofi();
    assert.equal(hits.wooPool, 2, "re-verified after an hour even though it was ok");
    assert.equal(k.state.woofi.ok, true);
    st.pool = rand();                                              // the router now points elsewhere
    t += WOOFI_REVERIFY_MS + 1;
    await k.recheckWoofi();
    assert.equal(k.state.woofi.ok, false);
    assert.equal(k.state.woofi.mismatch, true);
    assert.match(k.state.woofi.reason, /WOOFI_POOL_MISMATCH/);
    assert.deepEqual(k.state.exec.overrides, withoutRouter, "the virtual executor no longer whitelists the router");
    t += 10 * WOOFI_REVERIFY_MS;
    await k.recheckWoofi();
    assert.equal(hits.wooPool, 3, "a mismatch is final: never re-read");
  });

  test("paused at the hourly check: off, then retried each minute until unpaused; a revoked executor whitelist is off too", async () => {
    const st = { pool: WOOFI.pool, paused: false };
    const hits = {};
    let t = 50_000_000;
    const { k } = mkKeeper({ rpc: wooChain(st, hits), now: () => t });
    k.state.whitelistBase = [HYPERLEND.pool];
    k.state.exec = { address: VIRTUAL_EXECUTOR, from: rand(), overrides: null, virtual: true };
    await k.checkWoofi();
    st.paused = true;
    t += WOOFI_REVERIFY_MS + 1;
    await k.recheckWoofi();
    assert.equal(k.state.woofi.ok, false);
    assert.equal(k.state.woofi.paused, true);
    const n = hits.wooPool;
    t += 30_000;
    await k.recheckWoofi();
    assert.equal(hits.wooPool, n, "a failed check is retried at most once a minute");
    st.paused = false;
    t += 31_000;
    await k.recheckWoofi();
    assert.equal(k.state.woofi.ok, true, "back on once it verifies again");

    // a deployed executor whose owner revoked the router: the hourly check turns WOOFi off
    const exec = rand();
    const st2 = { pool: WOOFI.pool, paused: false, exec, whitelisted: true };
    let t2 = 90_000_000;
    const k2 = mkKeeper({ rpc: wooChain(st2, {}), now: () => t2 }).k;
    k2.state.exec = { address: exec, from: rand(), overrides: null, virtual: false };
    assert.equal((await k2.checkWoofi()).ok, true);
    st2.whitelisted = false;
    t2 += WOOFI_REVERIFY_MS + 1;
    await k2.recheckWoofi();
    assert.equal(k2.state.woofi.ok, false);
    assert.match(k2.state.woofi.reason, /WOOFI_ROUTER_NOT_WHITELISTED/);
  });
});

// =================================================================================================================
// 2. Algebra dynamic-fee decay
// =================================================================================================================
describe("Algebra dynamic-fee decay: SPIKE -> DECAYING -> BASE from the per-block globalState read", () => {
  const opts = { spikeRatio: 1.5, spikeMinPpm: 50, baseBandPpm: 10, window: 600 };
  const run = (fees, o = opts) => {
    let s = null;
    return fees.map((f, i) => (s = nextAlgebraFeeState(s, { feePpm: f, blockNumber: 100 + i }, o)));
  };

  test("transitions, fee drops and the episode peak (fees in ppm = hundredths of a bp)", () => {
    const s = run([100, 100, 3000, 3000, 2000, 1200, 150, 100]);
    assert.deepEqual(s.map((x) => x.regime), ["BASE", "BASE", "SPIKE", "SPIKE", "DECAYING", "DECAYING", "DECAYING", "BASE"]);
    assert.deepEqual(s.map((x) => x.feeDropBp), [0, 0, 0, 0, 10, 8, 10.5, 0.5]);
    assert.ok(s.every((x) => x.baseFeePpm === 100), "the base is the rolling minimum");
    assert.equal(s[4].prevFeePpm, 3000);
    assert.equal(s[4].lastFeePpm, 2000);
    assert.equal(s[5].peakFeePpm, 3000);
    assert.equal(s[5].peakBlock, 102);
    assert.equal(s[5].decayFromPeakBp, 18);
    assert.equal(s[7].peakFeePpm, null, "the episode ends at BASE");
    assert.deepEqual(Object.values(ALGEBRA_REGIMES).sort(), ["BASE", "DECAYING", "SPIKE"]);
  });

  test("a rise during decay is a SPIKE again; a bump below the spike threshold stays BASE; a same-block re-read replaces the fee", () => {
    const s = run([100, 3000, 2000, 2600, 2400]);
    assert.deepEqual(s.map((x) => x.regime), ["BASE", "SPIKE", "DECAYING", "SPIKE", "DECAYING"]);
    assert.equal(s[3].peakFeePpm, 3000, "the episode's peak is kept across the re-spike");
    assert.deepEqual(run([100, 130, 140]).map((x) => x.regime), ["BASE", "BASE", "BASE"], "+40 ppm < max(50, 50): not a spike");
    let a = nextAlgebraFeeState(null, { feePpm: 100, blockNumber: 1 }, opts);
    a = nextAlgebraFeeState(a, { feePpm: 3000, blockNumber: 2 }, opts);
    const again = nextAlgebraFeeState(a, { feePpm: 2500, blockNumber: 2 }, opts);
    assert.equal(again.prevFeePpm, 100, "prevFee is the previous BLOCK's fee");
    assert.equal(again.regime, "SPIKE");
    assert.equal(again.observations, a.observations);
    assert.equal(again.window.length, a.window.length);
    assert.equal(nextAlgebraFeeState(a, { feePpm: 70_000, blockNumber: 3 }, opts), a, "an unusable fee keeps the state");
    assert.equal(nextAlgebraFeeState(a, { feePpm: null, blockNumber: 3 }, opts), a);
    // the base re-anchors once the old minimum leaves the window
    const w = run([100, 400, 400, 400, 400], { ...opts, window: 3 });
    assert.equal(w[4].baseFeePpm, 400);
    assert.equal(w[4].regime, "BASE");
  });

  test("algebraDecayView: neighbour spread, unlock fee, DECAYING first (pure, no RPC)", () => {
    const alg = { address: lc(rand()), label: "kitten_WHYPE_USDC", feePpm: 2000 };
    const nb = { address: lc(rand()), label: "prjx_WHYPE_USDC_500", feePpm: 500 };
    const other = lc(rand());
    const fees = new Map([
      [alg.address, { ...run([100, 3000, 2000]).pop(), label: alg.label }],
      [other, { ...run([100, 100]).pop(), label: "kitten_other" }],
    ]);
    const rows = [{ lo: nb, hi: alg, spreadBp: 40, feeBp: 25 }];
    const v = algebraDecayView(fees, rows, 3);
    assert.equal(v[0].pool, "kitten_WHYPE_USDC");
    assert.equal(v[0].regime, "DECAYING");
    assert.equal(v[0].feeDropBp, 10);
    assert.equal(v[0].neighbour, "prjx_WHYPE_USDC_500");
    assert.equal(v[0].neighbourFeeBp, 5);
    assert.equal(v[0].unlockFeeBp, 32, "40 bp spread - 5 bp neighbour fee - 3 bp edge");
    assert.equal(v[0].unlocked, true, "20 bp live fee < 32 bp");
    assert.equal(v[1].regime, "BASE");
    assert.equal(v[1].unlockFeeBp, null, "no neighbour: no unlock fee");
    assert.equal(v[1].unlocked, false);
  });

  const W = TOKENS.WHYPE.address;
  const C = TOKENS.USDC.address;
  const pool = (label, isAlgebra, feePpm) => ({ label, address: lc(rand()), token0: lc(W), token1: lc(C), decimals0: 18, decimals1: 6, feePpm, isAlgebra });
  function poolChain(pools, feeOf, { multicall = false, stats = {} } = {}) {
    const sqrt = sq(40, 18, 6);
    return chain({
      multicall,
      stats,
      views: (to, data) => {
        const p = pools.find((x) => x.address === to);
        if (!p) return null;
        const sel = data.slice(0, 10);
        if (sel === IFACE.pool.getFunction("globalState").selector) return IFACE.pool.encodeFunctionResult("globalState", [sqrt, 0, feeOf(p), 0, 0, true]);
        if (sel === IFACE.pool.getFunction("slot0").selector) return IFACE.pool.encodeFunctionResult("slot0", [sqrt, 0, 0, 0, 0, 0, true]);
        if (sel === IFACE.pool.getFunction("liquidity").selector) return IFACE.pool.encodeFunctionResult("liquidity", [10n ** 18n]);
        return null;
      },
    });
  }

  test("readPoolPrices tracks every Algebra pool per block with ZERO extra reads (plain batches and one aggregate3 alike)", async () => {
    const kitten = pool("kitten_WHYPE_USDC", true, 100);
    const kitten2 = pool("kitten_WHYPE_USDC_base", true, 100);
    const v3 = pool("prjx_WHYPE_USDC_500", false, 500);
    const seq = [100, 3000, 2000, 150, 100];
    let i = 0;
    const feeOf = (p) => (p === kitten ? seq[i] : 100);
    for (const multicall of [false, true]) {
      i = 0;
      const stats = {};
      const { k } = mkKeeper({ rpc: poolChain([kitten, kitten2, v3], feeOf, { multicall, stats }), env: { APEX_WOOFI_SCAN: "0" } });
      k.state.pools = [kitten, kitten2, v3].map((p) => ({ ...p }));
      const regimes = [];
      for (; i < seq.length; i++) {
        const before = { calls: stats.eth_call || 0, agg: stats.aggregate3 || 0, inner: stats.inner || 0, plain: stats.plainCalls || 0 };
        await k.readPoolPrices(() => null, 500 + i);
        if (multicall) {
          assert.equal(stats.aggregate3 - before.agg, 1, "one aggregate3 per block");
          assert.equal(stats.inner - before.inner, 6, "globalState/slot0 + liquidity of 3 pools: nothing more");
          assert.equal((stats.plainCalls || 0) - before.plain, 0);
        } else {
          assert.equal(stats.eth_call - before.calls, 6, "2 reads x 3 pools: the fee tracking adds none");
        }
        regimes.push(k.state.algebraFees.get(kitten.address).regime);
      }
      assert.deepEqual(regimes, ["BASE", "SPIKE", "DECAYING", "DECAYING", "BASE"], `multicall=${multicall}`);
      assert.equal(k.state.algebraFees.size, 2, "only Algebra pools are tracked");
      assert.equal(k.state.algebraFees.get(kitten.address).label, "kitten_WHYPE_USDC");
      assert.equal(k.state.pools[0].feePpm, 100, "the live fee still drives the spread math");
    }
  });

  test("scan event and keeper_status.json carry algebraFees / algebraDecaying", async () => {
    const kitten = pool("kitten_WHYPE_USDC", true, 100);
    const v3 = pool("prjx_WHYPE_USDC_500", false, 500);
    const seq = [100, 3000, 2000];
    let i = 0;
    let blockNo = 700;
    const rpc = poolChain([kitten, v3], (p) => (p === kitten ? seq[i] : 500));
    const base = rpc.call;
    rpc.call = async (m, p) => (m === "eth_getBlockByNumber"
      ? { number: ethers.toQuantity(blockNo), timestamp: ethers.toQuantity(Math.floor(Date.now() / 1000)), baseFeePerGas: ethers.toQuantity(gwei(0.1)), gasLimit: ethers.toQuantity(3_000_000) }
      : base(m, p));
    const { k, dir } = mkKeeper({ rpc, env: { APEX_WOOFI_SCAN: "0", APEX_LIQ_EVERY_N: "1000" } });
    k.state.pools = [{ ...kitten }, { ...v3 }];
    k.state.lastIndexAt = Date.now();                                   // no background index in this test
    let ev;
    for (; i < seq.length; i++, blockNo++) ev = await k.scanOnce();
    assert.equal(ev.algebraFees.length, 1, js(ev.stageErrors));
    assert.equal(ev.algebraFees[0].pool, "kitten_WHYPE_USDC");
    assert.equal(ev.algebraFees[0].regime, "DECAYING");
    assert.equal(ev.algebraFees[0].feeDropBp, 10);
    assert.equal(ev.algebraFees[0].neighbour, "prjx_WHYPE_USDC_500");
    assert.deepEqual(ev.algebraDecaying, ["kitten_WHYPE_USDC"]);
    const status = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf-8"));
    assert.equal(status.algebraFees[0].regime, "DECAYING");
    assert.equal(status.algebraFeePolicy.window, 600);
    assert.equal(status.kitVersion, 2.2, "the arbitrage keeper's status schema is unchanged");
    const last = JSON.parse(fs.readFileSync(path.join(dir, "ws_events.jsonl"), "utf-8").trim().split("\n").pop());
    assert.deepEqual(last.algebraDecaying, ["kitten_WHYPE_USDC"]);
  });

  test("the Algebra thresholds load with defaults and are validated", () => {
    const c = loadConfig({});
    assert.deepEqual([c.algebraSpikeRatio, c.algebraSpikeMinPpm, c.algebraBaseBandPpm, c.algebraFeeWindow], [1.5, 50, 10, 600]);
    assert.throws(() => loadConfig({ APEX_ALGEBRA_SPIKE_RATIO: "1" }), /APEX_ALGEBRA_SPIKE_RATIO/);
    assert.throws(() => loadConfig({ APEX_ALGEBRA_FEE_WINDOW: "1" }), /APEX_ALGEBRA_FEE_WINDOW/);
  });
});

// =================================================================================================================
// 3. Felix CDP keeper
// =================================================================================================================
const TM = rand();
const PF = rand();
const WHYPE = TOKENS.WHYPE.address;
const PRICE = 40n * E18;                                             // HYPE branch: $40 per HYPE (18-decimal price)
const MCR_BP = 12_000;
const q = (n) => ethers.toQuantity(n);
const word = (v) => ethers.AbiCoder.defaultAbiCoder().encode(["uint256"], [v]);
const T = (coll, debt, status = TROVE_STATUS.ACTIVE) => ({ coll: BigInt(Math.round(coll * 1e6)) * 10n ** 12n, debt: BigInt(Math.round(debt * 1e6)) * 10n ** 12n, status });
// ICR 1.1428 < 1.20 (liquidatable) | 1.333 healthy | zombie (status 4) ICR 1.0909 | active small-debt zombie, healthy |
// closed by liquidation | ICR == MCR exactly (healthy: strict <)
const TROVES = () => new Map([
  [11n, T(100, 3500)],
  [12n, T(1000, 30_000)],
  [13n, T(30, 1100, TROVE_STATUS.ZOMBIE)],
  [14n, T(50, 1500)],
  [15n, T(10, 100, TROVE_STATUS.CLOSED_BY_LIQUIDATION)],
  [16n, T(75, 2500)],
]);
const LEGACY = new ethers.Interface([
  "function getTroveEntireDebt(uint256 _troveId) view returns (uint256)",
  "function getTroveEntireColl(uint256 _troveId) view returns (uint256)",
]);

const AP = rand();                                                    // the branch ActivePool
const REG = rand();                                                   // the branch AddressesRegistry
const BO = rand();                                                    // the branch BorrowerOperations

/**
 * A mock Felix chain shaped like the DEPLOYED contracts. The branch AddressesRegistry answers troveManager(),
 * borrowerOperations(), activePool(), priceFeed() and collToken() (regFails: getters that revert; regValues: getters
 * that answer something else). The TroveManager answers getLatestTroveData (the 10-field LatestTroveData tuple, its
 * tail non-zero so decoding by position is proven), shutdownTime(), batchLiquidateTroves and the views, and REVERTS
 * addressesRegistry(), activePool(), getTroveEntireDebt and getTroveEntireColl (legacyAbi: those two answer instead of
 * getLatestTroveData). The PriceFeed answers fetchPrice() and, by feedKind: "lst" priceSource(), "legacy_checked"
 * priceFeedDisabled(), "legacy_unverified" neither (Felix's deployed WHYPE / UBTC feeds). ActivePool answers
 * collToken() (apToken), BorrowerOperations isTemporaryShutdown(), the payout token decimals(). noCode: addresses with
 * no code. Multicall3 aggregate3 runs its calls in order against a fresh per-call balance ledger, so a
 * batchLiquidateTroves inside it credits Multicall3 (msg.sender) in the PAYOUT token with what this chain pays: the
 * 0.5 % collateral bonus x payoutBp for every liquidatable trove not in `skip`, plus gasCompPaid (WHYPE) per trove.
 * `ctl` holds live switches a test may flip mid-run: shutdownTime, tempShutdown, feedDisabled, priceSource,
 * oracleFailure, disabled (a shut-down branch: every flag set, fetchPrice answering (lastGoodPrice, false)).
 */
function felixChain({
  troves = TROVES(), price = PRICE, oracleFailure = false, multicall = true, est = (ids) => 150_000n + 320_000n * BigInt(ids.length),
  failReads = new Set(), skip = new Set(), payoutBp = 10_000n, gasCompPaid = 0n, legacyAbi = false, stats = {}, extra = {}, block = null,
  payoutToken = WHYPE, payoutDecimals = 18, apToken = undefined, activePoolAnswers = true, regFails = new Set(), regValues = {},
  noCode = new Set(), shutdownTime = 0n, priceSource = 0, ctl = {}, batchRevert = null, feedKind = "legacy_checked",
} = {}) {
  const tmI = FELIX_IFACE.troveManager;
  const pfI = FELIX_IFACE.priceFeed;
  const mcI = FELIX_IFACE.multicall3;
  const csI = FELIX_IFACE.collSource;
  const erc = FELIX_IFACE.erc20;
  const regI = FELIX_IFACE.addressesRegistry;
  const boI = FELIX_IFACE.borrowerOperations;
  const TM_EXTRA = new ethers.Interface(["function addressesRegistry() view returns (address)", "function activePool() view returns (address)"]);
  const sel = (i, f) => i.getFunction(f).selector;
  const live = (k, d) => (ctl[k] !== undefined ? ctl[k] : d);
  const ids = () => [...troves.keys()];
  const icrOf = (t, p) => (t.debt === 0n ? ethers.MaxUint256 : (t.coll * p) / t.debt);
  const liquidatable = (id) => {
    const t = troves.get(BigInt(id));
    return Boolean(t) && (t.status === TROVE_STATUS.ACTIVE || t.status === TROVE_STATUS.ZOMBIE) && icrOf(t, price) < BigInt(MCR_BP) * 10n ** 14n;
  };
  const bonus = (t) => {
    let b = (t.coll * 50n) / 10_000n;
    if (b > 2n * E18) b = 2n * E18;
    return (b * payoutBp) / 10_000n;
  };
  const registry = { troveManager: TM, borrowerOperations: BO, activePool: AP, priceFeed: PF, collToken: payoutToken, ...regValues };
  const poolToken = apToken === undefined ? payoutToken : apToken;
  const NO = new Set([...noCode].map(lc));
  const codes = {};
  for (const a of [REG, TM, PF, BO, AP, payoutToken, ...(multicall ? [MULTICALL3] : [])]) if (!NO.has(lc(a))) codes[lc(a)] = "0x6080604052";
  function inner(to, data, ledger) {
    const s = data.slice(0, 10);
    if (to === lc(REG)) {
      const fn = ["troveManager", "borrowerOperations", "activePool", "priceFeed", "collToken"].find((f) => sel(regI, f) === s);
      if (!fn || regFails.has(fn)) return null;
      return regI.encodeFunctionResult(fn, [registry[fn]]);
    }
    if (to === lc(PF)) {
      if (s === sel(pfI, "fetchPrice")) {
        // a disabled Felix feed (an oracle failure, a shut-down branch) answers (lastGoodPrice, false): no failure flag
        const quiet = live("disabled", false) || live("tempShutdown", false) === true || live("feedDisabled", false) === true;
        return pfI.encodeFunctionResult("fetchPrice", [price, quiet ? false : live("oracleFailure", oracleFailure)]);
      }
      if (s === sel(pfI, "priceSource")) {
        if (feedKind !== "lst") return null;                          // a legacy feed reverts priceSource()
        const v = live("disabled", false) ? 2 : live("priceSource", priceSource);
        return v == null ? null : pfI.encodeFunctionResult("priceSource", [v]);
      }
      if (s === sel(pfI, "priceFeedDisabled")) {
        if (feedKind !== "legacy_checked") return null;               // internal on the deployed legacy feeds
        const v = live("disabled", false) ? true : live("feedDisabled", false);
        return v == null ? null : pfI.encodeFunctionResult("priceFeedDisabled", [v]);
      }
      return null;
    }
    if (to === lc(BO) && s === sel(boI, "isTemporaryShutdown")) {
      const v = live("disabled", false) ? true : live("tempShutdown", false);
      return v == null ? null : boI.encodeFunctionResult("isTemporaryShutdown", [v]);
    }
    if (to === lc(AP) && s === sel(csI, "collToken")) return activePoolAnswers ? csI.encodeFunctionResult("collToken", [poolToken]) : null;
    if (to === lc(payoutToken) && s === sel(erc, "decimals")) return payoutDecimals == null ? null : word(BigInt(payoutDecimals));
    if (ledger && to === lc(MULTICALL3) && s === sel(mcI, "getEthBalance")) return word(ledger.native);
    if (ledger && s === sel(erc, "balanceOf")) return word(ledger[to] ?? 0n);
    if (to !== lc(TM)) return null;
    if (s === sel(TM_EXTRA, "addressesRegistry") || s === sel(TM_EXTRA, "activePool")) {
      stats.tmRegistryCalls = (stats.tmRegistryCalls || 0) + 1;
      return null;                                                    // the deployed Felix TroveManager reverts these
    }
    if (s === sel(LEGACY, "getTroveEntireDebt") || s === sel(LEGACY, "getTroveEntireColl")) {
      stats.legacyCalls = (stats.legacyCalls || 0) + 1;
      if (!legacyAbi) return null;                                   // the deployed Felix TroveManager reverts these
      const [id] = LEGACY.decodeFunctionData(s === sel(LEGACY, "getTroveEntireDebt") ? "getTroveEntireDebt" : "getTroveEntireColl", data);
      const t = troves.get(id);
      return word(s === sel(LEGACY, "getTroveEntireDebt") ? t.debt : t.coll);
    }
    const tx = tmI.parseTransaction({ data });
    if (!tx) return null;
    const id = tx.args.length ? tx.args[0] : null;                 // an ethers Result throws past its last field
    const t = typeof id === "bigint" ? troves.get(id) : undefined;
    switch (tx.name) {
      case "getTroveIdsCount": return tmI.encodeFunctionResult(tx.name, [ids().length]);
      case "getTroveFromTroveIdsArray": return tmI.encodeFunctionResult(tx.name, [ids()[Number(id)]]);
      case "getCurrentICR": return failReads.has(id) ? null : tmI.encodeFunctionResult(tx.name, [icrOf(t, tx.args[1])]);
      case "getLatestTroveData":
        if (legacyAbi || failReads.has(id)) return null;
        return tmI.encodeFunctionResult(tx.name, [[t.debt, t.coll, 11n, 12n, 13n, 14n, 15n, 16n, 17n, 18n]]);
      case "getTroveStatus": return tmI.encodeFunctionResult(tx.name, [t.status]);
      case "shutdownTime": {
        const v = live("disabled", false) ? 1_795_000_000n : live("shutdownTime", shutdownTime);
        return v == null ? null : tmI.encodeFunctionResult(tx.name, [v]);
      }
      case "batchLiquidateTroves": {
        if (batchRevert) return batchRevert;
        const paid = [...tx.args[0]].filter((x) => liquidatable(x) && !skip.has(BigInt(x)));
        if (ledger) stats.probes = (stats.probes || 0) + 1;
        else stats.liquidationSims = (stats.liquidationSims || 0) + 1;
        if (!paid.length) return Object.assign(new Error("execution reverted"), { data: tmI.encodeErrorResult("NothingToLiquidate", []) });
        if (ledger) {
          for (const x of paid) {
            ledger[lc(payoutToken)] = (ledger[lc(payoutToken)] ?? 0n) + bonus(troves.get(BigInt(x)));
            ledger[lc(WHYPE)] = (ledger[lc(WHYPE)] ?? 0n) + gasCompPaid;
          }
        }
        return "0x";
      }
      default: return null;
    }
  }
  const call = async (method, params = []) => {
    stats[method] = (stats[method] || 0) + 1;
    if (extra[method]) return extra[method](params);
    switch (method) {
      case "eth_getCode": return codes[lc(params[0])] ?? "0x";
      case "eth_chainId": return "0x3e7";
      case "eth_usingBigBlocks": return false;
      case "eth_getBlockByNumber":
        return block ? block() : { number: "0x64", timestamp: q(Math.floor(Date.now() / 1000)), baseFeePerGas: q(gwei(0.1)), gasLimit: q(3_000_000) };
      case "eth_estimateGas": {
        stats.estimates = (stats.estimates || 0) + 1;
        const [list] = tmI.decodeFunctionData("batchLiquidateTroves", params[0].data);
        return q(est(list));
      }
      case "eth_call": {
        const tx = params[0];
        if (tx.to === "0x0000000000000000000000000000000000000807") {
          const shift = { 0: 17n, 1: 16n, 159: 14n }[BigInt(tx.data)];
          return word(live("corePrice", price) / 10n ** shift);
        }
        if (multicall && lc(tx.to) === lc(MULTICALL3)) {
          stats.aggregate3 = (stats.aggregate3 || 0) + 1;
          const [calls] = mcI.decodeFunctionData("aggregate3", tx.data);
          const ledger = { [lc(WHYPE)]: 1000n * E18, [lc(payoutToken)]: 1000n * E18, native: 5n * E18 };   // Multicall3's balances before
          const rows = calls.map((c) => {
            stats.inner = (stats.inner || 0) + 1;
            try {
              const v = inner(lc(c.target), c.callData, ledger);
              return v == null || v instanceof Error ? [false, "0x"] : [true, v];
            } catch {
              return [false, "0x"];
            }
          });
          return mcI.encodeFunctionResult("aggregate3", [rows]);
        }
        stats.plainCalls = (stats.plainCalls || 0) + 1;
        const v = inner(lc(tx.to), tx.data, null);
        if (v instanceof Error) throw v;
        if (v == null) throw Object.assign(new Error("execution reverted"), { code: 3, data: "0x" });
        return v;
      }
      default: throw new Error(`unexpected ${method}`);
    }
  };
  return {
    call,
    stats,
    async batch(reqs) {
      return Promise.all(reqs.map(async ([m, p]) => {
        try {
          return { ok: true, result: await call(m, p) };
        } catch (err) {
          return { ok: false, error: { message: err.message, data: err.data } };
        }
      }));
    },
  };
}

const felixEnv = (o = {}) => ({ APEX_FELIX_TROVE_MANAGERS: `HYPE:${REG}:18:${MCR_BP}`, ...o });
const okReceipt = (h) => ({ transactionHash: h, blockNumber: "0x65", status: "0x1", gasUsed: q(700_000), effectiveGasPrice: q(gwei(0.2)) });

/** The broadcasting provider: ONLY `send` (as an ethers JsonRpcProvider exposes it). Nonces, balance, big blocks, the
 * broadcast, the lookup and the receipt are answered here (mutable through .st); everything else goes to `chainRpc`.
 * An accepted broadcast consumes the nonce (as a chain does), so consecutive sends never reuse one. */
function stubProvider(chainRpc, { balance = 10n * E18, pending = 7, latest = 7, receipt = okReceipt, sendErr = null, seen = null, bigBlocks = false, stats = {}, overrides = {} } = {}) {
  const st = { balance, pending, latest, receipt, sendErr, seen, bigBlocks };
  return {
    st,
    send: async (m, params = []) => {
      stats[m] = (stats[m] || 0) + 1;
      if (overrides[m]) return overrides[m](params);
      switch (m) {
        case "eth_getTransactionCount": return q(params[1] === "pending" ? st.pending : st.latest);
        case "eth_getBalance": return q(st.balance);
        case "eth_usingBigBlocks":
          if (st.bigBlocks instanceof Error) throw st.bigBlocks;
          return st.bigBlocks;
        case "eth_sendRawTransaction":
          stats.broadcasts = (stats.broadcasts || 0) + 1;
          stats.signed = params[0];
          if (st.sendErr) throw st.sendErr;
          st.latest += 1;
          st.pending = st.latest;
          return ethers.Transaction.from(params[0]).hash;
        case "eth_getTransactionByHash": return st.seen;
        case "eth_getTransactionReceipt": return st.receipt(params[0]);
        default: return chainRpc.call(m, params);
      }
    },
  };
}

function stubSigner(stats = {}, { onSign = null } = {}) {
  const w = ethers.Wallet.createRandom();
  return {
    wallet: w,
    getAddress: async () => w.address,
    signTransaction: async (tx) => {
      stats.signs = (stats.signs || 0) + 1;
      const s = await w.signTransaction(tx);
      if (onSign) await onSign(s);
      return s;
    },
  };
}

function mkFelix({ rpc, env = {}, signer = null, provider = null, mids = { HYPE: 40 }, now = () => Date.now(), sleepFn = undefined, dir = tmp("felix"), logs = [], globalHaltFile } = {}) {
  const config = loadFelixConfig(felixEnv(env));
  const k = createFelixKeeper({ rpc, config, signer, provider, mids: async () => mids, stateDir: dir, globalHaltFile, now, log: (m) => logs.push(m), sleepFn, receiptPollMs: 500 });
  return { k, config, dir, logs };
}

/** An armed keeper on `rpc` with a stub provider over `bcastRpc` (default: the same chain). */
async function armed({ rpc = felixChain(), bcastRpc = null, env = {}, prov = {}, sign = {}, signHook = null, dir = tmp("armed"), now, sleepFn, globalHaltFile } = {}) {
  const pstats = sign;
  const provider = stubProvider(bcastRpc || rpc, { stats: pstats, ...prov });
  const signer = stubSigner(pstats, { onSign: signHook });
  const { k, logs } = mkFelix({ rpc, env: { APEX_FELIX_LIVE_ARMED: "1", ...env }, signer, provider, dir, now, sleepFn, globalHaltFile });
  const info = await k.init();
  return { k, info, provider, signer, pstats, dir, logs };
}

describe("Felix CDP keeper: config and address book", () => {
  test("defaults: disarmed, WHYPE / UBTC / kHYPE / UETH descriptors with NO addresses (each skipped), small-block cap 2.5M, ETH_GAS_COMPENSATION 0", () => {
    const c = loadFelixConfig({});
    assert.equal(c.liveArmed, false);
    assert.deepEqual(c.branches.map((b) => b.branch), ["WHYPE", "UBTC", "kHYPE", "UETH"]);
    assert.ok(c.branches.every((b) => b.troveManager === "" && b.priceFeed === ""), "no unverified address ships");
    assert.deepEqual(DEFAULT_FELIX_BRANCHES.map((b) => b.mcrBp), [12_000, 11_000, 12_000, 11_000]);
    assert.deepEqual(DEFAULT_FELIX_BRANCHES.map((b) => [b.collDecimals, b.collToken]), [[18, null], [18, null], [18, null], [18, null]], "UBTC pays 18-decimal feUBTC");
    assert.equal(c.maxTxGas, 2_500_000);
    assert.equal(FELIX_SMALL_BLOCK_GAS_CAP, 2_500_000);
    assert.equal(c.collCompBp, 50, "0.5 % of the collateral");
    assert.equal(c.maxRollingRevertGasUsd, 25);
    assert.equal(c.maxGasGwei, 500, "the arbitrage keeper's crash-day all-in cap");
    assert.throws(() => loadFelixConfig({ APEX_FELIX_MAX_TX_GAS: "2500001" }), /APEX_FELIX_MAX_TX_GAS/, "the cap cannot be raised");
    assert.equal(loadFelixConfig({ APEX_FELIX_LIVE_ARMED: "true" }).liveArmed, false, "only the exact 1 arms");
  });

  test("APEX_FELIX_TROVE_MANAGERS: branch:addressesRegistry:decimals:mcrBp[:troveManager:priceFeed:collToken] and JSON; malformed refuses", () => {
    const r = rand();
    const a = rand();
    const b = rand();
    const ct = rand();
    const c = parseFelixBranches(`HYPE:${r}:18:12000,UBTC:none:18:11000,XYZ:${r}:18:13000:${a}:${b}:${ct},ABC:${r}:18:12000:::`);
    assert.equal(c[0].addressesRegistry, r);
    assert.equal(c[0].troveManager, "", "the live addresses are read from the registry");
    assert.equal(c[0].collToken, null);
    assert.equal(c[1].addressesRegistry, "", "no registry: the branch is unset (skipped)");
    assert.deepEqual([c[2].troveManager, c[2].priceFeed, c[2].collToken], [a, b, ct], "configured values are EXPECTED values");
    assert.equal(c[3].troveManager, "");
    const j = parseFelixBranches(JSON.stringify([{ branch: "kHYPE", addressesRegistry: r, troveManager: a, collDecimals: 18, mcrBp: 12000 }]));
    assert.equal(j[0].addressesRegistry, r);
    assert.equal(j[0].troveManager, a);
    assert.equal(j[0].collToken, null);
    for (const bad of [
      `HYPE:${r}:18`, `HYPE:0x1234:18:12000`, `HYPE:${r}:18:10000`, `HYPE:${r}:18:12000.5`, `HY-PE:${r}:18:12000`,
      `HYPE:${r}:18:12000,hype:${r}:18:12000`, "[not json", "{}", `HYPE:${r}:18:12000:${a}:${b}:0xnope`,
      `HYPE:${a}:${b}:18:12000`, `HYPE:${a}:${b}:18:12000:${ct}`, `HYPE:${r}:18:12000:${a}`,
    ]) assert.throws(() => parseFelixBranches(bad), /APEX_FELIX_TROVE_MANAGERS/, bad);
  });
});

describe("Felix CDP keeper: pure math (exact BigInt)", () => {
  const branch = { branch: "HYPE", mcrBp: MCR_BP };
  const ctx = { priceE18: PRICE, hypeUsdE18: usdToE18(40), minDebtWei: 2000n * E18, gasCompWei: 0n, collCompBp: 50, collCompCapRaw: collCompCapRaw(2, 18), atRiskMarginBp: 1000 };
  const row = (id) => ({ troveId: id, ...TROVES().get(id), icr: (TROVES().get(id).coll * PRICE) / TROVES().get(id).debt });

  test("0.5 % collateral bonus (no phantom gas compensation), strict ICR < MCR, zombies, closed troves, unreadable rows", () => {
    const t11 = evaluateTroveCandidate(row(11n), branch, ctx);
    assert.equal(t11.liquidatable, true);
    assert.equal(t11.zombie, false);
    assert.equal(t11.collBonusQty, 5n * 10n ** 17n, "0.5 % of 100 HYPE");
    assert.equal(t11.collBonusUsdE18, 20n * E18);
    assert.equal(t11.gasCompUsdE18, 0n, "Felix ETH_GAS_COMPENSATION = 0");
    assert.equal(t11.grossUsdE18, 20n * E18);
    const withComp = evaluateTroveCandidate(row(11n), branch, { ...ctx, gasCompWei: 37_500_000_000_000_000n });
    assert.equal(withComp.grossUsdE18, 215n * 10n ** 17n, "a configured gas compensation is counted at the HYPE price");
    const z = evaluateTroveCandidate(row(13n), branch, ctx);
    assert.equal(z.zombie, true);
    assert.equal(z.liquidatable, true);
    assert.equal(z.reason, "ZOMBIE_BELOW_MCR");
    assert.equal(z.grossUsdE18, 6n * E18);
    const small = evaluateTroveCandidate(row(14n), branch, ctx);
    assert.equal(small.zombie, true, "active with 0 < debt < MIN_DEBT is a zombie");
    assert.equal(small.liquidatable, false, "a zombie above MCR is not liquidatable");
    assert.equal(evaluateTroveCandidate(row(12n), branch, ctx).reason, "HEALTHY");
    assert.equal(evaluateTroveCandidate(row(15n), branch, ctx).reason, "STATUS_3");
    const eq = evaluateTroveCandidate(row(16n), branch, ctx);
    assert.equal(eq.icr, 12n * 10n ** 17n);
    assert.equal(eq.liquidatable, false, "ICR == MCR is healthy (strict <)");
    assert.equal(evaluateTroveCandidate({ troveId: 9n, error: "TROVE_UNREADABLE" }, branch, ctx).liquidatable, false);
    const mismatch = evaluateTroveCandidate({ ...row(11n), icr: row(11n).icr / 2n }, branch, ctx);
    assert.equal(mismatch.reason, "ICR_MISMATCH");
    assert.equal(evaluateTroveCandidate(row(11n), branch, { ...ctx, hypeUsdE18: null }).grossUsdE18, null, "no HYPE price: no reward value");
    assert.equal(evaluateTroveCandidate(row(11n), branch, { ...ctx, collCompCapRaw: 10n ** 17n }).collBonusQty, 10n ** 17n, "capped");
  });

  test("felixProfitCheck: gross - gasCost >= minProfit and gas <= 2.5M (gas cost rounds up)", () => {
    const ok = felixProfitCheck({ grossUsdE18: 20n * E18, gasUnits: 470_000, gasPriceWei: gwei(0.21), hypeUsdE18: usdToE18(40), minProfitUsdE18: usdToE18(0.5) });
    assert.equal(ok.ok, true);
    assert.equal(ok.gasCostUsdE18, 3_948_000_000_000_000n, "98,700 gwei x $40");
    assert.equal(ok.netUsdE18, 20n * E18 - 3_948_000_000_000_000n);
    assert.equal(felixProfitCheck({ grossUsdE18: 20n * E18, gasUnits: 2_500_001, gasPriceWei: 1n, hypeUsdE18: E18, minProfitUsdE18: 1n }).reason, "GAS_ABOVE_SMALL_BLOCK_CAP");
    assert.equal(felixProfitCheck({ grossUsdE18: 4n * 10n ** 17n, gasUnits: 470_000, gasPriceWei: gwei(0.21), hypeUsdE18: usdToE18(40), minProfitUsdE18: usdToE18(0.5) }).reason, "BELOW_MIN_PROFIT");
    assert.equal(felixProfitCheck({ grossUsdE18: E18, gasUnits: 1, gasPriceWei: 1n, hypeUsdE18: null, minProfitUsdE18: 1n }).reason, "NO_HYPE_PRICE");
    assert.equal(felixProfitCheck({ grossUsdE18: 0n, gasUnits: 1, gasPriceWei: 1n, hypeUsdE18: 1n, minProfitUsdE18: 0n }).gasCostUsdE18, 1n, "a fraction is charged as 1");
  });

  test("buildBatchLiquidationPlan: highest reward first, marginal gas, maxBatch and the small-block gas cap", () => {
    const evals = [11n, 12n, 13n, 14n, 15n, 16n].map((id) => evaluateTroveCandidate(row(id), branch, ctx));
    const opts = { branch: "HYPE", troveManager: TM, gasPriceWei: gwei(0.21), hypeUsdE18: usdToE18(40), minProfitUsdE18: usdToE18(0.5) };
    const p = buildBatchLiquidationPlan(evals, opts);
    assert.equal(p.ok, true, p.reason);
    assert.deepEqual(p.troveIds, [11n, 13n]);
    assert.equal(p.zombies, 1);
    assert.equal(p.gasUnits, 150_000n + 2n * 320_000n);
    assert.equal(p.grossUsdE18, 26n * E18);
    assert.equal(buildBatchLiquidationPlan(evals, { ...opts, maxBatch: 1 }).troveIds.length, 1);
    assert.deepEqual(buildBatchLiquidationPlan(evals, { ...opts, perTroveGas: 1_200_000 }).troveIds, [11n], "only 1 trove fits a small block");
    assert.equal(buildBatchLiquidationPlan(evals, { ...opts, perTroveGas: 2_400_000 }).reason, "GAS_ABOVE_SMALL_BLOCK_CAP");
    assert.equal(buildBatchLiquidationPlan(evals.filter((e) => !e.liquidatable), opts).reason, "NOTHING_LIQUIDATABLE");
    assert.deepEqual(buildBatchLiquidationPlan(evals, { ...opts, gasPriceWei: gwei(500) }).troveIds, [11n], "the $6 zombie does not pay 320k gas at 500 gwei ($6.40)");
  });
});

describe("review fix 1: the deployed Felix TroveManager ABI (getLatestTroveData)", () => {
  test("3 reads per trove: getCurrentICR + getLatestTroveData + getTroveStatus; no getTroveEntireDebt / getTroveEntireColl at all", () => {
    assert.equal(TROVE_READS_PER_TROVE, 3);
    assert.equal(FELIX_IFACE.troveManager.getFunction("getTroveEntireDebt"), null);
    assert.equal(FELIX_IFACE.troveManager.getFunction("getTroveEntireColl"), null);
    const fn = FELIX_IFACE.troveManager.getFunction("getLatestTroveData");
    assert.equal(fn.outputs[0].components.length, 10, "the 10-field LatestTroveData tuple");
    assert.deepEqual(fn.outputs[0].components.slice(0, 2).map((c) => c.name), ["entireDebt", "entireColl"]);
    const calls = encodeTroveReadCalls(TM, [11n, 12n], PRICE);
    assert.equal(calls.length, 6);
    const parsed = calls.map(([, [tx]]) => FELIX_IFACE.troveManager.parseTransaction({ data: tx.data }));
    assert.deepEqual(parsed.slice(0, 3).map((t) => t.name), ["getCurrentICR", "getLatestTroveData", "getTroveStatus"]);
    assert.equal(parsed[0].args[1], PRICE);
  });

  test("entireDebt / entireColl decode by position from the tuple (Multicall3 and plain batches); a partial answer fails closed", async () => {
    const ids = [11n, 12n, 13n];
    for (const multicall of [true, false]) {
      const stats = {};
      const rpc = felixChain({ multicall, stats, failReads: new Set([12n]) });
      const rows = decodeTroveReads(ids, await readManyMulticall(rpc, encodeTroveReadCalls(TM, ids, PRICE), { chunkSize: 200 }));
      if (multicall) assert.equal(stats.aggregate3, 1, "9 reads in one aggregate3");
      assert.equal(rows[0].debt, 3500n * E18, "word 0 of the tuple, not its non-zero tail");
      assert.equal(rows[0].coll, 100n * E18, "word 1 of the tuple");
      assert.equal(rows[0].icr, (100n * E18 * PRICE) / (3500n * E18));
      assert.equal(rows[1].error, "TROVE_UNREADABLE");
      assert.equal(rows[2].status, TROVE_STATUS.ZOMBIE);
    }
  });

  test("the keeper reads only getLatestTroveData; a TroveManager without it (old ABI) is never liquidated on", async () => {
    const stats = {};
    const { k } = mkFelix({ rpc: felixChain({ stats }) });
    await k.init();
    const ev = await k.scanOnce();
    assert.deepEqual(ev.opportunity.troveIds, ["11", "13"]);
    assert.equal(stats.legacyCalls, undefined, "getTroveEntireDebt / getTroveEntireColl are never called");
    const legacy = mkFelix({ rpc: felixChain({ legacyAbi: true }) }).k;
    await legacy.init();
    const lev = await legacy.scanOnce();
    assert.equal(lev.opportunity, null);
    assert.equal(lev.branches[0].unreadable, 6, "every trove unreadable: nothing planned");
  });
});

describe("Felix CDP keeper: dry run, simulation and the proceeds probe", () => {
  test("dry run (APEX_FELIX_LIVE_ARMED=0): plans, simulates, estimates and probes proceeds, NEVER signs or broadcasts", async () => {
    const stats = {};
    const pstats = {};
    const rpc = felixChain({ stats });
    const { k, dir } = mkFelix({ rpc, signer: stubSigner(pstats), provider: stubProvider(rpc, { stats: pstats }) });
    const info = await k.init();
    assert.equal(info.armed, false);
    assert.equal(info.mode, FELIX_MODE_DRY_RUN);
    assert.equal(info.liquidator, VIRTUAL_LIQUIDATOR, "a signer is ignored while disarmed");
    assert.equal(pstats.eth_usingBigBlocks, undefined, "nothing armed-only is even asked");
    const ev = await k.scanOnce();
    assert.equal(ev.mode, FELIX_MODE_DRY_RUN);
    assert.equal(ev.liveBroadcast, false);
    assert.equal(ev.executionResult.status, "DRY_RUN_NOT_ARMED");
    assert.deepEqual(ev.opportunity.troveIds, ["11", "13"]);
    assert.equal(ev.opportunity.zombies, 1);
    assert.equal(ev.opportunity.probedUsd, 26, "0.65 WHYPE paid to the liquidator x $40");
    assert.ok(ev.opportunity.netUsdAfterProbe > 18.19 && ev.opportunity.netUsdAfterProbe < 18.20, js(ev.opportunity));
    assert.ok(Number(ev.opportunity.gasLimit) <= FELIX_SMALL_BLOCK_GAS_CAP);
    assert.equal(ev.branches[0].zombies, 2);
    assert.equal(ev.branches[0].zombiesLiquidatable, 1);
    assert.equal(stats.liquidationSims, 1, "batchLiquidateTroves eth_call from the liquidator");
    assert.equal(stats.estimates, 1);
    assert.equal(stats.probes, 1, "one proceeds probe");
    assert.equal(pstats.signs, undefined, "never signed");
    assert.equal(pstats.broadcasts, undefined, "never broadcast");
    const status = JSON.parse(fs.readFileSync(path.join(dir, "felix_keeper_status.json"), "utf-8"));
    assert.equal(status.mode, FELIX_MODE_DRY_RUN);
    assert.equal(status.kitVersion, 2.4);
    assert.equal(status.policy.gasCompWei, "0");
    assert.equal(status.policy.operatorFloorHype, "0.15");
    assert.ok(!fs.existsSync(path.join(dir, "felix_keeper_status.json.tmp")), "written atomically");
    assert.equal(JSON.parse(fs.readFileSync(path.join(dir, "felix_events.jsonl"), "utf-8").trim().split("\n").pop()).executionResult.status, "DRY_RUN_NOT_ARMED");
  });

  test("unset default branches are skipped; no code keeps a branch off", async () => {
    const stats = {};
    const k = createFelixKeeper({ rpc: felixChain({ stats }), config: loadFelixConfig({}), mids: async () => ({ HYPE: 40 }), stateDir: tmp("unset"), log: () => {} });
    const info = await k.init();
    assert.ok(info.branches.every((b) => !b.ok && /UNSET/.test(b.reason)));
    const ev = await k.scanOnce();
    assert.equal(ev.opportunity, null);
    assert.equal(ev.skippedBranches.length, 4);
    assert.equal(stats.liquidationSims, undefined);
    const noCode = mkFelix({ rpc: felixChain({ extra: { eth_getCode: () => "0x" } }) }).k;
    await noCode.init();
    assert.equal(noCode.state.branches[0].reason, "UNVERIFIED: NO_CODE_AT_ADDRESSES_REGISTRY");
  });

  test("an estimate above the 2.5M small-block cap shrinks the batch; a single trove above it is rejected", async () => {
    const stats = {};
    const troves = TROVES();
    troves.set(17n, T(200, 7000));
    const shrink = mkFelix({ rpc: felixChain({ troves, stats, est: (ids) => 1_000_000n * BigInt(ids.length) }) }).k;
    await shrink.init();
    const ev = await shrink.scanOnce();
    assert.deepEqual(ev.opportunity.troveIds, ["17", "11"], "3 troves (3M) -> the 2 most valuable (2M)");
    assert.equal(stats.estimates, 2);
    const big = mkFelix({ rpc: felixChain({ troves: new Map([[11n, T(100, 3500)]]), est: () => 2_600_000n }) }).k;
    await big.init();
    const ev2 = await big.scanOnce();
    assert.equal(ev2.opportunity, null);
    assert.match(ev2.tried[0].reason, /GAS_ABOVE_SMALL_BLOCK_CAP/);
  });
});

describe("review fix 2: big blocks and the HYPE floor cannot be bypassed", () => {
  test("arming requires eth_usingBigBlocks to answer exactly false on the BROADCAST endpoint (error, true, unsupported, non-boolean refuse)", async () => {
    for (const answer of [new Error("the method eth_usingBigBlocks does not exist"), true, "false", null, 0, "0x0"]) {
      await assert.rejects(
        armed({ prov: { bigBlocks: answer } }),
        /refusing to arm: BIG_BLOCKS/,
        `answer ${String(answer)}`,
      );
    }
    await assert.rejects(mkFelix({ rpc: felixChain(), env: { APEX_FELIX_LIVE_ARMED: "1" } }).k.init(), /APEX_FELIX_KEEPER_KEY/);
    await assert.rejects(mkFelix({ rpc: felixChain(), env: { APEX_FELIX_LIVE_ARMED: "1" }, signer: stubSigner(), provider: {} }).k.init(), /broadcasting provider/);
  });

  test("before EVERY send the broadcast endpoint is asked again: an error refuses, true halts (the scan RPC's false is not enough)", async () => {
    const a = await armed();
    assert.equal(a.info.bigBlocks.usingBigBlocks, false);
    a.provider.st.bigBlocks = new Error("method not found");
    const e1 = await a.k.scanOnce();
    assert.equal(e1.executionResult.status, "SKIP_BIG_BLOCKS_UNVERIFIED");
    assert.equal(a.pstats.signs, undefined);
    a.provider.st.bigBlocks = "nope";
    assert.equal((await a.k.scanOnce()).executionResult.status, "SKIP_BIG_BLOCKS_UNVERIFIED");
    a.provider.st.bigBlocks = true;
    const e3 = await a.k.scanOnce();
    assert.equal(e3.executionResult.status, "HALT_BIG_BLOCKS");
    assert.ok(fs.existsSync(path.join(a.dir, "felix_HALT")));
    assert.equal(a.pstats.signs, undefined, "nothing was ever signed");
  });

  test("the liquidator floor is max(APEX_FELIX_MIN_OPERATOR_HYPE, 0.15 HYPE) in exact wei", async () => {
    assert.equal(FELIX_MIN_OPERATOR_FLOOR_WEI, 150_000_000_000_000_000n);
    for (const v of ["0", "0.01", "0.149999999999999999", ""]) assert.equal(loadFelixConfig({ APEX_FELIX_MIN_OPERATOR_HYPE: v }).operatorFloorWei, FELIX_MIN_OPERATOR_FLOOR_WEI, v);
    assert.equal(loadFelixConfig({ APEX_FELIX_MIN_OPERATOR_HYPE: "1" }).operatorFloorWei, E18, "a higher floor is kept");
    const a = await armed({ env: { APEX_FELIX_MIN_OPERATOR_HYPE: "0" }, prov: { balance: FELIX_MIN_OPERATOR_FLOOR_WEI - 1n } });
    assert.equal(a.k.floorWei, FELIX_MIN_OPERATOR_FLOOR_WEI);
    const ev = await a.k.scanOnce();
    assert.equal(ev.executionResult.status, "HALT_OPERATOR_HYPE_FLOOR", "APEX_FELIX_MIN_OPERATOR_HYPE=0 did not lower the floor");
    assert.ok(fs.existsSync(path.join(a.dir, "felix_HALT")));
    assert.equal(a.pstats.signs, undefined);
  });
});

describe("review fix 3: HALT and the persisted breaker state are re-checked after signing", () => {
  test("a HALT created while signing: the signed transaction is discarded, never broadcast, no pending record", async () => {
    const dir = tmp("race");
    const a = await armed({ dir, signHook: () => fs.writeFileSync(path.join(dir, "HALT"), "owner kill switch during signing\n") });
    const ev = await a.k.scanOnce();
    assert.equal(ev.executionResult.status, "BREAKER_BLOCKED_AFTER_SIGN");
    assert.match(ev.executionResult.reason, /HALT/);
    assert.equal(a.pstats.signs, 1);
    assert.equal(a.pstats.broadcasts, undefined, "eth_sendRawTransaction never called");
    assert.ok(!fs.existsSync(path.join(dir, "felix_pending_tx.json")));
  });

  test("felix_breaker_state.json corrupted while signing: fail closed (BREAKER_STATE_CORRUPT, HALT written), nothing broadcast", async () => {
    const dir = tmp("corrupt-sign");
    const a = await armed({ dir, signHook: () => fs.writeFileSync(path.join(dir, "felix_breaker_state.json"), "{\"day\":\"20") });
    const ev = await a.k.scanOnce();
    assert.equal(ev.executionResult.status, "BREAKER_BLOCKED_AFTER_SIGN");
    assert.match(ev.executionResult.reason, /BREAKER_STATE_CORRUPT/);
    assert.ok(fs.existsSync(path.join(dir, "felix_HALT")));
    assert.equal(a.pstats.broadcasts, undefined);
  });

  test("the shared Breaker re-reads its state file on every canBroadcast: truncation mid-run fails closed; deletion resets nothing", () => {
    const dir = tmp("brk");
    const state = path.join(dir, "breaker_state.json");
    const halt = path.join(dir, "HALT");
    const b = new Breaker({ maxConsecutiveReverts: 3, maxDailyGasWei: E18, haltFile: halt, stateFile: state });
    b.record({ status: "EXECUTED_PROFIT_CAPTURED", gasWei: 77n });
    assert.equal(b.canBroadcast().ok, true);
    fs.writeFileSync(state, "{\"day\":\"20");
    const g = b.canBroadcast();
    assert.equal(g.ok, false);
    assert.match(g.reason, /BREAKER_STATE_CORRUPT/);
    assert.ok(fs.existsSync(halt), "a HALT is written");
    assert.equal(fs.readFileSync(state, "utf-8"), "{\"day\":\"20", "the corrupt file is kept as evidence");
    const dir2 = tmp("brk2");
    const state2 = path.join(dir2, "breaker_state.json");
    const b2 = new Breaker({ maxConsecutiveReverts: 3, maxDailyGasWei: E18, haltFile: path.join(dir2, "HALT"), stateFile: state2 });
    b2.record({ status: "EXECUTED_PROFIT_CAPTURED", gasWei: 55n });
    fs.rmSync(state2);
    assert.equal(b2.canBroadcast().ok, true);
    assert.equal(JSON.parse(fs.readFileSync(state2, "utf-8")).dailyGasWei, "55", "re-written from memory: the day's spend survives");
    fs.writeFileSync(state2, JSON.stringify({ day: "2026-11-27", dailyGasWei: "not-wei" }));
    assert.match(b2.canBroadcast().reason, /BREAKER_STATE_CORRUPT/, "an invalid field is corrupt too");
  });
});

describe("review fix 4: durable pending lock, AMBIGUOUS_SEND never downgraded", () => {
  test("a send error the endpoint cannot show is AMBIGUOUS_SEND (HALT + pending record) and every send waits for on-chain reconciliation", async () => {
    const dir = tmp("ambig");
    const a = await armed({ dir, prov: { sendErr: new Error("connection reset"), seen: null, receipt: () => null } });
    const ev = await a.k.scanOnce();
    assert.equal(ev.executionResult.status, "AMBIGUOUS_SEND");
    assert.ok(fs.existsSync(path.join(dir, "felix_HALT")));
    const rec = JSON.parse(fs.readFileSync(path.join(dir, "felix_pending_tx.json"), "utf-8"));
    assert.equal(rec.schema, PENDING_TX_SCHEMA);
    assert.equal(rec.hash, ethers.Transaction.from(a.pstats.signed).hash, "the record was written before the broadcast");
    assert.equal(rec.nonce, 7);
    assert.deepEqual(rec.troveIds, ["11", "13"]);
    fs.rmSync(path.join(dir, "felix_HALT"));                                // the owner deletes felix_HALT: still locked
    const e2 = await a.k.scanOnce();
    assert.equal(e2.executionResult.status, "SKIP_PENDING_TX_UNRECONCILED");
    assert.match(e2.pendingTx.reason, /PENDING_TX_UNRECONCILED/);
    assert.equal(a.pstats.broadcasts, 1, "never re-sent");
    a.provider.st.latest = 8;                                          // the nonce was mined: reconciled
    a.provider.st.pending = 8;
    a.provider.st.sendErr = null;
    a.provider.st.receipt = okReceipt;
    const e3 = await a.k.scanOnce();
    assert.equal(e3.executionResult.status, "EXECUTED_PROFIT_CAPTURED", js(e3.executionResult));
    assert.equal(a.k.state.totals.reconciled, 1);
    assert.equal(ethers.Transaction.from(a.pstats.signed).nonce, 8);
    assert.ok(!fs.existsSync(path.join(dir, "felix_pending_tx.json")), "cleared after the receipt");
  });

  test("a failed lookup is AMBIGUOUS too (never BROADCAST_ERROR); a visible transaction is waited on", async () => {
    const a = await armed({ prov: { sendErr: new Error("bad gateway"), overrides: { eth_getTransactionByHash: () => { throw new Error("lookup down"); } } } });
    assert.equal((await a.k.scanOnce()).executionResult.status, "AMBIGUOUS_SEND");
    const b = await armed({ prov: { sendErr: new Error("already known"), seen: { hash: "seen" } } });
    const ev = await b.k.scanOnce();
    assert.equal(ev.executionResult.status, "EXECUTED_PROFIT_CAPTURED");
    assert.ok(!fs.existsSync(path.join(b.dir, "felix_pending_tx.json")));
  });

  test("no receipt in time: TX_TIMEOUT keeps the record; a later receipt reconciles it and charges its gas", async () => {
    let t = Date.now();
    const a = await armed({ env: { APEX_FELIX_TX_TIMEOUT_MS: "2000" }, prov: { receipt: () => null }, now: () => t, sleepFn: async (ms) => { t += ms; } });
    const ev = await a.k.scanOnce();
    assert.equal(ev.executionResult.status, "TX_TIMEOUT");
    assert.ok(fs.existsSync(path.join(a.dir, "felix_pending_tx.json")));
    assert.ok(fs.existsSync(path.join(a.dir, "felix_HALT")));
    const gasBefore = a.k.state.breaker.dailyGasWei;
    a.provider.st.receipt = okReceipt;
    const e2 = await a.k.scanOnce();
    assert.equal(e2.pendingTx, null, "reconciled by its receipt");
    assert.ok(!fs.existsSync(path.join(a.dir, "felix_pending_tx.json")));
    assert.equal(a.k.state.breaker.dailyGasWei - gasBefore, 700_000n * gwei(0.2), "the mined gas is charged on reconciliation");
    assert.equal(e2.executionResult.status, "BREAKER_BLOCKED", "the HALT still waits for the owner");
    assert.equal(a.pstats.broadcasts, 1);
  });

  test("an unwritable pending record means nothing is sent; a corrupt one blocks every send", async () => {
    const dir = tmp("unwritable");
    fs.mkdirSync(path.join(dir, "felix_pending_tx.json.tmp"), { recursive: true });
    const a = await armed({ dir });
    const ev = await a.k.scanOnce();
    assert.equal(ev.executionResult.status, "SKIP_PENDING_RECORD_UNWRITABLE");
    assert.equal(a.pstats.signs, 1);
    assert.equal(a.pstats.broadcasts, undefined);
    const dir2 = tmp("corrupt-pending");
    fs.writeFileSync(path.join(dir2, "felix_pending_tx.json"), "{oops");
    const b = await armed({ dir: dir2 });
    assert.match(b.info.pending.reason, /PENDING_TX_RECORD_CORRUPT/);
    const e2 = await b.k.scanOnce();
    assert.equal(e2.executionResult.status, "SKIP_PENDING_TX_UNRECONCILED");
    assert.equal(b.pstats.signs, undefined);
  });

  test("armed happy path: a direct-EOA batch to the TroveManager, charged, record cleared", async () => {
    const a = await armed();
    assert.equal(a.info.mode, FELIX_MODE_ARMED);
    assert.equal(a.info.liquidator, a.signer.wallet.address);
    const ev = await a.k.scanOnce();
    assert.equal(ev.executionResult.status, "EXECUTED_PROFIT_CAPTURED", js(ev.executionResult));
    assert.equal(ev.executionResult.probedUsd, 26);
    const tx = ethers.Transaction.from(a.pstats.signed);
    assert.equal(lc(tx.to), lc(TM), "no executor, no flash loan");
    assert.equal(tx.chainId, 999n);
    assert.equal(tx.nonce, 7);
    assert.ok(tx.gasLimit <= 2_500_000n);
    assert.deepEqual([...FELIX_IFACE.troveManager.decodeFunctionData("batchLiquidateTroves", tx.data)[0]], [11n, 13n]);
    assert.equal(a.k.state.breaker.dailyGasWei, 700_000n * gwei(0.2));
    assert.ok(!fs.existsSync(path.join(a.dir, "felix_pending_tx.json")));
    assert.ok(a.pstats.eth_usingBigBlocks >= 2, "big blocks asked at arming AND before the send");
  });

  test("armed: the rolling revert-gas budget trips the HALT; consecutive reverts pause; a pending nonce halts; a stale head is not sent", async () => {
    const reverted = (h) => ({ transactionHash: h, blockNumber: "0x65", status: "0x0", gasUsed: q(500_000), effectiveGasPrice: q(gwei(0.2)) });   // 0.0001 HYPE = $0.004
    const r = await armed({ env: { APEX_FELIX_MAX_ROLLING_REVERT_GAS_USD: "0.006" }, prov: { receipt: reverted } });
    assert.equal((await r.k.scanOnce()).executionResult.status, "TX_REVERTED_ONCHAIN");
    assert.equal(r.k.state.breaker.tripped, null, "$0.004 is inside the $0.006 budget");
    assert.equal((await r.k.scanOnce()).executionResult.status, "TX_REVERTED_ONCHAIN");
    assert.match(fs.readFileSync(path.join(r.dir, "felix_HALT"), "utf-8"), /revert gas/);
    assert.equal((await r.k.scanOnce()).executionResult.status, "BREAKER_BLOCKED");
    assert.equal(r.pstats.signs, 2);
    const c = await armed({ env: { APEX_FELIX_MAX_ROLLING_REVERT_GAS_USD: "100", APEX_FELIX_MAX_CONSECUTIVE_REVERTS: "2" }, prov: { receipt: reverted } });
    await c.k.scanOnce();
    await c.k.scanOnce();
    const cooled = await c.k.scanOnce();
    assert.match(cooled.executionResult.reason, /REVERT_COOLDOWN/);
    assert.ok(!fs.existsSync(path.join(c.dir, "felix_HALT")));
    const n = await armed({ prov: { pending: 8, latest: 7 } });
    assert.equal((await n.k.scanOnce()).executionResult.status, "SKIP_PENDING_NONCE");
    assert.match(n.k.state.breaker.tripped, /pending transaction/);
    const stale = await armed({ rpc: felixChain({ block: () => ({ number: "0x64", timestamp: q(Math.floor(Date.now() / 1000) - 60), baseFeePerGas: q(gwei(0.1)), gasLimit: q(3_000_000) }) }) });
    assert.equal((await stale.k.scanOnce()).executionResult.status, "SKIP_STALE_BLOCK");
    assert.equal(stale.pstats.signs, undefined);
  });
});

describe("review fix 5: fresh healthy price only, no phantom gas compensation, strict decimals, probed proceeds", () => {
  test("pickPrice uses fetchPrice() only: zero, an oracle-failure flag or no answer is PRICE_UNAVAILABLE (no lastGoodPrice fallback)", () => {
    const enc = (p, f) => ({ ok: true, result: FELIX_IFACE.priceFeed.encodeFunctionResult("fetchPrice", [p, f]) });
    assert.equal(pickPrice(enc(PRICE, false)).priceE18, PRICE);
    assert.equal(pickPrice(enc(PRICE, true)), null);
    assert.equal(pickPrice(enc(0n, false)), null);
    assert.equal(pickPrice({ ok: false }), null);
    assert.equal(pickPrice({ ok: true, result: "0x" }), null);
    assert.equal(FELIX_IFACE.priceFeed.getFunction("lastGoodPrice"), null, "lastGoodPrice is not even in the ABI");
  });

  test("an oracle failure skips the branch at scan time and refuses a send when only the broadcast endpoint sees it", async () => {
    const failing = mkFelix({ rpc: felixChain({ oracleFailure: true }) }).k;
    await failing.init();
    assert.equal(failing.state.branches[0].reason, "UNVERIFIED: PRICE_UNAVAILABLE");
    const a = await armed({ bcastRpc: felixChain({ oracleFailure: true }) });
    const ev = await a.k.scanOnce();
    assert.equal(ev.executionResult.status, "SKIP_PRICE_UNAVAILABLE");
    assert.equal(a.pstats.signs, undefined);
  });

  test("ETH_GAS_COMPENSATION defaults to 0; a configured one the chain does not pay is never counted (gross = min(planned, probed))", async () => {
    assert.equal(loadFelixConfig({}).gasCompWei, 0n);
    const { k } = mkFelix({ rpc: felixChain(), env: { APEX_FELIX_GAS_COMP_WEI: "37500000000000000" } });
    await k.init();
    const ev = await k.scanOnce();
    assert.equal(ev.opportunity.grossUsd, 29, "planned with the configured $1.50 per trove");
    assert.equal(ev.opportunity.probedUsd, 26, "the chain pays the collateral bonus only");
    assert.ok(ev.opportunity.netUsdAfterProbe < 26, "the phantom $3 is not in the net");
  });

  test("Felix skipping a trove inside the batch (or paying nothing) is caught by the probe, at scan time and on the broadcast endpoint", async () => {
    const skipped = mkFelix({ rpc: felixChain({ skip: new Set([13n]) }), env: { APEX_FELIX_MIN_PROFIT_USD: "25" } }).k;
    await skipped.init();
    const ev = await skipped.scanOnce();
    assert.equal(ev.opportunity, null);
    assert.equal(ev.tried[0].probedUsd, 20, "the zombie's $6 was not paid");
    assert.match(ev.tried[0].reason, /BELOW_MIN_PROFIT_AFTER_PROBE/);
    const none = mkFelix({ rpc: felixChain({ payoutBp: 0n }) }).k;
    await none.init();
    assert.equal((await none.scanOnce()).opportunity, null, "a liquidation that pays nothing is never sent");
    const a = await armed({ env: { APEX_FELIX_MIN_PROFIT_USD: "25" }, bcastRpc: felixChain({ skip: new Set([13n]) }) });
    const e2 = await a.k.scanOnce();
    assert.equal(e2.executionResult.status, "SKIP_BELOW_MIN_PROFIT", js(e2.executionResult));
    assert.equal(e2.executionResult.probedUsd, 20);
    assert.equal(a.pstats.signs, undefined);
  });

  test("a batch trove that is no longer liquidatable on the broadcast endpoint is not sent; no collateral token: never sent", async () => {
    const healed = TROVES();
    healed.set(13n, T(60, 1100, TROVE_STATUS.ZOMBIE));                  // topped up: ICR 2.18
    const a = await armed({ bcastRpc: felixChain({ troves: healed }) });
    const ev = await a.k.scanOnce();
    assert.equal(ev.executionResult.status, "SKIP_TROVE_STATE_CHANGED");
    assert.equal(ev.executionResult.troves[0].troveId, "13");
    assert.equal(a.pstats.signs, undefined);
    const x = mkFelix({ rpc: felixChain({ regFails: new Set(["collToken"]) }) }).k;
    await x.init();
    assert.equal(x.state.branches[0].reason, "UNVERIFIED: COLL_TOKEN_UNVERIFIED", "no payout token: never planned, never sent");
  });

  test("collateral decimals: blank, missing, null, 0, 19, fractional or non-numeric refuse to start; 1..18 load", () => {
    const a = rand();
    const b = rand();
    for (const d of ["", " ", "x", "8x", "1.5", "0", "19", "-1"]) assert.throws(() => parseFelixBranches(`HYPE:${a}:${d}:12000`), /decimals/, `"${d}"`);
    for (const d of [undefined, null, "", 0, 19, 1.5, "eighteen", true]) {
      assert.throws(() => parseFelixBranches(JSON.stringify([{ branch: "HYPE", addressesRegistry: a, collDecimals: d, mcrBp: 12000 }])), /decimals/, String(d));
    }
    assert.equal(parseFelixBranches(`UBTC:${a}:8:11000`)[0].collDecimals, 8);
    assert.equal(parseFelixBranches(`HYPE:${a}:1:12000`)[0].collDecimals, 1);
    assert.equal(parseFelixBranches(JSON.stringify([{ branch: "HYPE", addressesRegistry: b, decimals: "18", mcrBp: 12000 }]))[0].collDecimals, 18);
  });

  test("the proceeds probe: balances before, the liquidation, balances after, in ONE aggregate3; a falling balance or a failed read fails closed", () => {
    const probe = buildProceedsProbe({ troveManager: TM, troveIds: [11n], collToken: WHYPE });
    assert.deepEqual(probe.tokens, [WHYPE], "the collateral is the gas token: read once");
    assert.equal(probe.reads, 2, "WHYPE balanceOf + native getEthBalance");
    const [calls] = FELIX_IFACE.multicall3.decodeFunctionData("aggregate3", probe.data);
    assert.equal(calls.length, 5);
    assert.equal(lc(calls[2].target), lc(TM));
    assert.equal(FELIX_IFACE.troveManager.parseTransaction({ data: calls[2].callData }).name, "batchLiquidateTroves");
    const enc = (rows) => FELIX_IFACE.multicall3.encodeFunctionResult("aggregate3", [rows]);
    const ok = decodeProceedsProbe(probe, enc([[true, word(10n)], [true, word(5n)], [true, "0x"], [true, word(10n + E18 / 2n)], [true, word(5n)]]), { collToken: WHYPE, priceE18: PRICE, hypeUsdE18: usdToE18(40) });
    assert.equal(ok.ok, true);
    assert.equal(ok.proceedsUsdE18, 20n * E18);
    assert.equal(decodeProceedsProbe(probe, enc([[true, word(10n)], [true, word(5n)], [true, "0x"], [true, word(9n)], [true, word(5n)]]), { collToken: WHYPE, priceE18: PRICE }).reason, "PROCEEDS_PROBE_BALANCE_FELL");
    assert.equal(decodeProceedsProbe(probe, enc([[true, word(10n)], [true, word(5n)], [false, "0x"], [true, word(10n)], [true, word(5n)]]), { collToken: WHYPE, priceE18: PRICE }).reason, "PROCEEDS_PROBE_LIQUIDATION_REVERTED");
    assert.equal(decodeProceedsProbe(probe, enc([[false, "0x"], [true, word(5n)], [true, "0x"], [true, word(10n)], [true, word(5n)]]), { collToken: WHYPE, priceE18: PRICE }).reason, "PROCEEDS_PROBE_READ_FAILED");
    assert.equal(decodeProceedsProbe(probe, "0x1234", { collToken: WHYPE, priceE18: PRICE }).reason, "PROCEEDS_PROBE_UNDECODABLE");
  });
});

describe("review fix 6: tokens, keys and 64-hex never reach logs, events or status", () => {
  const bearer = `Bearer ${"tok".repeat(10)}`;
  const skKey = ["sk", "proj", "A1b2C3d4E5f6G7h8I9j0K1L2"].join("-");
  const ghTok = `gh${"p_"}${"Z9".repeat(12)}`;
  const aws = `AK${"IA"}ABCDEFGHIJKLMNOP`;
  const hex = `0x${"ab".repeat(32)}`;
  const slack = `xo${"xb"}-1234567890-abcdef`;

  test("sanitizeLogText scrubs bearer / sk- / gh*_ / AKIA / xox / key=value / 64-hex; hex64:false keeps public tx hashes", () => {
    const s = sanitizeLogText(`upstream 401 ${bearer} key ${skKey} ${ghTok} ${aws} ${slack} apikey=${"q".repeat(30)} priv ${hex} bare ${"cd".repeat(32)} at https://n.example.net/v1/SECRET`);
    for (const secret of [bearer.split(" ")[1], skKey, ghTok, aws, slack, "q".repeat(30), hex, "cd".repeat(32), "SECRET"]) assert.ok(!s.includes(secret), `${secret} leaked: ${s}`);
    assert.match(s, /Bearer \*\*\*/);
    assert.match(s, /0x<64hex>/);
    assert.match(s, /upstream 401/, "ordinary text stays");
    assert.equal(sanitizeLogText(`tx ${hex}`, { hex64: false }), `tx ${hex}`);
    assert.equal(safeDetail(`odd key ${"Zx9".repeat(9)} here`), "odd key *** here", "an unknown-format 20+ char token is masked");
  });

  test("revert strings and RPC errors become codes + sanitized detail; no secret reaches the branch reason, events, status or logs", async () => {
    const r = felixRevertReason(Object.assign(new Error("execution reverted"), { data: STR.encodeErrorResult("Error", [`auth failed ${bearer} ${hex}`]) }));
    assert.equal(r, "REVERT_ERROR_STRING", "the string itself is never kept");
    assert.equal(felixRevertReason(Object.assign(new Error("execution reverted"), { data: FELIX_IFACE.troveManager.encodeErrorResult("NothingToLiquidate", []) })), "REVERT_NothingToLiquidate");
    const logs = [];
    const msg = `connect ECONNREFUSED https://private.example.net/v1/SUPERSECRETKEY42 ${bearer} ${skKey} ${hex}`;
    const { k, dir } = mkFelix({ rpc: felixChain({ extra: { eth_getCode: () => { throw new Error(msg); } } }), logs });
    await k.init();
    assert.equal(k.state.branches[0].reason, "UNVERIFIED: RPC_TRANSPORT_ERROR", "a code, no message text");
    k.say(`probe ${msg}`);
    await k.scanOnce();
    const files = ["felix_keeper_status.json", "felix_events.jsonl"].map((f) => fs.readFileSync(path.join(dir, f), "utf-8"));
    for (const text of [...files, ...logs, k.state.branches[0].reason]) {
      for (const secret of ["SUPERSECRETKEY42", "toktok", skKey, "abababab"]) assert.ok(!text.includes(secret), `${secret} leaked`);
    }
  });

  test("a config error never echoes the value", () => {
    assert.throws(() => loadFelixConfig({ APEX_FELIX_MIN_PROFIT_USD: skKey }), (err) => /APEX_FELIX_MIN_PROFIT_USD/.test(err.message) && !err.message.includes(skKey));
    assert.throws(() => loadFelixConfig({ APEX_FELIX_GAS_COMP_WEI: skKey }), (err) => !err.message.includes(skKey));
  });

  test("env.example ships the Felix keeper disarmed, with ETH_GAS_COMPENSATION 0 and placeholders only, and loads", () => {
    const env = fs.readFileSync(path.join(KIT, "env.example"), "utf-8");
    assert.match(env, /^APEX_FELIX_LIVE_ARMED=0$/m);
    assert.match(env, /^APEX_MEV_LIVE_ARMED=0$/m);
    assert.match(env, /^APEX_DEPLOY_ARMED=0$/m);
    assert.match(env, /^APEX_FELIX_KEEPER_KEY=$/m, "no key value ships");
    assert.match(env, /^APEX_FELIX_TROVE_MANAGERS=$/m, "no unverified address ships");
    assert.match(env, /^APEX_FELIX_GAS_COMP_WEI=0$/m);
    assert.match(env, /^APEX_FELIX_MIN_OPERATOR_HYPE=0\.15$/m);
    assert.ok(!/0x[0-9a-fA-F]{64}/.test(env));
    const parsed = Object.fromEntries(env.split(/\r?\n/).filter((l) => /^[A-Z0-9_]+=/.test(l)).map((l) => [l.slice(0, l.indexOf("=")), l.slice(l.indexOf("=") + 1)]));
    const c = loadFelixConfig(parsed);
    assert.equal(c.liveArmed, false);
    assert.equal(c.gasCompWei, 0n);
    assert.equal(loadConfig(parsed).liveArmed, false, "the arbitrage keeper still loads the template, disarmed");
    const pkg = JSON.parse(fs.readFileSync(path.join(KIT, "package.json"), "utf-8"));
    assert.equal(pkg.scripts["watch:felix"], "node felix_cdp_keeper.mjs --poll-ms 1000");
    assert.equal(pkg.scripts["watch:felix:once"], "node felix_cdp_keeper.mjs --once");
    for (const section of ["dependencies", "devDependencies"]) {
      for (const [name, v] of Object.entries(pkg[section])) assert.match(v, /^\d+\.\d+\.\d+$/, `${name} stays pinned`);
    }
  });

  test("the keeper and the shared helpers carry no raw 0x + 64-hex literal", () => {
    for (const f of ["felix_cdp_keeper.mjs", "hyperevm_common.mjs"]) {
      const src = fs.readFileSync(path.join(KIT, f), "utf-8");
      assert.ok(!/\b0x[0-9a-fA-F]{64}\b/.test(src), `${f} has a raw 64-hex literal`);
    }
  });
});

// -----------------------------------------------------------------------------------------------------------------
// Verification-pass findings (bed2c80c): 5 more fail-closed edges
// -----------------------------------------------------------------------------------------------------------------
describe("verify fix 1: POSITIVE proofs that the branch and its oracle are live (lst / legacy_checked / legacy_unverified_enabled)", () => {
  const tm = FELIX_IFACE.troveManager;
  const pf = FELIX_IFACE.priceFeed;
  const bo = FELIX_IFACE.borrowerOperations;
  const ok = (iface, fn, v) => ({ ok: true, result: iface.encodeFunctionResult(fn, v) });
  const lastGood = ok(pf, "fetchPrice", [PRICE, false]);             // what a disabled Felix feed answers
  const live = (kind, { sd = 0n, temp = false, flag } = {}) => {
    const rows = [lastGood, ok(tm, "shutdownTime", [sd]), ok(bo, "isTemporaryShutdown", [temp])];
    if (kind === FEED_KIND.LST) rows.push(ok(pf, "priceSource", [flag ?? 0]));
    if (kind === FEED_KIND.LEGACY_CHECKED) rows.push(ok(pf, "priceFeedDisabled", [flag ?? false]));
    return rows;
  };

  test("pickBranchHead: shutdownTime 0 AND isTemporaryShutdown false AND the feed proof the kind has, or rejected", () => {
    assert.deepEqual([branchHeadReads(FEED_KIND.LST), branchHeadReads(FEED_KIND.LEGACY_CHECKED), branchHeadReads(FEED_KIND.LEGACY_UNVERIFIED_ENABLED)], [4, 4, 3]);
    assert.deepEqual(pickBranchHead(FEED_KIND.LEGACY_CHECKED, live(FEED_KIND.LEGACY_CHECKED)), { ok: true, priceE18: PRICE, source: "fetchPrice", sendEligible: true });
    assert.equal(pickBranchHead(FEED_KIND.LST, live(FEED_KIND.LST)).sendEligible, true);
    const unverified = pickBranchHead(FEED_KIND.LEGACY_UNVERIFIED_ENABLED, live(FEED_KIND.LEGACY_UNVERIFIED_ENABLED));
    assert.equal(unverified.ok, true, "scanned in dry run");
    assert.equal(unverified.sendEligible, false, "but never sent");
    assert.deepEqual(SEND_ELIGIBLE_FEED_KINDS, [FEED_KIND.LST, FEED_KIND.LEGACY_CHECKED]);
    for (const kind of Object.values(FEED_KIND)) {
      assert.equal(pickBranchHead(kind, live(kind, { temp: true })).reason, "BRANCH_TEMPORARY_SHUTDOWN", `${kind}: isTemporaryShutdown`);
      assert.equal(pickBranchHead(kind, live(kind, { sd: 1_795_000_000n })).reason, "BRANCH_SHUTDOWN", `${kind}: shutdownTime`);
      assert.equal(pickBranchHead(kind, [ok(pf, "fetchPrice", [PRICE, true]), ...live(kind).slice(1)]).reason, "PRICE_UNAVAILABLE");
    }
    assert.equal(pickBranchHead(FEED_KIND.LEGACY_CHECKED, live(FEED_KIND.LEGACY_CHECKED, { flag: true })).reason, "PRICE_FEED_DISABLED");
    for (const src of [1, 2, 255]) assert.equal(pickBranchHead(FEED_KIND.LST, live(FEED_KIND.LST, { flag: src })).reason, "PRICE_FEED_DISABLED", `priceSource ${src}`);
    const rows = live(FEED_KIND.LEGACY_CHECKED);
    for (const [i, why] of [[1, "BRANCH_SHUTDOWN"], [2, "BRANCH_TEMPORARY_SHUTDOWN"], [3, "PRICE_FEED_DISABLED"]]) {
      const broken = [...rows];
      broken[i] = { ok: false };
      assert.equal(pickBranchHead(FEED_KIND.LEGACY_CHECKED, broken).reason, why, `unreadable read ${i} fails closed`);
    }
    assert.equal(pickBranchHead(null, rows).reason, "PRICE_FEED_UNVERIFIED");
    assert.equal(pickBranchHead("legacy", rows).reason, "PRICE_FEED_UNVERIFIED", "only the three known kinds");
    assert.throws(() => branchHeadCalls({ priceFeed: PF, troveManager: TM, borrowerOperations: BO, feedKind: null }), /PRICE_FEED_UNVERIFIED/);
    assert.equal(branchHeadCalls({ priceFeed: PF, troveManager: TM, borrowerOperations: BO, feedKind: FEED_KIND.LEGACY_UNVERIFIED_ENABLED }).length, 3);
  });

  test("verification detects the feed kind from the registry's priceFeed; the live-state proofs are required for every kind", async () => {
    const kindOf = async (feedKind) => {
      const { k } = mkFelix({ rpc: felixChain({ feedKind }) });
      await k.init();
      const b = k.state.branches[0];
      return [b.ok, b.feedKind, b.sendEligible];
    };
    assert.deepEqual(await kindOf("lst"), [true, FEED_KIND.LST, true]);
    assert.deepEqual(await kindOf("legacy_checked"), [true, FEED_KIND.LEGACY_CHECKED, true]);
    assert.deepEqual(await kindOf("legacy_unverified"), [true, FEED_KIND.LEGACY_UNVERIFIED_ENABLED, true], "HYPE can use the independent anchor");
    const reason = async (opts) => {
      const { k } = mkFelix({ rpc: felixChain(opts) });
      await k.init();
      return k.state.branches[0].reason;
    };
    for (const feedKind of ["lst", "legacy_checked", "legacy_unverified"]) {
      assert.equal(await reason({ feedKind, ctl: { tempShutdown: true } }), "UNVERIFIED: BRANCH_TEMPORARY_SHUTDOWN", `${feedKind}: (i)`);
      assert.equal(await reason({ feedKind, ctl: { tempShutdown: null } }), "UNVERIFIED: BRANCH_TEMPORARY_SHUTDOWN", `${feedKind}: unreadable`);
      assert.equal(await reason({ feedKind, ctl: { shutdownTime: 1_795_000_000n } }), "UNVERIFIED: BRANCH_SHUTDOWN", feedKind);
    }
    assert.equal(await reason({ feedKind: "legacy_checked", ctl: { feedDisabled: true } }), "UNVERIFIED: PRICE_FEED_DISABLED", "(ii)");
    assert.equal(await reason({ feedKind: "lst", ctl: { priceSource: 1 } }), "UNVERIFIED: PRICE_FEED_DISABLED", "(iii)");
    assert.equal(await reason({ ctl: { disabled: true } }), "UNVERIFIED: BRANCH_SHUTDOWN");
  });

  test("a branch that goes temporarily shut down / disabled mid-run is skipped at scan time, and refused on the broadcast endpoint", async () => {
    for (const [kind, flip, why] of [
      ["legacy_checked", { tempShutdown: true }, "BRANCH_TEMPORARY_SHUTDOWN"],
      ["legacy_checked", { feedDisabled: true }, "PRICE_FEED_DISABLED"],
      ["lst", { priceSource: 1 }, "PRICE_FEED_DISABLED"],
      ["legacy_checked", { shutdownTime: 1_795_000_000n }, "BRANCH_SHUTDOWN"],
      ["legacy_unverified", { tempShutdown: true }, "BRANCH_TEMPORARY_SHUTDOWN"],
    ]) {
      const ctl = {};
      const stats = {};
      const { k } = mkFelix({ rpc: felixChain({ feedKind: kind, ctl, stats }) });
      await k.init();
      assert.equal(k.state.branches[0].ok, true);
      Object.assign(ctl, flip);
      const ev = await k.scanOnce();
      assert.equal(ev.opportunity, null, `${kind} ${js(flip)}`);
      assert.deepEqual(ev.skippedBranches, [{ branch: "HYPE", reason: why }]);
      assert.equal(stats.liquidationSims, undefined);
      if (kind === "legacy_unverified") continue;                        // never sent at all (verify fix 6)
      const bctl = {};
      const a = await armed({ rpc: felixChain({ feedKind: kind }), bcastRpc: felixChain({ feedKind: kind, ctl: bctl }) });
      Object.assign(bctl, flip);
      const e2 = await a.k.scanOnce();
      assert.equal(e2.executionResult.status, `SKIP_${why}`, `${kind} ${js(flip)} on the broadcast endpoint`);
      assert.equal(a.pstats.signs, undefined);
    }
  });
});

describe("verify fix 2: only a valid mined receipt for the exact hash resolves a send", () => {
  const H = `0x${"12".repeat(32)}`;
  const good = { transactionHash: H, blockNumber: "0x10", gasUsed: "0x5208", status: "0x1" };

  test("isValidMinedReceipt rejects {}, null, another hash, a missing / zero block or gas, and any status but 0x1 / 0x0", () => {
    assert.equal(isValidMinedReceipt(good, H), true);
    assert.equal(isValidMinedReceipt({ ...good, status: "0x0" }, H.toUpperCase().replace("0X", "0x")), true, "hash compared case-insensitively");
    for (const bad of [
      null, undefined, {}, [], "0x1", { ...good, transactionHash: `0x${"34".repeat(32)}` }, { ...good, transactionHash: undefined },
      { ...good, blockNumber: undefined }, { ...good, blockNumber: "0x0" }, { ...good, blockNumber: 16 }, { ...good, blockNumber: "pending" },
      { ...good, gasUsed: "0x0" }, { ...good, gasUsed: undefined }, { ...good, gasUsed: "21000" }, { ...good, status: "0x2" }, { ...good, status: 1 },
      { ...good, status: undefined },
    ]) assert.equal(isValidMinedReceipt(bad, H), false, js(bad));
  });

  test("while waiting: {} or another hash's receipt is no receipt -> TX_TIMEOUT, HALT, record kept, no gas charged", async () => {
    for (const receipt of [() => ({}), () => ({ ...good }), (h) => ({ ...okReceipt(h), blockNumber: "0x0" })]) {
      let t = Date.now();
      const a = await armed({ env: { APEX_FELIX_TX_TIMEOUT_MS: "2000" }, prov: { receipt }, now: () => t, sleepFn: async (ms) => { t += ms; } });
      const ev = await a.k.scanOnce();
      assert.equal(ev.executionResult.status, "TX_TIMEOUT", js(ev.executionResult));
      assert.ok(fs.existsSync(path.join(a.dir, "felix_pending_tx.json")), "the record is kept");
      assert.ok(fs.existsSync(path.join(a.dir, "felix_HALT")));
      assert.equal(a.k.state.breaker.dailyGasWei, 0n, "no gas recorded from a non-receipt");
    }
  });

  test("reconciliation: a malformed receipt keeps the record (even with the nonce advanced); a valid one clears it and charges its gas", async () => {
    let t = Date.now();
    const a = await armed({ env: { APEX_FELIX_TX_TIMEOUT_MS: "2000" }, prov: { receipt: () => null }, now: () => t, sleepFn: async (ms) => { t += ms; } });
    assert.equal((await a.k.scanOnce()).executionResult.status, "TX_TIMEOUT");
    const rec = JSON.parse(fs.readFileSync(path.join(a.dir, "felix_pending_tx.json"), "utf-8"));
    assert.ok(BigInt(rec.maxFeePerGas) > 0n, "the worst-case fee is recorded for a later charge");
    a.provider.st.receipt = () => ({});
    a.provider.st.latest = 8;                                            // even with the nonce consumed
    a.provider.st.pending = 8;
    const e2 = await a.k.scanOnce();
    assert.match(e2.pendingTx.reason, /RECEIPT_MALFORMED/);
    assert.ok(fs.existsSync(path.join(a.dir, "felix_pending_tx.json")));
    assert.equal(a.k.state.breaker.dailyGasWei, 0n);
    a.provider.st.receipt = (h) => ({ ...okReceipt(h), effectiveGasPrice: undefined });   // valid, no gas price
    const e3 = await a.k.scanOnce();
    assert.equal(e3.pendingTx, null);
    assert.ok(!fs.existsSync(path.join(a.dir, "felix_pending_tx.json")));
    assert.equal(a.k.state.breaker.dailyGasWei, 700_000n * BigInt(rec.maxFeePerGas), "charged at the worst case without a clean gas price");
  });
});

describe("verify fix 3: a corrupt breaker state is caught before the UTC-midnight rollover can save over it", () => {
  test("canBroadcast across midnight: BREAKER_STATE_CORRUPT, HALT written, the corrupt file untouched; a record() after midnight never overwrites it", () => {
    const dir = tmp("midnight");
    const state = path.join(dir, "breaker_state.json");
    const halt = path.join(dir, "HALT");
    let t = Date.parse("2026-11-27T23:59:30Z");
    const b = new Breaker({ maxConsecutiveReverts: 3, maxDailyGasWei: E18, haltFile: halt, stateFile: state, now: () => t });
    b.record({ status: "EXECUTED_PROFIT_CAPTURED", gasWei: 99n });
    assert.equal(b.canBroadcast().ok, true);
    const bad = "{\"day\":\"2026-11-2";
    fs.writeFileSync(state, bad);
    t = Date.parse("2026-11-28T00:00:05Z");                              // the rollover would save a fresh day
    const g = b.canBroadcast();
    assert.equal(g.ok, false);
    assert.match(g.reason, /BREAKER_STATE_CORRUPT/);
    assert.equal(fs.readFileSync(state, "utf-8"), bad, "the evidence survived the rollover");
    assert.ok(fs.existsSync(halt));

    const dir2 = tmp("midnight2");
    const state2 = path.join(dir2, "breaker_state.json");
    let t2 = Date.parse("2026-11-27T23:59:30Z");
    const b2 = new Breaker({ maxConsecutiveReverts: 3, maxDailyGasWei: E18, haltFile: path.join(dir2, "HALT"), stateFile: state2, now: () => t2 });
    b2.record({ status: "EXECUTED_PROFIT_CAPTURED", gasWei: 1n });
    fs.writeFileSync(state2, "[]");
    t2 = Date.parse("2026-11-28T00:00:05Z");
    b2.record({ status: "EXECUTED_PROFIT_CAPTURED", gasWei: 2n });      // _rollDay + save: both refuse
    assert.equal(fs.readFileSync(state2, "utf-8"), "[]", "no save overwrote the corrupt file");
    assert.match(b2.canBroadcast().reason, /BREAKER_STATE_CORRUPT/);
    assert.ok(fs.existsSync(path.join(dir2, "HALT")));
    fs.rmSync(state2);                                                   // the owner removes the bad file...
    assert.equal(b2.canBroadcast().ok, false, "...and must still delete HALT");
    fs.rmSync(path.join(dir2, "HALT"));
    assert.equal(b2.canBroadcast().ok, true);
  });
});

describe("verify fix 4: the payout token and its decimals are resolved and verified on chain (feUBTC, 18 decimals)", () => {
  const FEUBTC = rand();
  const ubtcEnv = (dec = 18, { tm = "", pf = "", coll = "" } = {}) => ({
    APEX_FELIX_TROVE_MANAGERS: tm || pf || coll ? `UBTC:${REG}:${dec}:${MCR_BP}:${tm}:${pf}:${coll}` : `UBTC:${REG}:${dec}:${MCR_BP}`,
  });

  test("the UBTC branch pays feUBTC (18 dec): registry collToken() == ActivePool.collToken(); the probe measures feUBTC", async () => {
    const { k } = mkFelix({ rpc: felixChain({ payoutToken: FEUBTC, payoutDecimals: 18 }), env: ubtcEnv(18) });
    await k.init();
    const b = k.state.branches[0];
    assert.equal(b.ok, true, b.reason);
    assert.equal(b.payoutToken, ethers.getAddress(FEUBTC));
    assert.equal(b.payoutDecimals, 18);
    assert.notEqual(lc(b.payoutToken), lc(TOKENS.UBTC.address), "not the 8-decimal underlying");
    const ev = await k.scanOnce();
    assert.equal(ev.opportunity.probedUsd, 26, "the bonus is paid (and measured) in feUBTC");
    const status = JSON.parse(fs.readFileSync(path.join(k.state.breaker.stateFile, "..", "felix_keeper_status.json"), "utf-8"));
    assert.equal(lc(status.branches[0].payoutToken), lc(FEUBTC));
    assert.equal(status.branches[0].payoutDecimals, 18);
    const probe = buildProceedsProbe({ troveManager: TM, troveIds: [11n], collToken: FEUBTC });
    assert.deepEqual(probe.tokens.map(lc), [lc(FEUBTC), lc(WHYPE)], "feUBTC and the gas token, each read before and after");
  });

  test("fail closed: decimals 8 vs 18, a configured collToken that is not the payout token, ActivePool disagreeing or silent, bad decimals", async () => {
    const reason = async (chainOpts, env) => {
      const { k } = mkFelix({ rpc: felixChain({ payoutToken: FEUBTC, ...chainOpts }), env });
      await k.init();
      return k.state.branches[0].ok ? "VERIFIED" : k.state.branches[0].reason;
    };
    assert.equal(await reason({}, ubtcEnv(8)), "UNVERIFIED: COLL_DECIMALS_MISMATCH", "the old 8-decimal UBTC descriptor");
    assert.equal(await reason({}, ubtcEnv(18, { coll: TOKENS.UBTC.address })), "UNVERIFIED: COLL_TOKEN_MISMATCH");
    assert.equal(await reason({}, ubtcEnv(18, { coll: FEUBTC })), "VERIFIED", "a configured collToken equal to the registry's");
    assert.equal(await reason({ apToken: rand() }, ubtcEnv(18)), "UNVERIFIED: COLL_TOKEN_MISMATCH", "ActivePool.collToken() disagrees");
    assert.equal(await reason({ activePoolAnswers: false }, ubtcEnv(18)), "UNVERIFIED: COLL_TOKEN_UNVERIFIED", "ActivePool.collToken() unreadable");
    assert.equal(await reason({ regFails: new Set(["collToken"]) }, ubtcEnv(18)), "UNVERIFIED: COLL_TOKEN_UNVERIFIED");
    assert.equal(await reason({ regValues: { collToken: ethers.ZeroAddress } }, ubtcEnv(18)), "UNVERIFIED: COLL_TOKEN_UNVERIFIED");
    for (const d of [0, 19, 255, null]) assert.equal(await reason({ payoutDecimals: d }, ubtcEnv(18)), "UNVERIFIED: COLL_TOKEN_UNVERIFIED", `decimals ${d}`);
  });

  test("the cap is scaled by the VERIFIED payout decimals", () => {
    assert.equal(collCompCapRaw(2, 18), 2n * E18);
    assert.equal(collCompCapRaw(2, 8), 2n * 10n ** 8n);
  });
});

describe("verify fix 5: no untrusted RPC / revert text is ever persisted", () => {
  const leak = "sampleKey9";
  const juicy = `upstream said {"apiKey":"${leak}","note":"plain words survive regexes"}`;

  test("revert reasons and RPC errors are allowlisted codes only", () => {
    const rev = (data, extra = {}) => Object.assign(new Error("execution reverted"), { data, ...extra });
    assert.equal(felixRevertReason(rev(STR.encodeErrorResult("Error", [juicy]))), "REVERT_ERROR_STRING");
    const PANIC = new ethers.Interface(["error Panic(uint256)"]);
    assert.equal(felixRevertReason(rev(PANIC.encodeErrorResult("Panic", [0x11]))), "REVERT_PANIC_0x11");
    assert.equal(felixRevertReason(rev("0x12345678deadbeef")), "REVERT_SELECTOR_0x12345678");
    assert.equal(felixRevertReason(rev(FELIX_IFACE.troveManager.encodeErrorResult("NothingToLiquidate", []))), "REVERT_NothingToLiquidate");
    assert.equal(felixRevertReason(Object.assign(new Error(juicy), { code: 3, data: "0x" })), "RPC_CALL_REVERTED");
    assert.equal(felixRevertReason(Object.assign(new Error(juicy), { transport: true, network: true })), "RPC_TRANSPORT_ERROR");
    assert.equal(felixRevertReason(new Error(`boom 0xabcdef0123456789 ${juicy}`)), "RPC_ERROR", "hex in a message is never scraped as revert data");
    for (const e of [new Error(juicy), new Error("socket hang up"), Object.assign(new Error("x"), { code: -32005 })]) {
      assert.ok(RPC_ERROR_CODES.includes(felixErr(e)), felixErr(e));
    }
  });

  test("an RPC failure or a reverting simulation carrying a JSON secret leaves no trace of it in reasons, events, status or logs", async () => {
    const logs = [];
    const { k, dir } = mkFelix({ rpc: felixChain({ extra: { eth_getCode: () => { throw new Error(juicy); } } }), logs });
    await k.init();
    assert.equal(k.state.branches[0].reason, "UNVERIFIED: RPC_ERROR");
    await k.scanOnce();
    const sim = mkFelix({ rpc: felixChain({ batchRevert: Object.assign(new Error(juicy), { data: STR.encodeErrorResult("Error", [juicy]) }) }), logs });
    await sim.k.init();
    const ev = await sim.k.scanOnce();
    assert.equal(ev.tried[0].reason, "SIM_REVERT: REVERT_ERROR_STRING");
    for (const d of [dir, sim.dir]) {
      for (const f of ["felix_keeper_status.json", "felix_events.jsonl"]) {
        const text = fs.readFileSync(path.join(d, f), "utf-8");
        assert.ok(!text.includes(leak) && !text.includes("plain words survive"), `${f}: untrusted text persisted`);
      }
    }
    assert.ok(logs.every((l) => !l.includes(leak)));
  });

  test("a HALT file's own text is reported as HALT_FILE_PRESENT, never copied into events or status", async () => {
    const dir = tmp("halttext");
    const a = await armed({ dir });
    fs.writeFileSync(path.join(dir, "HALT"), juicy);
    const ev = await a.k.scanOnce();
    assert.equal(ev.executionResult.status, "BREAKER_BLOCKED");
    assert.equal(ev.executionResult.reason, "HALT_FILE_PRESENT");
    assert.equal(ev.breaker, "HALT_FILE_PRESENT");
    for (const f of ["felix_keeper_status.json", "felix_events.jsonl"]) assert.ok(!fs.readFileSync(path.join(dir, f), "utf-8").includes(leak), f);
  });

  test("sanitizeLogText also scrubs quoted JSON credential pairs, and leaves fields such as collToken / payoutToken alone", () => {
    const s = sanitizeLogText(`{"apiKey":"${leak}","token": "abc123","password":"pw","authorization":"Basic x","collToken":"${WHYPE}","payoutToken":"${WHYPE}"}`);
    assert.ok(!s.includes(leak) && !s.includes("abc123") && !s.includes("\"pw\""), s);
    assert.match(s, /"apiKey":"\*\*\*"/);
    assert.ok(s.includes(`"collToken":"${WHYPE}"`) && s.includes(`"payoutToken":"${WHYPE}"`), s);
  });
});

describe("verify fix 2b: a mined transaction is charged exactly once, durably, before its pending record is removed", () => {
  test("Breaker.record({ txHash }) is idempotent and reports whether the charge reached the disk; the hash list persists and is validated", () => {
    const dir = tmp("idem");
    const state = path.join(dir, "breaker_state.json");
    const H = `0x${"ab".repeat(32)}`;
    const mk = () => new Breaker({ maxConsecutiveReverts: 3, maxDailyGasWei: E18, haltFile: path.join(dir, "HALT"), stateFile: state });
    const b = mk();
    assert.deepEqual(b.record({ status: "EXECUTED_PROFIT_CAPTURED", gasWei: 10n, txHash: H }), { ok: true, duplicate: false });
    assert.deepEqual(b.record({ status: "EXECUTED_PROFIT_CAPTURED", gasWei: 10n, txHash: H.toUpperCase().replace("0X", "0x") }), { ok: true, duplicate: true });
    assert.equal(b.dailyGasWei, 10n, "charged once");
    const again = mk();
    assert.deepEqual(again.chargedTx, [H], "the charged hashes survive a restart");
    assert.equal(again.record({ status: "EXECUTED_PROFIT_CAPTURED", gasWei: 10n, txHash: H }).duplicate, true);
    assert.equal(again.dailyGasWei, 10n);
    assert.equal(b.record({ status: "EXECUTED_PROFIT_CAPTURED", gasWei: 1n, txHash: "0x1234" }).ok, false, "a malformed hash is refused");
    for (let i = 0; i < MAX_CHARGED_TX + 5; i++) b.record({ status: "EXECUTED_PROFIT_CAPTURED", txHash: `0x${i.toString(16).padStart(64, "0")}` });
    assert.equal(b.chargedTx.length, MAX_CHARGED_TX, "bounded");
    assert.match(parseBreakerState({ day: "2026-11-27", dailyGasWei: "0", chargedTx: ["nope"] }).error, /chargedTx/);
    assert.deepEqual(parseBreakerState({ day: "2026-11-27", dailyGasWei: "0" }).chargedTx, [], "an older file loads");
    fs.mkdirSync(`${state}.tmp`);                                       // every save fails now
    assert.equal(mk().record({ status: "EXECUTED_PROFIT_CAPTURED", gasWei: 1n, txHash: `0x${"cd".repeat(32)}` }).ok, false);
  });

  test("a breaker save failing on a valid receipt: CHARGE_NOT_PERSISTED, HALT, record kept; recovery charges once and clears it", async () => {
    const dir = tmp("charge");
    const blocker = path.join(dir, "felix_breaker_state.json.tmp");
    const a = await armed({ dir, signHook: () => fs.mkdirSync(blocker) });   // after the pre-sign gates: the post-receipt save fails
    const ev = await a.k.scanOnce();
    assert.equal(ev.executionResult.status, "CHARGE_NOT_PERSISTED", js(ev.executionResult));
    assert.ok(fs.existsSync(path.join(dir, "felix_pending_tx.json")), "the pending record is kept");
    assert.ok(fs.existsSync(path.join(dir, "felix_HALT")), "felix_HALT written");
    const G = 700_000n * gwei(0.2);
    const rec = JSON.parse(fs.readFileSync(path.join(dir, "felix_pending_tx.json"), "utf-8"));
    const onDisk = () => JSON.parse(fs.readFileSync(path.join(dir, "felix_breaker_state.json"), "utf-8"));
    assert.equal(onDisk().dailyGasWei, "0", "nothing reached the disk");
    // a RESTART after the failure: a fresh keeper on the same state directory, the disk recovered
    fs.rmdirSync(blocker);
    const signer2 = stubSigner({});
    const b = mkFelix({ rpc: felixChain(), env: { APEX_FELIX_LIVE_ARMED: "1" }, signer: signer2, provider: a.provider, dir }).k;
    const info = await b.init();
    assert.equal(info.pending.pending, false, js(info.pending));
    assert.equal(info.pending.resolved, "RECEIPT");
    assert.ok(!fs.existsSync(path.join(dir, "felix_pending_tx.json")), "cleared once the charge is on disk");
    assert.equal(onDisk().dailyGasWei, G.toString(), "charged exactly once");
    assert.ok(onDisk().chargedTx.includes(rec.hash));
    // the same record replayed (e.g. restored from a backup): never charged twice
    fs.writeFileSync(path.join(dir, "felix_pending_tx.json"), JSON.stringify(rec));
    const again = await b.reconcilePending(a.provider.send ? { call: (m, p) => a.provider.send(m, p) } : null);
    assert.equal(again.ok, true);
    assert.equal(again.duplicate, true);
    assert.equal(onDisk().dailyGasWei, G.toString(), "no double charge");
  });

  test("in-process recovery: the charge kept in memory is persisted on the next reconciliation, never applied twice", async () => {
    const dir = tmp("charge2");
    const blocker = path.join(dir, "felix_breaker_state.json.tmp");
    const a = await armed({ dir, signHook: () => fs.mkdirSync(blocker) });
    assert.equal((await a.k.scanOnce()).executionResult.status, "CHARGE_NOT_PERSISTED");
    const G = 700_000n * gwei(0.2);
    assert.equal(a.k.state.breaker.dailyGasWei, G);
    const e2 = await a.k.scanOnce();                                     // the disk still fails: still kept
    assert.match(e2.pendingTx.reason, /CHARGE_NOT_PERSISTED/);
    assert.ok(fs.existsSync(path.join(dir, "felix_pending_tx.json")));
    fs.rmdirSync(blocker);
    const e3 = await a.k.scanOnce();
    assert.equal(e3.pendingTx, null, js(e3.pendingTx));
    assert.ok(!fs.existsSync(path.join(dir, "felix_pending_tx.json")));
    assert.equal(a.k.state.breaker.dailyGasWei, G, "charged once in all");
    assert.equal(JSON.parse(fs.readFileSync(path.join(dir, "felix_breaker_state.json"), "utf-8")).dailyGasWei, G.toString());
  });

  test("a nonce-advanced reconciliation (no receipt) is charged at the recorded worst case, once", async () => {
    let t = Date.now();
    const a = await armed({ env: { APEX_FELIX_TX_TIMEOUT_MS: "2000" }, prov: { receipt: () => null }, now: () => t, sleepFn: async (ms) => { t += ms; } });
    assert.equal((await a.k.scanOnce()).executionResult.status, "TX_TIMEOUT");
    const rec = JSON.parse(fs.readFileSync(path.join(a.dir, "felix_pending_tx.json"), "utf-8"));
    a.provider.st.latest = 8;
    a.provider.st.pending = 8;
    const e2 = await a.k.scanOnce();
    assert.equal(e2.pendingTx, null);
    assert.equal(a.k.state.breaker.dailyGasWei, BigInt(rec.gasLimit) * BigInt(rec.maxFeePerGas));
  });
});

describe("verify fix 3: only the 10 standard Solidity Panic codes are named", () => {
  test("REVERT_PANIC_0x00 .. 0x51 for the standard codes; REVERT_PANIC_UNKNOWN for any other uint256 (never echoed)", () => {
    const PANIC = new ethers.Interface(["error Panic(uint256)"]);
    const rev = (code) => felixRevertReason(Object.assign(new Error("execution reverted"), { data: PANIC.encodeErrorResult("Panic", [code]) }));
    assert.deepEqual(STANDARD_PANIC_CODES, [0x00, 0x01, 0x11, 0x12, 0x21, 0x22, 0x31, 0x32, 0x41, 0x51]);
    assert.deepEqual(STANDARD_PANIC_CODES.map((c) => rev(c)), ["00", "01", "11", "12", "21", "22", "31", "32", "41", "51"].map((h) => `REVERT_PANIC_0x${h}`));
    const secret = BigInt(`0x${"ab".repeat(32)}`);
    for (const c of [0x02, 0x10, 0x99, 0x100, secret, ethers.MaxUint256]) {
      const r = rev(c);
      assert.equal(r, "REVERT_PANIC_UNKNOWN", String(c));
      assert.ok(!r.includes("abab"));
    }
  });
});

describe("verify fix 6: every branch is verified from its AddressesRegistry; an unverifiable legacy feed is dry run only", () => {
  test("troveManager / borrowerOperations / activePool / priceFeed / collToken come from the registry; TroveManager.addressesRegistry() is never asked", async () => {
    const stats = {};
    const { k } = mkFelix({ rpc: felixChain({ stats }) });
    await k.init();
    const b = k.state.branches[0];
    assert.equal(b.ok, true, b.reason);
    assert.deepEqual([b.troveManager, b.priceFeed, b.borrowerOperations, b.activePool].map(lc), [TM, PF, BO, AP].map(lc));
    assert.equal(stats.tmRegistryCalls, undefined, "the broken TroveManager.addressesRegistry() / activePool() are never called");
    await k.scanOnce();
    const status = JSON.parse(fs.readFileSync(path.join(k.state.breaker.stateFile, "..", "felix_keeper_status.json"), "utf-8"));
    assert.equal(lc(status.branches[0].addressesRegistry), lc(REG));
    assert.equal(status.branches[0].feedKind, FEED_KIND.LEGACY_CHECKED);
    assert.equal(status.branches[0].sendEligible, true);
  });

  test("fail closed: a getter that reverts / answers zero / has no code, and a configured troveManager / priceFeed / collToken that differs", async () => {
    const reason = async (chainOpts = {}, env = {}) => {
      const { k } = mkFelix({ rpc: felixChain(chainOpts), env });
      await k.init();
      return k.state.branches[0].ok ? "VERIFIED" : k.state.branches[0].reason;
    };
    const names = { troveManager: "TROVE_MANAGER", borrowerOperations: "BORROWER_OPERATIONS", activePool: "ACTIVE_POOL", priceFeed: "PRICE_FEED", collToken: "COLL_TOKEN" };
    for (const [fn, code] of Object.entries(names)) {
      assert.equal(await reason({ regFails: new Set([fn]) }), `UNVERIFIED: ${code}_UNVERIFIED`, `${fn}() reverts`);
      assert.equal(await reason({ regValues: { [fn]: ethers.ZeroAddress } }), `UNVERIFIED: ${code}_UNVERIFIED`, `${fn}() is zero`);
    }
    for (const [addr, code] of [[TM, "TROVE_MANAGER"], [BO, "BORROWER_OPERATIONS"], [AP, "ACTIVE_POOL"], [PF, "PRICE_FEED"], [WHYPE, "COLL_TOKEN"]]) {
      assert.equal(await reason({ noCode: new Set([addr]) }), `UNVERIFIED: ${code}_UNVERIFIED`, `no code at ${code}`);
    }
    assert.equal(await reason({ noCode: new Set([REG]) }), "UNVERIFIED: NO_CODE_AT_ADDRESSES_REGISTRY");
    const cfg = (tm = "", pf = "", coll = "") => ({ APEX_FELIX_TROVE_MANAGERS: `HYPE:${REG}:18:${MCR_BP}:${tm}:${pf}:${coll}` });
    assert.equal(await reason({}, cfg(rand())), "UNVERIFIED: TROVE_MANAGER_MISMATCH");
    assert.equal(await reason({}, cfg("", rand())), "UNVERIFIED: PRICE_FEED_MISMATCH");
    assert.equal(await reason({}, cfg("", "", rand())), "UNVERIFIED: COLL_TOKEN_MISMATCH");
    assert.equal(await reason({}, cfg(TM, PF, WHYPE)), "VERIFIED", "configured values equal to the registry's");
    assert.equal(await reason({ apToken: rand() }), "UNVERIFIED: COLL_TOKEN_MISMATCH", "ActivePool.collToken() != registry collToken()");
  });

  test("an LST branch (priceSource 0) verifies, scans and broadcasts when armed; priceSource 1 is rejected", async () => {
    const a = await armed({ rpc: felixChain({ feedKind: "lst" }) });
    assert.equal(a.k.state.branches[0].feedKind, FEED_KIND.LST);
    const ev = await a.k.scanOnce();
    assert.equal(ev.branches[0].sendEligible, true);
    assert.equal(ev.executionResult.status, "EXECUTED_PROFIT_CAPTURED", js(ev.executionResult));
    assert.equal(a.pstats.broadcasts, 1);
    const one = mkFelix({ rpc: felixChain({ feedKind: "lst", priceSource: 1 }) }).k;
    await one.init();
    assert.equal(one.state.branches[0].reason, "UNVERIFIED: PRICE_FEED_DISABLED");
  });

  test("a legacy branch whose feed answers neither priceSource() nor priceFeedDisabled(): scanned in dry run, NEVER sent when armed", async () => {
    const stats = {};
    const env = { APEX_FELIX_TROVE_MANAGERS: `CUSTOM:${REG}:18:${MCR_BP}` };
    const dry = mkFelix({ rpc: felixChain({ feedKind: "legacy_unverified", stats }), env }).k;
    await dry.init();
    assert.equal(dry.state.branches[0].feedKind, FEED_KIND.LEGACY_UNVERIFIED_ENABLED);
    const ev = await dry.scanOnce();
    assert.deepEqual(ev.opportunity.troveIds, ["11", "13"], "troves scanned, the batch planned and probed");
    assert.equal(ev.branches[0].sendEligible, false);
    assert.equal(ev.executionResult.status, "DRY_RUN_NOT_ARMED");
    assert.ok(stats.probes >= 1);

    const a = await armed({ rpc: felixChain({ feedKind: "legacy_unverified" }), env });
    assert.equal(a.info.mode, FELIX_MODE_ARMED);
    const e2 = await a.k.scanOnce();
    assert.equal(e2.executionResult.status, `SKIP_${LEGACY_FEED_BLOCK_REASON}`);
    assert.equal(e2.executionResult.reason, "LEGACY_FEED_ENABLED_UNVERIFIABLE");
    assert.equal(e2.tried[0].sendBlocked, "LEGACY_FEED_ENABLED_UNVERIFIABLE");
    assert.equal(e2.liveBroadcast, false);
    assert.equal(a.pstats.signs, undefined, "never signed");
    assert.equal(a.pstats.broadcasts, undefined, "never broadcast");
    assert.ok(!fs.existsSync(path.join(a.dir, "felix_pending_tx.json")));
    // and maybeSend itself refuses such a branch (defense in depth)
    const direct = await a.k.maybeSend({ branch: a.k.state.branches[0], plan: { branch: "HYPE" } }, 40, usdToE18(40));
    assert.equal(direct.reason, "LEGACY_FEED_ENABLED_UNVERIFIABLE");
  });
});

test("Felix JSON collateral cap applies to verified gross proceeds during scan and send", async () => {
  const branch = (extra = {}) => JSON.stringify([{ branch: "WHYPE", addressesRegistry: REG, collDecimals: 18, mcrBp: MCR_BP, ...extra }]);
  const uncapped = await armed({ env: { APEX_FELIX_TROVE_MANAGERS: branch() } });
  assert.equal((await uncapped.k.scanOnce()).opportunity.grossUsd, 26, "control: no per-branch cap");
  // the per-branch JSON cap reaches the branch state and wins over APEX_FELIX_COLL_COMP_CAP
  const { k, pstats } = await armed({ env: { APEX_FELIX_TROVE_MANAGERS: branch({ collCompCap: 0.1 }), APEX_FELIX_COLL_COMP_CAP: "100" } });
  assert.equal(k.state.branches[0].cfg.collCompCap, 0.1);
  const ev = await k.scanOnce();
  assert.equal(ev.opportunity.grossUsd, 8, "troves 11 and 13 each capped at 0.1 WHYPE x $40");
  assert.equal(ev.executionResult.status, "EXECUTED_PROFIT_CAPTURED");
  assert.ok(ethers.Transaction.from(pstats.signed).maxPriorityFeePerGas < gwei(65), "the tip is sized from the capped gross");
});

test("Felix honors both shared halt files and writes its own trip to felix_HALT only", async () => {
  const dir = tmp("felix-halt-files");
  const globalHaltFile = path.join(dir, "GLOBAL_HALT");
  const a = await armed({ dir, globalHaltFile, prov: { balance: 0n } });
  for (const file of [globalHaltFile, path.join(dir, "HALT")]) {
    fs.writeFileSync(file, "owner halt");
    const ev = await a.k.scanOnce();
    assert.equal(ev.executionResult.status, "BREAKER_BLOCKED");
    assert.equal(fs.readFileSync(file, "utf8"), "owner halt", "only ever read");
    fs.unlinkSync(file);
  }
  assert.equal((await a.k.scanOnce()).executionResult.status, "HALT_OPERATOR_HYPE_FLOOR");
  assert.ok(fs.existsSync(path.join(dir, "felix_HALT")));
  assert.ok(!fs.existsSync(path.join(dir, "HALT")));
  assert.equal(a.pstats.signs, undefined);
  // the arbitrage keeper's breaker (its own HALT + GLOBAL_HALT on the same directory) is untouched by the Felix trip
  const arb = new Breaker({ maxConsecutiveReverts: 3, maxDailyGasWei: E18, haltFile: path.join(dir, "HALT"), globalHaltFile, stateFile: path.join(dir, "breaker_state.json") });
  assert.deepEqual(arb.canBroadcast(), { ok: true });
  // Felix resumes only when the owner deletes felix_HALT
  a.provider.st.balance = 10n * E18;
  assert.equal((await a.k.scanOnce()).executionResult.status, "BREAKER_BLOCKED");
  fs.unlinkSync(path.join(dir, "felix_HALT"));
  assert.equal((await a.k.scanOnce()).executionResult.status, "EXECUTED_PROFIT_CAPTURED");
});

test("Felix supports crash-day gas above 2 gwei and stays within the 500 gwei all-in cap", async () => {
  const rpc = felixChain({ block: () => ({ number: "0x64", timestamp: q(Math.floor(Date.now() / 1000)), baseFeePerGas: q(gwei(400)), gasLimit: q(3_000_000) }) });
  const a = await armed({ rpc });
  assert.equal(loadFelixConfig({}).maxRollingRevertGasUsd, 25);
  assert.equal((await a.k.scanOnce()).executionResult.status, "EXECUTED_PROFIT_CAPTURED");
  const tx = ethers.Transaction.from(a.pstats.signed);
  assert.equal(tx.maxFeePerGas, gwei(500), "the all-in fee is capped at APEX_FELIX_MAX_GAS_GWEI");
  assert.equal(tx.maxPriorityFeePerGas, gwei(100), "the 30% tip (~116 gwei) is clamped to the 100 gwei headroom over the 400 gwei base fee");
  const noRoom = await armed({ rpc: felixChain({ block: () => ({ number: "0x64", timestamp: q(Math.floor(Date.now() / 1000)), baseFeePerGas: q(gwei(500) - gwei(0.01) + 1n), gasLimit: q(3_000_000) }) }) });
  const refused = await noRoom.k.scanOnce();
  assert.equal(refused.opportunity, null, "no headroom for the 0.01 gwei floor under the cap: no viable bid");
  assert.equal(refused.tried[0].reason, "NO_VIABLE_PRIORITY_BID");
  assert.equal(noRoom.pstats.signs, undefined);
});

for (const branch of ["WHYPE", "UBTC", "UETH"]) {
  test(`${branch} legacy liquidation requires the core anchor and batch simulation on the broadcast endpoint`, async () => {
    const env = { APEX_FELIX_TROVE_MANAGERS: `${branch}:${REG}:18:${MCR_BP}` };
    const scan = felixChain({ feedKind: "legacy_unverified" });
    const good = await armed({ rpc: scan, env });
    assert.equal((await good.k.scanOnce()).executionResult.status, "EXECUTED_PROFIT_CAPTURED");
    assert.ok(ethers.Transaction.from(good.pstats.signed).maxPriorityFeePerGas > gwei(0.01));
    const status = JSON.parse(fs.readFileSync(path.join(good.dir, "felix_keeper_status.json"), "utf8"));
    assert.equal(status.operatorBalanceWei, String(10n * E18));
    const badOracle = felixChain({ feedKind: "legacy_unverified", ctl: { corePrice: PRICE * 2n } });
    const stale = await armed({ rpc: scan, bcastRpc: badOracle, env });
    assert.equal((await stale.k.scanOnce()).executionResult.status, "SKIP_CORE_ORACLE_UNVERIFIED");
    assert.equal(stale.pstats.signs, undefined);
    const badBatch = felixChain({ feedKind: "legacy_unverified", batchRevert: new Error("fixture revert") });
    const reverted = await armed({ rpc: scan, bcastRpc: badBatch, env });
    assert.equal((await reverted.k.scanOnce()).executionResult.status, "SKIP_RESIM_FAILED");
    assert.equal(reverted.pstats.signs, undefined);
  });
}

// =================================================================================================================
// 4. Launch seal
// =================================================================================================================
describe("launch seal (16 files, the executor bytecode unchanged)", () => {
  test("felix_cdp_keeper.mjs is sealed, the lock is intact and the sealed bytecode SHA-256 is still 776128b7...", () => {
    assert.ok(SEALED_FILES.includes("mev_bot/felix_cdp_keeper.mjs"));
    for (const f of fs.readdirSync(KIT).filter((x) => x.endsWith(".mjs"))) assert.ok(SEALED_FILES.includes(`mev_bot/${f}`), `${f} is not sealed`);
    const lock = JSON.parse(fs.readFileSync(path.join(KIT, "launch_lock.json"), "utf-8"));
    assert.equal(lock.expectedBytecodeSha256, SEALED_BYTECODE_SHA256);
    assert.ok(lock.lockedFileCount >= 16);
    assert.equal(lock.lockedFileCount, Object.keys(lock.files).length);
    assert.equal(lock.lockedFileCount, SEALED_FILES.length);
    assert.ok(lock.files["mev_bot/felix_cdp_keeper.mjs"]);
    assert.ok(lock.files["contracts/ApexAtomicFlashExecutor.sol"]);
    const r = verifyLaunchLock({});
    assert.equal(r.ok, true, r.errors.join("; "));
    assert.equal(r.checkedFiles, SEALED_FILES.length);
    assert.equal(crypto.createHash("sha256").update(art.bytecode, "utf-8").digest("hex"), SEALED_BYTECODE_SHA256, "the compiled executor is byte-identical");
  });
});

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
  INDEX_RPC_TIMEOUT_MS,
} from "../../keeper_engine.mjs";
import { IFACE, WOOFI, HYPERLEND, MULTICALL3, TOKENS, loadArtifact, readManyMulticall } from "../../hyperevm_common.mjs";
import {
  loadFelixConfig, parseFelixBranches, encodeTroveReadCalls, decodeTroveReads, evaluateTroveCandidate, buildBatchLiquidationPlan, felixProfitCheck,
  createFelixKeeper, collCompCapRaw, usdToE18, felixRevertReason, FELIX_IFACE, TROVE_STATUS, FELIX_SMALL_BLOCK_GAS_CAP, FELIX_MODE_DRY_RUN,
  FELIX_MODE_ARMED, DEFAULT_FELIX_BRANCHES, VIRTUAL_LIQUIDATOR, TROVE_READS_PER_TROVE,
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
const PRICE = 40n * E18;                                             // HYPE branch: $40 per HYPE (18-decimal price)
const MCR_BP = 12_000;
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

function felixChain({ troves = TROVES(), price = PRICE, oracleFailure = false, multicall = true, est = (ids) => 150_000n + 320_000n * BigInt(ids.length), failReads = new Set(), stats = {}, extra = {}, block = null } = {}) {
  const tmI = FELIX_IFACE.troveManager;
  const pfI = FELIX_IFACE.priceFeed;
  const ids = () => [...troves.keys()];
  const icrOf = (t, p) => (t.debt === 0n ? ethers.MaxUint256 : (t.coll * p) / t.debt);
  const liquidatable = (id) => {
    const t = troves.get(BigInt(id));
    return t && (t.status === TROVE_STATUS.ACTIVE || t.status === TROVE_STATUS.ZOMBIE) && icrOf(t, price) < BigInt(MCR_BP) * 10n ** 14n;
  };
  const views = (to, data) => {
    if (to === lc(PF)) {
      const tx = pfI.parseTransaction({ data });
      if (tx.name === "fetchPrice") return pfI.encodeFunctionResult("fetchPrice", [price, oracleFailure]);
      if (tx.name === "lastGoodPrice") return pfI.encodeFunctionResult("lastGoodPrice", [price]);
      return null;
    }
    if (to !== lc(TM)) return null;
    const tx = tmI.parseTransaction({ data });
    const id = tx.args.length ? tx.args[0] : null;                 // an ethers Result throws past its last field
    const t = troves.get(typeof id === "bigint" ? id : 0n);
    switch (tx.name) {
      case "getTroveIdsCount": return tmI.encodeFunctionResult(tx.name, [ids().length]);
      case "getTroveFromTroveIdsArray": return tmI.encodeFunctionResult(tx.name, [ids()[Number(id)]]);
      case "getCurrentICR": return failReads.has(id) ? null : tmI.encodeFunctionResult(tx.name, [icrOf(t, tx.args[1])]);
      case "getTroveEntireDebt": return failReads.has(id) ? null : tmI.encodeFunctionResult(tx.name, [t.debt]);
      case "getTroveEntireColl": return tmI.encodeFunctionResult(tx.name, [t.coll]);
      case "getTroveStatus": return tmI.encodeFunctionResult(tx.name, [t.status]);
      case "batchLiquidateTroves":
        stats.liquidationSims = (stats.liquidationSims || 0) + 1;
        if (!tx.args[0].some((x) => liquidatable(x))) return Object.assign(new Error("execution reverted"), { data: tmI.encodeErrorResult("NothingToLiquidate", []) });
        return "0x";
      default: return null;
    }
  };
  return chain({
    multicall, stats, block, views,
    codes: { [TM]: "0x6080", [PF]: "0x6080" },
    extra: {
      eth_estimateGas: ([tx]) => {
        stats.estimates = (stats.estimates || 0) + 1;
        const [list] = FELIX_IFACE.troveManager.decodeFunctionData("batchLiquidateTroves", tx.data);
        return ethers.toQuantity(est(list));
      },
      eth_usingBigBlocks: () => false,
      ...extra,
    },
  });
}

const felixEnv = (o = {}) => ({ APEX_FELIX_TROVE_MANAGERS: `HYPE:${TM}:${PF}:18:${MCR_BP}`, ...o });

function stubProvider(rpc, { balance = 10n * E18, pending = 7, latest = 7, receipt = () => ({ status: 1, gasUsed: 700_000n, effectiveGasPrice: gwei(0.2) }), broadcastErr = null, seen = null, stats = {} } = {}) {
  return {
    send: (m, p) => rpc.call(m, p),
    getTransactionCount: async (a, tag) => (tag === "pending" ? pending : latest),
    getBalance: async () => balance,
    broadcastTransaction: async (signed) => {
      stats.broadcasts = (stats.broadcasts || 0) + 1;
      stats.signed = signed;
      if (broadcastErr) throw broadcastErr;
      return { hash: ethers.Transaction.from(signed).hash };
    },
    getTransaction: async () => seen,
    waitForTransaction: async () => receipt(),
  };
}

function stubSigner(stats = {}) {
  const w = ethers.Wallet.createRandom();
  return {
    wallet: w,
    getAddress: async () => w.address,
    signTransaction: async (tx) => {
      stats.signs = (stats.signs || 0) + 1;
      return w.signTransaction(tx);
    },
  };
}

function mkFelix({ rpc, env = {}, signer = null, provider = null, mids = { HYPE: 40 }, now = () => Date.now(), dir = tmp("felix"), logs = [] } = {}) {
  const config = loadFelixConfig(felixEnv(env));
  const k = createFelixKeeper({ rpc, config, signer, provider, mids: async () => mids, stateDir: dir, now, log: (m) => logs.push(m) });
  return { k, config, dir, logs };
}

describe("Felix CDP keeper: config and address book", () => {
  test("defaults: disarmed, HYPE / UBTC / kHYPE descriptors with NO addresses (each skipped), small-block cap 2.5M", () => {
    const c = loadFelixConfig({});
    assert.equal(c.liveArmed, false);
    assert.deepEqual(c.branches.map((b) => b.branch), ["HYPE", "UBTC", "kHYPE"]);
    assert.ok(c.branches.every((b) => b.troveManager === "" && b.priceFeed === ""), "no unverified address ships");
    assert.deepEqual(DEFAULT_FELIX_BRANCHES.map((b) => b.mcrBp), [12_000, 11_000, 12_000]);
    assert.equal(c.maxTxGas, 2_500_000);
    assert.equal(FELIX_SMALL_BLOCK_GAS_CAP, 2_500_000);
    assert.equal(c.gasCompWei, 37_500_000_000_000_000n, "0.0375 of the wrapped gas token");
    assert.equal(c.collCompBp, 50, "0.5 % of the collateral");
    assert.equal(c.minOperatorHype, 0.15);
    assert.equal(c.maxRollingRevertGasUsd, 5);
    assert.throws(() => loadFelixConfig({ APEX_FELIX_MAX_TX_GAS: "2500001" }), /APEX_FELIX_MAX_TX_GAS/, "the cap cannot be raised");
    assert.equal(loadFelixConfig({ APEX_FELIX_LIVE_ARMED: "true" }).liveArmed, false, "only the exact 1 arms");
  });

  test("APEX_FELIX_TROVE_MANAGERS: comma descriptors and JSON parse; malformed entries refuse to start", () => {
    const a = rand();
    const b = rand();
    const c = parseFelixBranches(`HYPE:${a}:${b}:18:12000,UBTC::none:8:11000`);
    assert.equal(c[0].troveManager, a);
    assert.equal(c[0].priceFeed, b);
    assert.equal(c[0].collToken, TOKENS.WHYPE.address);
    assert.equal(c[1].troveManager, "", "an empty or 'none' address is unset (skipped)");
    const j = parseFelixBranches(JSON.stringify([{ branch: "kHYPE", troveManager: a, priceFeed: b, collDecimals: 18, mcrBp: 12000 }]));
    assert.equal(j[0].branch, "kHYPE");
    assert.equal(j[0].collToken, TOKENS.kHYPE.address);
    for (const bad of [
      `HYPE:${a}:${b}:18`, `HYPE:0x1234:${b}:18:12000`, `HYPE:${a}:${b}:40:12000`, `HYPE:${a}:${b}:18:10000`, `HYPE:${a}:${b}:18:12000.5`,
      `HY-PE:${a}:${b}:18:12000`, `HYPE:${a}:${b}:18:12000,hype:${a}:${b}:18:12000`, "[not json", "{}",
    ]) assert.throws(() => parseFelixBranches(bad), /APEX_FELIX_TROVE_MANAGERS/, bad);
  });
});

describe("Felix CDP keeper: pure math (exact BigInt)", () => {
  const branch = { branch: "HYPE", mcrBp: MCR_BP };
  const ctx = { priceE18: PRICE, hypeUsdE18: usdToE18(40), minDebtWei: 2000n * E18, gasCompWei: 37_500_000_000_000_000n, collCompBp: 50, collCompCapRaw: collCompCapRaw(2, 18), atRiskMarginBp: 1000 };
  const row = (id) => ({ troveId: id, ...TROVES().get(id), icr: (TROVES().get(id).coll * PRICE) / TROVES().get(id).debt });

  test("gas compensation + 0.5 % collateral bonus, strict ICR < MCR, zombies, closed troves, unreadable rows", () => {
    const t11 = evaluateTroveCandidate(row(11n), branch, ctx);
    assert.equal(t11.liquidatable, true);
    assert.equal(t11.zombie, false);
    assert.equal(t11.collBonusQty, 5n * 10n ** 17n, "0.5 % of 100 HYPE");
    assert.equal(t11.collBonusUsdE18, 20n * E18);
    assert.equal(t11.gasCompUsdE18, 15n * 10n ** 17n, "0.0375 HYPE x $40");
    assert.equal(t11.grossUsdE18, 215n * 10n ** 17n);
    const z = evaluateTroveCandidate(row(13n), branch, ctx);
    assert.equal(z.zombie, true);
    assert.equal(z.liquidatable, true);
    assert.equal(z.reason, "ZOMBIE_BELOW_MCR");
    assert.equal(z.grossUsdE18, 75n * 10n ** 17n, "$6 bonus + $1.50 gas compensation");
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
    assert.equal(mismatch.reason, "ICR_MISMATCH", "an on-chain ICR that disagrees with coll x price / debt is skipped");
    assert.equal(mismatch.liquidatable, false);
    const noPrice = evaluateTroveCandidate(row(11n), branch, { ...ctx, hypeUsdE18: null });
    assert.equal(noPrice.liquidatable, true);
    assert.equal(noPrice.grossUsdE18, null, "no HYPE price: no reward value (fail closed in the plan)");
    const capped = evaluateTroveCandidate(row(11n), branch, { ...ctx, collCompCapRaw: 10n ** 17n });
    assert.equal(capped.collBonusQty, 10n ** 17n, "the collateral compensation is capped");
  });

  test("felixProfitCheck: gasComp + collBonus - gasCost >= minProfit and gas <= 2.5M (gas cost rounds up)", () => {
    const ok = felixProfitCheck({ grossUsdE18: 215n * 10n ** 17n, gasUnits: 470_000, gasPriceWei: gwei(0.21), hypeUsdE18: usdToE18(40), minProfitUsdE18: usdToE18(0.5) });
    assert.equal(ok.ok, true);
    assert.equal(ok.gasCostWei, 470_000n * gwei(0.21));
    assert.equal(ok.gasCostUsdE18, 3_948_000_000_000_000n, "98,700 gwei x $40");
    assert.equal(ok.netUsdE18, 215n * 10n ** 17n - 3_948_000_000_000_000n);
    assert.equal(felixProfitCheck({ grossUsdE18: 215n * 10n ** 17n, gasUnits: 2_500_001, gasPriceWei: 1n, hypeUsdE18: E18, minProfitUsdE18: 1n }).reason, "GAS_ABOVE_SMALL_BLOCK_CAP");
    assert.equal(felixProfitCheck({ grossUsdE18: 4n * 10n ** 17n, gasUnits: 470_000, gasPriceWei: gwei(0.21), hypeUsdE18: usdToE18(40), minProfitUsdE18: usdToE18(0.5) }).reason, "BELOW_MIN_PROFIT");
    assert.equal(felixProfitCheck({ grossUsdE18: E18, gasUnits: 1, gasPriceWei: 1n, hypeUsdE18: null, minProfitUsdE18: 1n }).reason, "NO_HYPE_PRICE");
    assert.equal(felixProfitCheck({ grossUsdE18: 0n, gasUnits: 1, gasPriceWei: 1n, hypeUsdE18: 1n, minProfitUsdE18: 0n }).gasCostUsdE18, 1n, "a fraction of a wei-USD is charged as 1");
  });

  test("buildBatchLiquidationPlan: highest reward first, marginal gas, maxBatch and the small-block gas cap", () => {
    const evals = [11n, 12n, 13n, 14n, 15n, 16n].map((id) => evaluateTroveCandidate(row(id), branch, ctx));
    const opts = { branch: "HYPE", troveManager: TM, gasPriceWei: gwei(0.21), hypeUsdE18: usdToE18(40), minProfitUsdE18: usdToE18(0.5) };
    const p = buildBatchLiquidationPlan(evals, opts);
    assert.equal(p.ok, true, p.reason);
    assert.deepEqual(p.troveIds, [11n, 13n], "the two liquidatable troves, larger reward first");
    assert.equal(p.zombies, 1);
    assert.equal(p.gasUnits, 150_000n + 2n * 320_000n);
    assert.equal(p.grossUsdE18, 29n * E18);
    assert.equal(buildBatchLiquidationPlan(evals, { ...opts, maxBatch: 1 }).troveIds.length, 1);
    const one = buildBatchLiquidationPlan(evals, { ...opts, perTroveGas: 1_200_000 });
    assert.deepEqual(one.troveIds, [11n], "only (2.5M - 150k) / 1.2M = 1 trove fits a small block");
    assert.equal(buildBatchLiquidationPlan(evals, { ...opts, perTroveGas: 2_400_000 }).reason, "GAS_ABOVE_SMALL_BLOCK_CAP");
    assert.equal(buildBatchLiquidationPlan(evals, { ...opts, minProfitUsdE18: usdToE18(1000) }).ok, false);
    assert.equal(buildBatchLiquidationPlan(evals.filter((e) => !e.liquidatable), opts).reason, "NOTHING_LIQUIDATABLE");
    // a trove whose reward is below its own marginal gas is left out of the batch
    const pricey = buildBatchLiquidationPlan(evals, { ...opts, gasPriceWei: gwei(700) });
    assert.deepEqual(pricey.troveIds, [11n], "the $7.50 zombie does not pay 320k gas at 700 gwei ($8.96)");
  });

  test("encodeTroveReadCalls / Multicall3 / decodeTroveReads: 4 reads per trove, a partial answer fails closed", async () => {
    const ids = [11n, 12n, 13n];
    const calls = encodeTroveReadCalls(TM, ids, PRICE);
    assert.equal(calls.length, ids.length * TROVE_READS_PER_TROVE);
    const names = calls.map(([m, [tx]]) => {
      assert.equal(m, "eth_call");
      assert.equal(lc(tx.to), lc(TM));
      return FELIX_IFACE.troveManager.parseTransaction({ data: tx.data });
    });
    assert.deepEqual(names.slice(0, 4).map((t) => t.name), ["getCurrentICR", "getTroveEntireDebt", "getTroveEntireColl", "getTroveStatus"]);
    assert.equal(names[0].args[1], PRICE, "getCurrentICR is read at the branch price");
    for (const multicall of [true, false]) {
      const stats = {};
      const rpc = felixChain({ multicall, stats, failReads: new Set([12n]) });
      const rows = decodeTroveReads(ids, await readManyMulticall(rpc, calls, { chunkSize: 200 }));
      if (multicall) assert.equal(stats.aggregate3, 1, "12 reads in one aggregate3");
      assert.equal(rows[0].icr, (100n * E18 * PRICE) / (3500n * E18));
      assert.equal(rows[0].status, TROVE_STATUS.ACTIVE);
      assert.equal(rows[1].error, "TROVE_UNREADABLE", "a reverted read in the batch leaves that trove unread");
      assert.equal(rows[2].status, TROVE_STATUS.ZOMBIE);
    }
  });
});

describe("Felix CDP keeper: scan, simulation and safety gates", () => {
  test("dry run (APEX_FELIX_LIVE_ARMED=0): plans, simulates batchLiquidateTroves and estimates gas, NEVER signs or broadcasts", async () => {
    const stats = {};
    const pstats = {};
    const rpc = felixChain({ stats });
    const signer = stubSigner(pstats);
    const { k, dir } = mkFelix({ rpc, signer, provider: stubProvider(rpc, { stats: pstats }) });
    const info = await k.init();
    assert.equal(info.armed, false);
    assert.equal(info.mode, FELIX_MODE_DRY_RUN);
    assert.equal(info.liquidator, VIRTUAL_LIQUIDATOR, "a signer is ignored while disarmed");
    assert.equal(stats.eth_usingBigBlocks, undefined, "nothing armed-only is even asked");
    const ev = await k.scanOnce();
    assert.equal(ev.mode, FELIX_MODE_DRY_RUN);
    assert.equal(ev.liveBroadcast, false);
    assert.equal(ev.executionResult.status, "DRY_RUN_NOT_ARMED");
    assert.deepEqual(ev.opportunity.troveIds, ["11", "13"]);
    assert.equal(ev.opportunity.zombies, 1);
    assert.ok(Number(ev.opportunity.gasLimit) <= FELIX_SMALL_BLOCK_GAS_CAP);
    assert.ok(ev.opportunity.netUsdAfterEstimate > 28, js(ev.opportunity));
    assert.equal(ev.branches[0].zombies, 2, "the status-4 trove and the active small-debt trove");
    assert.equal(ev.branches[0].zombiesLiquidatable, 1);
    assert.equal(ev.branches[0].liquidatable, 2);
    assert.equal(stats.liquidationSims, 1, "batchLiquidateTroves eth_call");
    assert.equal(stats.estimates, 1, "eth_estimateGas");
    assert.equal(stats.eth_sendRawTransaction, undefined);
    assert.equal(pstats.signs, undefined, "never signed");
    assert.equal(pstats.broadcasts, undefined, "never broadcast");
    assert.ok(stats.aggregate3 >= 2, "round A and round B ride Multicall3");
    assert.deepEqual(ev.skippedBranches, []);
    const status = JSON.parse(fs.readFileSync(path.join(dir, "felix_keeper_status.json"), "utf-8"));
    assert.equal(status.mode, FELIX_MODE_DRY_RUN);
    assert.equal(status.armed, false);
    assert.equal(status.kitVersion, 2.4);
    assert.equal(status.policy.smallBlockCap, 2_500_000);
    assert.ok(!fs.existsSync(path.join(dir, "felix_keeper_status.json.tmp")), "written atomically (temp + rename)");
    const line = JSON.parse(fs.readFileSync(path.join(dir, "felix_events.jsonl"), "utf-8").trim().split("\n").pop());
    assert.equal(line.executionResult.status, "DRY_RUN_NOT_ARMED");
    assert.equal(status.totals.simulatedOpportunities, 1);
  });

  test("unset default branches are skipped cleanly; an oracle failure or no code keeps a branch off (fail closed)", async () => {
    const stats = {};
    const rpc = felixChain({ stats });
    const k = createFelixKeeper({ rpc, config: loadFelixConfig({}), mids: async () => ({ HYPE: 40 }), stateDir: tmp("unset"), log: () => {} });
    const info = await k.init();
    assert.ok(info.branches.every((b) => !b.ok && /UNSET/.test(b.reason)), js(info.branches));
    const ev = await k.scanOnce();
    assert.equal(ev.opportunity, null);
    assert.equal(ev.skippedBranches.length, 3);
    assert.equal(stats.liquidationSims, undefined);

    const failing = mkFelix({ rpc: felixChain({ oracleFailure: true }) }).k;
    await failing.init();
    assert.equal(failing.state.branches[0].ok, false, "fetchPrice() flags an oracle failure: never liquidate on a failing feed");
    const noCode = mkFelix({ rpc: felixChain({ extra: { eth_getCode: () => "0x" } }) }).k;
    await noCode.init();
    assert.match(noCode.state.branches[0].reason, /no code at troveManager/);
  });

  test("a batch whose estimate is above the 2.5M small-block cap shrinks; a single trove above it is rejected", async () => {
    const stats = {};
    const troves = TROVES();
    troves.set(17n, T(200, 7000));                                   // a third liquidatable trove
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

  test("armed: big blocks refuse to arm; HALT blocks every send; a mined batch is charged and counted", async () => {
    await assert.rejects(
      mkFelix({ rpc: felixChain({ extra: { eth_usingBigBlocks: () => true } }), env: { APEX_FELIX_LIVE_ARMED: "1" }, signer: stubSigner(), provider: {} }).k.init(),
      /BIG blocks/,
    );
    await assert.rejects(mkFelix({ rpc: felixChain(), env: { APEX_FELIX_LIVE_ARMED: "1" } }).k.init(), /APEX_FELIX_KEEPER_KEY/, "armed without a key");

    const pstats = {};
    const rpc = felixChain();
    const signer = stubSigner(pstats);
    const dir = tmp("halt");
    const { k } = mkFelix({ rpc, env: { APEX_FELIX_LIVE_ARMED: "1" }, signer, provider: stubProvider(rpc, { stats: pstats }), dir });
    const info = await k.init();
    assert.equal(info.mode, FELIX_MODE_ARMED);
    assert.equal(info.liquidator, signer.wallet.address);
    assert.equal(info.bigBlocks.usingBigBlocks, false);
    fs.writeFileSync(path.join(dir, "HALT"), "owner kill switch\n");
    const halted = await k.scanOnce();
    assert.equal(halted.executionResult.status, "BREAKER_BLOCKED");
    assert.match(halted.executionResult.reason, /HALT/);
    assert.equal(pstats.signs, undefined, "HALT: nothing signed");
    fs.unlinkSync(path.join(dir, "HALT"));
    const sent = await k.scanOnce();
    assert.equal(sent.executionResult.status, "EXECUTED_PROFIT_CAPTURED", js(sent.executionResult));
    assert.equal(sent.liveBroadcast, true);
    assert.equal(pstats.signs, 1);
    assert.equal(pstats.broadcasts, 1);
    const tx = ethers.Transaction.from(pstats.signed);
    assert.equal(lc(tx.to), lc(TM), "a direct-EOA call to the TroveManager: no executor, no flash loan");
    assert.equal(tx.chainId, 999n);
    assert.equal(tx.nonce, 7);
    assert.ok(tx.gasLimit <= 2_500_000n);
    assert.deepEqual([...FELIX_IFACE.troveManager.decodeFunctionData("batchLiquidateTroves", tx.data)[0]], [11n, 13n]);
    assert.equal(k.state.totals.liquidatedTroves, 2);
    assert.equal(k.state.breaker.dailyGasWei, 700_000n * gwei(0.2), "the mined gas is charged");
  });

  test("armed: the rolling revert-gas budget trips the HALT; consecutive reverts pause; the HYPE floor and a pending nonce halt", async () => {
    const reverted = () => ({ status: 0, gasUsed: 500_000n, effectiveGasPrice: gwei(0.2) });   // 0.0001 HYPE = $0.004
    const pstats = {};
    let rpc = felixChain();
    const dir = tmp("roll");
    let { k } = mkFelix({ rpc, env: { APEX_FELIX_LIVE_ARMED: "1", APEX_FELIX_MAX_ROLLING_REVERT_GAS_USD: "0.006" }, signer: stubSigner(pstats), provider: stubProvider(rpc, { receipt: reverted, stats: pstats }), dir });
    await k.init();
    assert.equal((await k.scanOnce()).executionResult.status, "TX_REVERTED_ONCHAIN");
    assert.equal(k.state.breaker.tripped, null, "$0.004 of revert gas is inside the $0.006 rolling budget");
    const second = await k.scanOnce();
    assert.equal(second.executionResult.status, "TX_REVERTED_ONCHAIN");
    assert.ok(fs.existsSync(path.join(dir, "HALT")), "the rolling revert-gas budget wrote the HALT");
    assert.match(fs.readFileSync(path.join(dir, "HALT"), "utf-8"), /APEX_MAX_ROLLING_REVERT_GAS_USD|revert gas/);
    const third = await k.scanOnce();
    assert.equal(third.executionResult.status, "BREAKER_BLOCKED");
    assert.equal(pstats.signs, 2, "nothing signed once tripped");

    // consecutive reverts: a cooldown, not a HALT
    const c = {};
    rpc = felixChain();
    const dir2 = tmp("streak");
    ({ k } = mkFelix({ rpc, env: { APEX_FELIX_LIVE_ARMED: "1", APEX_FELIX_MAX_ROLLING_REVERT_GAS_USD: "100", APEX_FELIX_MAX_CONSECUTIVE_REVERTS: "2" }, signer: stubSigner(c), provider: stubProvider(rpc, { receipt: reverted, stats: c }), dir: dir2 }));
    await k.init();
    await k.scanOnce();
    await k.scanOnce();
    const cooled = await k.scanOnce();
    assert.equal(cooled.executionResult.status, "BREAKER_BLOCKED");
    assert.match(cooled.executionResult.reason, /REVERT_COOLDOWN/);
    assert.ok(!fs.existsSync(path.join(dir2, "HALT")));

    // the liquidator's HYPE below 0.15: a hard halt, nothing signed
    const f = {};
    rpc = felixChain();
    const dir3 = tmp("floor");
    ({ k } = mkFelix({ rpc, env: { APEX_FELIX_LIVE_ARMED: "1" }, signer: stubSigner(f), provider: stubProvider(rpc, { balance: 10n ** 17n, stats: f }), dir: dir3 }));
    await k.init();
    assert.equal((await k.scanOnce()).executionResult.status, "HALT_OPERATOR_HYPE_FLOOR");
    assert.ok(fs.existsSync(path.join(dir3, "HALT")));
    assert.equal(f.signs, undefined);

    // a pending nonce: a hard halt
    const n = {};
    rpc = felixChain();
    ({ k } = mkFelix({ rpc, env: { APEX_FELIX_LIVE_ARMED: "1" }, signer: stubSigner(n), provider: stubProvider(rpc, { pending: 8, latest: 7, stats: n }), dir: tmp("nonce") }));
    await k.init();
    assert.equal((await k.scanOnce()).executionResult.status, "SKIP_PENDING_NONCE");
    assert.equal(n.signs, undefined);
    assert.match(k.state.breaker.tripped, /pending transaction/);
  });

  test("armed: a stale head or a vanished opportunity at 'latest' is not sent; a failed broadcast is looked up first", async () => {
    const s = {};
    let rpc = felixChain({ block: () => ({ number: "0x64", timestamp: ethers.toQuantity(Math.floor(Date.now() / 1000) - 60), baseFeePerGas: ethers.toQuantity(gwei(0.1)), gasLimit: ethers.toQuantity(3_000_000) }) });
    let { k } = mkFelix({ rpc, env: { APEX_FELIX_LIVE_ARMED: "1" }, signer: stubSigner(s), provider: stubProvider(rpc, { stats: s }) });
    await k.init();
    assert.equal((await k.scanOnce()).executionResult.status, "SKIP_STALE_BLOCK");
    assert.equal(s.signs, undefined);

    const b = {};
    rpc = felixChain();
    ({ k } = mkFelix({ rpc, env: { APEX_FELIX_LIVE_ARMED: "1" }, signer: stubSigner(b), provider: stubProvider(rpc, { broadcastErr: new Error("nonce too low https://node.example/KEY99"), seen: null, stats: b }) }));
    await k.init();
    const ev = await k.scanOnce();
    assert.equal(ev.executionResult.status, "BROADCAST_ERROR");
    assert.ok(!js(ev).includes("KEY99"), "redacted");
    assert.equal(b.broadcasts, 1, "never blindly re-sent");
  });

  test("every log line, event and status file is redacted; a revert string with a URL is redacted before it is cut", async () => {
    const logs = [];
    const secret = "SUPERSECRETKEY42";
    const rpc = felixChain({ extra: { eth_getCode: () => { throw new Error(`connect ECONNREFUSED https://private.example.net/v1/${secret}`); } } });
    const { k, dir } = mkFelix({ rpc, logs });
    await k.init();
    assert.match(k.state.branches[0].reason, /https:\/\/private\.example\.net\/\*\*\*/);
    k.say(`probe https://private.example.net/v1/${secret}?apikey=${secret}`);
    await k.scanOnce();
    for (const f of ["felix_keeper_status.json", "felix_events.jsonl"]) {
      const text = fs.readFileSync(path.join(dir, f), "utf-8");
      assert.ok(!text.includes(secret), `${f} carries no key`);
    }
    assert.ok(logs.length > 0 && logs.every((l) => !l.includes(secret)), "log lines are redacted");
    const r = felixRevertReason(Object.assign(new Error("execution reverted"), { data: STR.encodeErrorResult("Error", [`${"y".repeat(80)} https://h.example.net/ABCDEFGHIJKLMNOPQRSTUVWXYZ`]) }));
    assert.ok(r.length <= 120 && !/ABCDEF/.test(r), r);
    assert.ok(r.includes("https://h.example.net/***"), r);
    assert.equal(felixRevertReason(Object.assign(new Error("execution reverted"), { data: FELIX_IFACE.troveManager.encodeErrorResult("NothingToLiquidate", []) })), "NothingToLiquidate");
  });

  test("env.example ships the Felix keeper disarmed, with placeholders only, and loads", () => {
    const env = fs.readFileSync(path.join(KIT, "env.example"), "utf-8");
    assert.match(env, /^APEX_FELIX_LIVE_ARMED=0$/m);
    assert.match(env, /^APEX_MEV_LIVE_ARMED=0$/m);
    assert.match(env, /^APEX_DEPLOY_ARMED=0$/m);
    assert.match(env, /^APEX_FELIX_KEEPER_KEY=$/m, "no key value ships");
    assert.match(env, /^APEX_FELIX_TROVE_MANAGERS=$/m, "no unverified address ships");
    assert.ok(!/0x[0-9a-fA-F]{64}/.test(env));
    const parsed = Object.fromEntries(env.split(/\r?\n/).filter((l) => /^[A-Z0-9_]+=/.test(l)).map((l) => [l.slice(0, l.indexOf("=")), l.slice(l.indexOf("=") + 1)]));
    const c = loadFelixConfig(parsed);
    assert.equal(c.liveArmed, false);
    assert.equal(c.maxTxGas, 2_500_000);
    assert.equal(loadConfig(parsed).liveArmed, false, "the arbitrage keeper still loads the template, disarmed");
    const pkg = JSON.parse(fs.readFileSync(path.join(KIT, "package.json"), "utf-8"));
    assert.equal(pkg.scripts["watch:felix"], "node felix_cdp_keeper.mjs --poll-ms 1000");
    assert.equal(pkg.scripts["watch:felix:once"], "node felix_cdp_keeper.mjs --once");
    for (const section of ["dependencies", "devDependencies"]) {
      for (const [name, v] of Object.entries(pkg[section])) assert.match(v, /^\d+\.\d+\.\d+$/, `${name} stays pinned`);
    }
  });

  test("the keeper module has no raw 0x + 64-hex literal (topics and ids are derived, never pasted)", () => {
    for (const f of ["felix_cdp_keeper.mjs"]) {
      const src = fs.readFileSync(path.join(KIT, f), "utf-8");
      assert.ok(!/\b0x[0-9a-fA-F]{64}\b/.test(src), `${f} has a raw 64-hex literal`);
    }
  });
});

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

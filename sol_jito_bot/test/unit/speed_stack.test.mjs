import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { DRIFT_PROGRAM_ID, LiveArmViolationError } from "../../sol_rpc_safety.mjs";
import { JITO_MAINNET_TIP_ACCOUNTS } from "../../jito_tip_engine.mjs";
import { VERIFIED_LENDING_PROTOCOLS } from "../../lending_liq_scanner.mjs";
import { VERIFIED_CLMM_VENUES } from "../../lst_clmm_scanner.mjs";
import {
  COMPUTE_BUDGET_PROGRAM_ID,
  DISCRIMINATORS,
  KAMINO_MAIN_MARKET,
  SPL_TOKEN_PROGRAM_ID,
  SYSTEM_PROGRAM_ID,
  SYSVAR_INSTRUCTIONS_ID,
  WSOL_MINT,
  base58Decode,
  base58Encode,
  computeKaminoFlashFeeLamports,
} from "../../unsigned_tx_verifier.mjs";
import {
  JITO_EV_INVALID,
  SpeedKernelRefusal,
  evalJitoEvLamports,
  loadNativeSpeedKernels,
  nativeSpeedStatus,
  resetNativeSpeedKernels,
  solanaAmmContract,
  solanaClmmQuote,
  solanaCpmmQuote,
  solanaCyclePrescreen,
  solanaDlmmQuote,
  solanaOptimalCycleBorrow,
  speedStackContract,
} from "../../native_speed_kernels.mjs";
import {
  LEADER_READ_ONLY_RPC_METHODS,
  createBlockhashLeaderCache,
  createLeaderScheduleReader,
} from "../../blockhash_leader_cache.mjs";
import {
  ADDRESS_LOOKUP_TABLE_PROGRAM_ID,
  ALT_ACTIVE_DEACTIVATION_SLOT,
  ALT_LOOKUP_TABLE_META_SIZE,
  ALT_STATE_LOOKUP_TABLE,
  DEFAULT_STAKED_ENDPOINTS,
  altBase58DecodePubkey,
  altBase58Encode,
  createAltLookupResolver,
  decodeAddressLookupTableAccount,
  planMultiLandSubmission,
} from "../../alt_shredstream_adapter.mjs";
import {
  createSolJitoSpeedStack,
  evaluateSpeedStackShadowBundle,
  loadRunnerConfig,
  quoteHopWithSpeedStack,
  runScanOnce,
} from "../../sol_jito_runner.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const FIXTURE = JSON.parse(fs.readFileSync(path.join(HERE, "..", "fixtures", "native_speed_kernel_parity.v1.json"), "utf8"));
const ENV0 = { SOL_JITO_LIVE_ARMED: "0" };
const K = (label) => base58Encode(crypto.createHash("sha256").update(`apex-speed-stack-test:${label}`).digest());
const sha = (label) => crypto.createHash("sha256").update(label).digest("hex");

const camel = (s) => s.replace(/_([a-z0-9])/g, (_, c) => c.toUpperCase());
const dec = (v) => {
  if (typeof v === "string" && /^-?\d+$/.test(v)) return BigInt(v);
  if (Array.isArray(v)) return v.map(dec);
  if (v && typeof v === "object") return Object.fromEntries(Object.entries(v).map(([k, x]) => [camel(k), dec(x)]));
  return v;
};
const strip = (o) =>
  JSON.stringify(
    Object.fromEntries(
      Object.entries(o)
        .filter(([k]) => !["impl", "parityChecked", "parityMismatch"].includes(k))
        .map(([k, v]) => [k, typeof v === "bigint" || typeof v === "number" ? String(v) : v]),
    ),
  );
const want = (o) => JSON.stringify(Object.fromEntries(Object.entries(o).map(([k, v]) => [camel(k), v])));

function checkVectors(kind, run) {
  let n = 0;
  for (const c of FIXTURE[kind]) {
    const args = dec(c.args);
    if (c.ok) assert.equal(strip(run(args)), want(c.out), `${kind} ${JSON.stringify(c.args).slice(0, 120)}`);
    else assert.throws(() => run(args), SpeedKernelRefusal, `${kind} must refuse: ${c.error}`);
    n++;
  }
  return n;
}

// =============================================================================
// 1. Exact JS BigInt twins == Python / Rust twins (fixture computed by apex/core_bridge.py)
// =============================================================================

test("JS twins reproduce every Python-twin vector bit for bit, and both contracts match", () => {
  resetNativeSpeedKernels();
  assert.equal(speedStackContract(), FIXTURE.speed_stack_contract);
  assert.equal(solanaAmmContract(), FIXTURE.solana_amm_contract);
  let total = 0;
  total += checkVectors("cpmm", (a) => solanaCpmmQuote(a.amountIn, a));
  total += checkVectors("clmm", (a) => solanaClmmQuote(a.amountIn, a));
  total += checkVectors("dlmm", (a) => solanaDlmmQuote(a.amountIn, a));
  total += checkVectors("prescreen", (a) => solanaCyclePrescreen(a.hops));
  total += checkVectors("borrow", (a) => solanaOptimalCycleBorrow(a));
  for (const c of FIXTURE.jito) {
    const [g, t, p, b, m] = dec(c.args);
    const r = evalJitoEvLamports({ grossEdgeLamports: g, jitoTipLamports: t, priorityFeeLamports: p, baseFeeLamports: b, minNetLamports: m });
    assert.equal(r.passed, c.passed);
    assert.equal(r.netLamports.toString(), c.net);
    total++;
  }
  assert.equal(total, 84);
  assert.equal(nativeSpeedStatus().source, "js");
});

test("twins refuse floats, bools, strings and out-of-range integers (exact or refused)", () => {
  const pool = { reserveIn: 10_000n, reserveOut: 10_000n, feeNum: 30n, feeDen: 10_000n };
  for (const bad of [1.5, true, "1000", -1n, (1n << 64n)]) {
    assert.throws(() => solanaCpmmQuote(bad, pool), SpeedKernelRefusal);
  }
  assert.throws(() => solanaCpmmQuote(1_000n, { ...pool, feeOnOutput: 1 }), SpeedKernelRefusal);
  assert.throws(() => solanaDlmmQuote(10n, { activeId: 0, binStep: 1, bins: [[0, 1n << 64n, 0, 10]], swapForY: true, clockUnixTs: 1_000 }), /required/);
  const ev = evalJitoEvLamports({ grossEdgeLamports: 1.5, jitoTipLamports: 0n, priorityFeeLamports: 0n, baseFeeLamports: 0n, minNetLamports: 0n });
  assert.equal(ev.passed, false);
  assert.equal(ev.netLamports, JITO_EV_INVALID);
});

// =============================================================================
// 2. Optional Rust N-API loader: contract-gated routing, clean fallback
// =============================================================================

test("N-API loader: absent addon, APEX_NAPI_DISABLE=1 and APEX_RUST_CORE=0 keep JS twins; live addon proves 84/84 parity", async () => {
  try {
    resetNativeSpeedKernels();
    const absent = await loadNativeSpeedKernels({
      env: ENV0,
      specifiers: ["../rust/apex-napi/__nonexistent_addon__.mjs"],
      force: true,
    });
    assert.equal(absent.source, "js");
    assert.match(absent.reason, /not built/);

    const unloaded = await loadNativeSpeedKernels({
      env: ENV0,
      importFn: async () => ({
        nativeLoaded: false,
        loadReason: "binary missing",
        speed_stack_contract: () => speedStackContract(),
        solana_amm_contract: () => solanaAmmContract(),
      }),
      force: true,
    });
    assert.equal(unloaded.source, "js");
    assert.match(unloaded.reason, /not built/);

    const disabled = await loadNativeSpeedKernels({ env: { ...ENV0, APEX_NAPI_DISABLE: "1" }, importFn: async () => ({}), force: true });
    assert.equal(disabled.source, "js");
    assert.match(disabled.reason, /disabled/);

    const off = await loadNativeSpeedKernels({ env: { ...ENV0, APEX_RUST_CORE: "0" }, importFn: async () => ({}), force: true });
    assert.equal(off.source, "js");
    assert.match(off.reason, /switched off/);

    await assert.rejects(() => loadNativeSpeedKernels({ env: { SOL_JITO_LIVE_ARMED: "1" }, force: true }), LiveArmViolationError);

    // Exercise the real auto-discovered rust/apex-napi/index.mjs with crossCheck: true!
    const live = await loadNativeSpeedKernels({ env: { ...ENV0, APEX_NAPI_DISABLE: process.env.APEX_NAPI_DISABLE, APEX_RUST_CORE: process.env.APEX_RUST_CORE }, crossCheck: true, force: true });
    if (live.source === "native") {
      assert.equal(live.nativeLoaded, true);
      assert.equal(live.families.speed_stack, true);
      assert.equal(live.families.solana_amm, true);
      for (const k of Object.keys(live.kernels)) {
        assert.equal(live.kernels[k], "native", `expected ${k} to route natively`);
      }
      let okVectors = 0;
      let total = 0;
      for (const [kind, fn] of [
        ["cpmm", (a) => solanaCpmmQuote(a.amountIn, a)],
        ["clmm", (a) => solanaClmmQuote(a.amountIn, a)],
        ["dlmm", (a) => solanaDlmmQuote(a.amountIn, a)],
        ["prescreen", (a) => solanaCyclePrescreen(a.hops)],
        ["borrow", (a) => solanaOptimalCycleBorrow(a)],
      ]) {
        for (const c of FIXTURE[kind]) {
          const args = dec(c.args);
          if (c.ok) {
            const out = fn(args);
            assert.equal(out.impl, "native", `${kind} should execute natively`);
            assert.equal(out.parityChecked, true);
            assert.equal(strip(out), want(c.out));
            okVectors++;
          } else {
            assert.throws(() => fn(args), SpeedKernelRefusal);
          }
          total++;
        }
      }
      const I128_MIN = -(1n << 127n);
      const I128_MAX = (1n << 127n) - 1n;
      for (const c of FIXTURE.jito) {
        const [g, t, p, b, m] = dec(c.args);
        const r = evalJitoEvLamports({ grossEdgeLamports: g, jitoTipLamports: t, priorityFeeLamports: p, baseFeeLamports: b, minNetLamports: m });
        assert.equal(r.passed, c.passed);
        assert.equal(r.netLamports.toString(), c.net);
        const inI128 = [g, t, p, b, m].every((v) => v >= I128_MIN && v <= I128_MAX);
        if (inI128 && t >= 0n && p >= 0n && b >= 0n && m >= 0n) {
          assert.equal(r.impl, "native");
          assert.equal(r.parityChecked, true);
          okVectors++;
        } else {
          assert.equal(r.impl, "js");
          assert.equal(r.invalid, true);
        }
        total++;
      }
      assert.equal(total, 84);
      const st = nativeSpeedStatus();
      assert.equal(st.stats.parityMismatches, 0);
      assert.equal(st.stats.nativeCalls, okVectors);
    } else {
      assert.equal(live.nativeLoaded, false);
    }
  } finally {
    resetNativeSpeedKernels();
  }
});

test("N-API loader: verified contract routes to native; stale contract, throws and parity mismatches fall back to JS", async () => {
  const pool = { reserveIn: 10_000n, reserveOut: 10_000n, feeNum: 30n, feeDen: 10_000n };
  let nativeCalls = 0;
  const honest = {
    speed_stack_contract: () => speedStackContract(),
    solana_amm_contract: () => solanaAmmContract(),
    solana_cpmm_quote: (amount) => {
      nativeCalls++;
      assert.equal(typeof amount, "bigint");
      return [1_000n, 3n, 906n, 906n];
    },
    eval_jito_ev_lamports: (g, t, p, b, m) => {
      nativeCalls++;
      const net = g - t - p - b;
      return [net > m, net];
    },
  };
  try {
    const st = await loadNativeSpeedKernels({ env: ENV0, importFn: async () => honest, force: true });
    assert.equal(st.source, "native");
    assert.equal(st.kernels.solana_cpmm_quote, "native");
    assert.equal(st.kernels.solana_clmm_quote, "js"); // not exported by this build
    const q = solanaCpmmQuote(1_000n, pool);
    assert.equal(q.impl, "native");
    assert.equal(q.amountOut, 906n);
    const ev = evalJitoEvLamports({ grossEdgeLamports: 450_000n, jitoTipLamports: 60_000n, priorityFeeLamports: 15_000n, baseFeeLamports: 5_000n, minNetLamports: 25_000n });
    assert.equal(ev.impl, "native");
    assert.equal(ev.netLamports, 370_000n);
    assert.equal(nativeCalls, 2);

    // Cross-check mode: a lying native answer is replaced by the twin and counted
    const liar = { ...honest, solana_cpmm_quote: () => [1_000n, 3n, 999n, 999n] };
    await loadNativeSpeedKernels({ env: ENV0, importFn: async () => liar, crossCheck: true, force: true });
    const checked = solanaCpmmQuote(1_000n, pool);
    assert.equal(checked.impl, "js");
    assert.equal(checked.parityMismatch, true);
    assert.equal(checked.amountOut, 906n);
    assert.equal(nativeSpeedStatus().stats.parityMismatches, 1);

    // Throwing native: the twin decides (and still refuses a real refusal itself)
    const thrower = { ...honest, solana_cpmm_quote: () => { throw new Error("native panic"); } };
    await loadNativeSpeedKernels({ env: ENV0, importFn: async () => thrower, force: true });
    assert.equal(solanaCpmmQuote(1_000n, pool).impl, "js");
    assert.throws(() => solanaCpmmQuote(1_000n, { ...pool, reserveIn: 0n }), SpeedKernelRefusal);
    assert.equal(nativeSpeedStatus().stats.nativeErrors, 2);

    // Stale build (contract text differs): nothing routes to native
    const stale = { ...honest, solana_amm_contract: () => "solana_amm/0;stale", speed_stack_contract: () => "speed_stack/1" };
    const st2 = await loadNativeSpeedKernels({ env: ENV0, importFn: async () => stale, force: true });
    assert.equal(st2.source, "js");
    assert.match(st2.reason, /mismatch/);
  } finally {
    resetNativeSpeedKernels();
  }
});

// =============================================================================
// 3. Background blockhash / fee / leader cache (zero hot-path RTT, fail closed)
// =============================================================================

const LEADER = K("jito-leader");
const OTHER = K("plain-leader");

function fakeRpc({ slot = 300_000_100n, blockhash = K("blockhash") } = {}) {
  const calls = { getLatestBlockhash: 0, getRecentPrioritizationFees: 0, getMultipleAccounts: 0, fetchChainHead: 0 };
  return {
    calls,
    state: { slot, blockhash, blockHeight: 289_500_044n },
    async getLatestBlockhash(commitment) {
      calls.getLatestBlockhash++;
      assert.equal(commitment, "processed");
      return { blockhash: this.state.blockhash, lastValidBlockHeight: 289_500_194n, contextSlot: this.state.slot, blockHeight: this.state.blockHeight };
    },
    async getRecentPrioritizationFees() {
      calls.getRecentPrioritizationFees++;
      return [10n, 20n, 30n, 40n].map((f, i) => ({ slot: slot - BigInt(i), prioritizationFee: f }));
    },
    async getMultipleAccounts() {
      calls.getMultipleAccounts++;
      return { context: { slot }, value: [] };
    },
    async fetchChainHead() {
      calls.fetchChainHead++;
      return { slot, blockHeight: 1n, blockhash: "RpcHeadBlockhash1111111111111111111111111111", lastValidBlockHeight: 2n, recentFeeSamples: 0, p50MicroLamportsPerCu: 0n, p75MicroLamportsPerCu: 0n };
    },
  };
}

function fakeLeaderReader({ absoluteSlot = 300_000_100n, slotIndex = 100n } = {}) {
  const calls = { getEpochInfo: 0, getLeaderSchedule: 0 };
  const indexes = Array.from({ length: 40 }, (_, i) => 100 + i);
  return {
    calls,
    async getEpochInfo() {
      calls.getEpochInfo++;
      return { epoch: 700n, absoluteSlot, slotIndex, slotsInEpoch: 432_000n };
    },
    async getLeaderSchedule() {
      calls.getLeaderSchedule++;
      return {
        [LEADER]: indexes.filter((i) => i % 4 !== 3),
        [OTHER]: indexes.filter((i) => i % 4 === 3),
        [DRIFT_PROGRAM_ID]: [500],
      };
    },
  };
}

test("background cache: processed blockhash + fees + leader window read synchronously with zero RTTs", async () => {
  let now = 1_800_000_000_000;
  const rpc = fakeRpc();
  const reader = fakeLeaderReader();
  const fed = [];
  const cache = createBlockhashLeaderCache({
    rpc,
    leaderReader: reader,
    controller: { updateLeaderSchedule: (entries) => fed.push(...entries) },
    jitoValidatorIdentities: [LEADER],
    nowFn: () => now,
    env: ENV0,
  });
  assert.deepEqual(cache.getBlockhash(), { ok: false, reason: "BLOCKHASH_UNAVAILABLE" });
  await cache.refreshAll();
  const before = { ...rpc.calls };
  const bh = cache.getBlockhash();
  assert.equal(bh.ok, true);
  assert.equal(bh.contextSlot, 300_000_100n);
  const head = cache.getChainHead();
  assert.equal(head.cached, true);
  assert.equal(head.p75MicroLamportsPerCu, 30n);
  assert.deepEqual(rpc.calls, before, "hot-path reads issue no RPC");

  const leader = cache.getLeader(300_000_101n);
  assert.equal(leader.ok, true);
  assert.equal(leader.leaderPubkey, LEADER);
  assert.equal(leader.jitoBamEnabled, true);
  assert.equal(cache.getLeader(300_000_103n).jitoBamEnabled, false);
  assert.equal(cache.getLeader(310_000_000n).reason, "LEADER_UNKNOWN");
  assert.ok(fed.length > 0 && fed.every((e) => e.leaderPubkey !== DRIFT_PROGRAM_ID));
  assert.equal(cache.snapshot().stats.driftLeadersDropped, 1);

  // A lagging endpoint never rolls the blockhash back
  rpc.state.slot = 300_000_090n;
  await cache.refreshBlockhash();
  assert.equal(cache.getBlockhash().contextSlot, 300_000_100n);
  assert.equal(cache.snapshot().stats.blockhashRegressionsIgnored, 1);

  // Stale beyond maxBlockhashAgeMs: fail closed
  now += 5_001;
  assert.equal(cache.getBlockhash().reason, "BLOCKHASH_STALE");
  assert.equal(cache.getChainHead(), null);

  // Leader schedule is re-fetched only when the window runs low or the epoch changes
  await cache.refreshLeaderSchedule();
  assert.equal(reader.calls.getLeaderSchedule, 1);
});

test("background cache: start() polls on injected timers, stop() clears them, errors are counted and redacted", async () => {
  const intervals = [];
  const timers = {
    setInterval: (fn, ms) => {
      const h = { fn, ms, cleared: false };
      intervals.push(h);
      return h;
    },
    clearInterval: (h) => {
      h.cleared = true;
    },
  };
  const secretUrl = ["https://rpc.example", "/?api-key=", "Z".repeat(30)].join("");
  const errors = [];
  const cache = createBlockhashLeaderCache({
    rpc: { getLatestBlockhash: async () => { throw new Error(`boom ${secretUrl}`); } },
    timers,
    env: ENV0,
    onError: (e) => errors.push(e),
  });
  cache.start();
  assert.deepEqual(intervals.map((h) => h.ms), [400, 2_000]);
  await new Promise((r) => setImmediate(r));
  await intervals[0].fn();
  await new Promise((r) => setImmediate(r));
  const snap = cache.stop();
  assert.ok(intervals.every((h) => h.cleared));
  assert.ok(snap.stats.errors >= 1);
  assert.equal(JSON.stringify(errors).includes("Z".repeat(30)), false);
  assert.equal(JSON.stringify(snap).includes("Z".repeat(30)), false);
  assert.throws(() => createBlockhashLeaderCache({ rpc: fakeRpc(), env: { SOL_JITO_LIVE_ARMED: "1" } }), LiveArmViolationError);
});

test("leader reader: 2-method read-only allowlist enforced before fetch, https-only, no URL credentials, redacted errors", async () => {
  assert.deepEqual([...LEADER_READ_ONLY_RPC_METHODS].sort(), ["getEpochInfo", "getLeaderSchedule"]);
  const seen = [];
  const token = "T".repeat(32);
  const reader = createLeaderScheduleReader({
    rpcUrls: [`https://rpc.example/?api-key=${token}`],
    env: ENV0,
    fetchImpl: async (url, init) => {
      const body = JSON.parse(init.body);
      seen.push(body.method);
      if (body.method === "getEpochInfo") return { ok: true, json: async () => ({ result: { epoch: 7, absoluteSlot: 1_000, slotIndex: 10, slotsInEpoch: 432_000 } }) };
      return { ok: false, status: 500, json: async () => ({}) };
    },
  });
  const info = await reader.getEpochInfo();
  assert.equal(info.absoluteSlot, 1_000n);
  await assert.rejects(() => reader.call("getSlot"), /leader read-only allowlist/);
  await assert.rejects(() => reader.call("sendTransaction"), /leader read-only allowlist/);
  await assert.rejects(() => reader.getLeaderSchedule(1_000n), (err) => !err.message.includes(token));
  assert.deepEqual(seen, ["getEpochInfo", "getLeaderSchedule"]);
  assert.throws(() => createLeaderScheduleReader({ rpcUrls: ["http://rpc.example"], env: ENV0 }), /https/);
  assert.throws(() => createLeaderScheduleReader({ rpcUrls: ["https://user:pw@rpc.example"], env: ENV0 }), /Credentials/);
  assert.ok(createLeaderScheduleReader({ rpcUrls: ["http://127.0.0.1:8899"], env: ENV0 }));
  assert.throws(() => createLeaderScheduleReader({ rpcUrls: ["https://rpc.example"], env: { SOL_JITO_LIVE_ARMED: "1" } }), LiveArmViolationError);
});

// =============================================================================
// 4. On-chain ALT resolver + multi-land planner
// =============================================================================

function altAccount(addresses, { deactivation = ALT_ACTIVE_DEACTIVATION_SLOT, state = ALT_STATE_LOOKUP_TABLE } = {}) {
  const buf = Buffer.alloc(ALT_LOOKUP_TABLE_META_SIZE + addresses.length * 32);
  buf.writeUInt32LE(state, 0);
  buf.writeBigUInt64LE(deactivation, 4);
  buf.writeBigUInt64LE(300_000_000n, 12);
  buf.writeUInt8(1, 21);
  base58Decode(K("alt-authority")).copy(buf, 22);
  addresses.forEach((a, i) => Buffer.from(base58Decode(a)).copy(buf, ALT_LOOKUP_TABLE_META_SIZE + i * 32));
  return { data: [buf.toString("base64"), "base64"], owner: ADDRESS_LOOKUP_TABLE_PROGRAM_ID, lamports: 1_000_000, executable: false };
}

test("ALT decode: layout, base58 round trip, authority, deactivation and fail-closed refusals", () => {
  const entries = [K("e0"), K("e1"), K("e2")];
  const acct = altAccount(entries);
  const decoded = decodeAddressLookupTableAccount(acct.data[0], { owner: acct.owner });
  assert.equal(decoded.ok, true);
  assert.equal(decoded.active, true);
  assert.deepEqual(decoded.addresses, entries);
  assert.equal(decoded.authority, K("alt-authority"));
  assert.equal(altBase58Encode(altBase58DecodePubkey(entries[0])), entries[0]);
  assert.equal(decodeAddressLookupTableAccount(altAccount(entries, { deactivation: 5n }).data[0]).active, false);
  assert.equal(decodeAddressLookupTableAccount(altAccount(entries, { state: 0 }).data[0]).reason, "ALT_NOT_INITIALIZED");
  assert.equal(decodeAddressLookupTableAccount(Buffer.alloc(57)).reason, "ALT_LENGTH_INVALID");
  assert.equal(decodeAddressLookupTableAccount(acct.data[0], { owner: SYSTEM_PROGRAM_ID }).reason, "ALT_OWNER_MISMATCH");
  assert.equal(decodeAddressLookupTableAccount(altAccount([entries[0], DRIFT_PROGRAM_ID]).data[0]).reason, "ALT_CONTAINS_DRIFT");
});

test("ALT resolver: one getMultipleAccounts per 100 uncached keys, cached by pubkey, stale refresh, refusals reported", async () => {
  const good = K("alt-good");
  const dead = K("alt-deactivated");
  const missing = K("alt-missing");
  const foreign = K("alt-foreign");
  const accounts = {
    [good]: altAccount([K("a0"), K("a1")]),
    [dead]: altAccount([K("b0")], { deactivation: 299_000_000n }),
    [foreign]: { ...altAccount([K("c0")]), owner: SYSTEM_PROGRAM_ID },
  };
  const batches = [];
  const rpc = {
    async getMultipleAccounts(keys, opts) {
      batches.push([...keys]);
      assert.equal(opts.encoding, "base64");
      return { context: { slot: 300_000_100 }, value: keys.map((k) => accounts[k] ?? null) };
    },
  };
  const resolver = createAltLookupResolver({ rpc, env: ENV0 });
  const first = await resolver.resolve([good, dead, missing, foreign, DRIFT_PROGRAM_ID, "not-a-pubkey"], { headSlot: 300_000_100n });
  assert.equal(first.ok, false);
  assert.deepEqual(Object.keys(first.tables), [good]);
  const reasons = Object.fromEntries(first.rejected.map((r) => [r.pubkey, r.reason]));
  assert.equal(reasons[dead], "ALT_DEACTIVATED");
  assert.equal(reasons[missing], "ALT_ACCOUNT_MISSING");
  assert.equal(reasons[foreign], "ALT_OWNER_MISMATCH");
  assert.equal(reasons[DRIFT_PROGRAM_ID], "DRIFT_HARD_BLOCKED");
  assert.equal(reasons["not-a-pubkey"], "INVALID_PUBKEY");
  assert.equal(batches.length, 1);

  // Cached: zero RPC for the same key; synchronous toAltTables for the hot path
  const again = await resolver.resolve([good], { headSlot: 300_000_120n });
  assert.equal(again.ok, true);
  assert.equal(batches.length, 1);
  assert.deepEqual(resolver.toAltTables([good, dead]), { [good]: [K("a0"), K("a1")] });
  // Older than refreshAfterSlots (150): refetched
  await resolver.resolve([good], { headSlot: 300_000_400n });
  assert.equal(batches.length, 2);
  // >100 uncached keys are batched
  const many = Array.from({ length: 150 }, (_, i) => K(`bulk-${i}`));
  await resolver.resolve(many);
  assert.deepEqual(batches.slice(2).map((b) => b.length), [100, 50]);
});

test("multi-land planner: atomic bundles only on Jito bundle lanes, ordered by RTT, unhealthy / slow / Drift skipped", () => {
  const endpoints = [
    { endpointId: "JITO_FRA", kind: "jito_bam_auction", supportsAtomicBundle: true, healthy: true, stakeWeightBp: 9_000n, rttMs: 9 },
    { endpointId: "JITO_NY", kind: "jito_bam_auction", supportsAtomicBundle: true, healthy: true, stakeWeightBp: 9_000n, rttMs: 30 },
    { endpointId: "JITO_SLOW", kind: "jito_bam_auction", supportsAtomicBundle: true, healthy: true, stakeWeightBp: 9_000n, rttMs: 400 },
    { endpointId: "JITO_DOWN", kind: "jito_bam_auction", supportsAtomicBundle: true, healthy: false, stakeWeightBp: 9_000n, rttMs: 5 },
    { endpointId: "drift_relay", kind: "swqos", supportsAtomicBundle: false, healthy: true, stakeWeightBp: 1_000n, rttMs: 3 },
    ...DEFAULT_STAKED_ENDPOINTS,
  ];
  const plan = planMultiLandSubmission({ endpoints, env: ENV0 });
  assert.equal(plan.accepted, true);
  assert.deepEqual(plan.lands.map((l) => l.endpointId), ["JITO_FRA", "JITO_BAM", "JITO_NY"]);
  assert.ok(plan.lands.every((l) => l.lane === "jito_bundle"));
  const skipped = Object.fromEntries(plan.skipped.map((s) => [s.endpointId, s.reason]));
  assert.equal(skipped.JITO_SLOW, "RTT_ABOVE_CEILING");
  assert.equal(skipped.JITO_DOWN, "ENDPOINT_UNHEALTHY");
  assert.equal(skipped.drift_relay, "DRIFT_HARD_BLOCKED");
  assert.equal(skipped.HELIUS_SWQOS, "NON_ATOMIC_LANE_REFUSED");
  assert.equal(plan.submissionsAttempted, 0);
  assert.equal(plan.liveBroadcastCapable, false);
  assert.equal(planMultiLandSubmission({ txBytes: 1_233, env: ENV0 }).reasons[0], "SOLANA_MTU_1232_EXCEEDED");
  assert.equal(planMultiLandSubmission({ leaderVerified: false, env: ENV0 }).accepted, false);
  assert.throws(() => planMultiLandSubmission({ env: { SOL_JITO_LIVE_ARMED: "1" } }), LiveArmViolationError);
});

// =============================================================================
// 5. Runner wiring: speed stack + leader tip controller + route cache + unsigned verifier
// =============================================================================

const KLEND = VERIFIED_LENDING_PROTOCOLS.klend.programId;
const ORCA = VERIFIED_CLMM_VENUES.orca_whirlpool.programId;
const RAYDIUM = VERIFIED_CLMM_VENUES.raydium_clmm.programId;
const u32 = (n) => {
  const b = Buffer.alloc(4);
  b.writeUInt32LE(Number(n));
  return b;
};
const u64 = (n) => {
  const b = Buffer.alloc(8);
  b.writeBigUInt64LE(BigInt(n));
  return b;
};

/** Minimal klend flash-loan v0 bundle (same shape as unsigned_tx_verifier.test.mjs). */
function klendBundle() {
  const PAYER = K("payer");
  const [WSOL_ATA, LST_ATA, RESERVE, RESERVE_SRC, FEE_RCV, POOL_A, POOL_B, MKT_AUTH, ALT_KEY] = [
    "wsol-ata", "lst-ata", "reserve", "reserve-src", "fee-rcv", "pool-a", "pool-b", "mkt-auth", "alt",
  ].map(K);
  const ALT_ADDRS = [0, 1, 2, 3, 4, 5].map((i) => K(`alt-${i}`));
  const TIP = JITO_MAINNET_TIP_ACCOUNTS[3];
  const BORROW = 5_000_000_000n;
  const staticKeys = [
    PAYER, WSOL_ATA, LST_ATA, RESERVE, RESERVE_SRC, FEE_RCV, POOL_A, POOL_B, TIP,
    COMPUTE_BUDGET_PROGRAM_ID, KLEND, MKT_AUTH, KAMINO_MAIN_MARKET, WSOL_MINT,
    SYSVAR_INSTRUCTIONS_ID, SPL_TOKEN_PROGRAM_ID, ORCA, RAYDIUM, SYSTEM_PROGRAM_ID,
  ];
  const lookup = { accountKey: ALT_KEY, writableIndexes: [0, 1, 2, 3], readonlyIndexes: [4, 5] };
  const all = [...staticKeys, ...[0, 1, 2, 3].map((i) => ALT_ADDRS[i]), ...[4, 5].map((i) => ALT_ADDRS[i])];
  const ixn = (p, accts, data) => ({ programIdIndex: all.indexOf(p), accountKeyIndexes: accts.map((a) => all.indexOf(a)), data: Buffer.from(data) });
  const klendAccounts = [PAYER, MKT_AUTH, KAMINO_MAIN_MARKET, RESERVE, WSOL_MINT, RESERVE_SRC, WSOL_ATA, FEE_RCV, KLEND, KLEND, SYSVAR_INSTRUCTIONS_ID, SPL_TOKEN_PROGRAM_ID];
  const message = {
    version: 0,
    header: { numRequiredSignatures: 1, numReadonlySignedAccounts: 0, numReadonlyUnsignedAccounts: 10 },
    staticAccountKeys: staticKeys,
    recentBlockhash: K("bh"),
    compiledInstructions: [
      ixn(COMPUTE_BUDGET_PROGRAM_ID, [], Buffer.concat([Buffer.from([2]), u32(400_000n)])),
      ixn(COMPUTE_BUDGET_PROGRAM_ID, [], Buffer.concat([Buffer.from([3]), u64(25_000n)])),
      ixn(KLEND, klendAccounts, Buffer.concat([DISCRIMINATORS.klendFlashBorrow, u64(BORROW)])),
      ixn(ORCA, [SPL_TOKEN_PROGRAM_ID, PAYER, POOL_A, WSOL_ATA, LST_ATA, ALT_ADDRS[0], ALT_ADDRS[1], ALT_ADDRS[2], ALT_ADDRS[4]], Buffer.alloc(130, 0x11)),
      ixn(RAYDIUM, [PAYER, POOL_B, LST_ATA, WSOL_ATA, ALT_ADDRS[2], ALT_ADDRS[3], ALT_ADDRS[5]], Buffer.alloc(130, 0x22)),
      ixn(KLEND, klendAccounts, Buffer.concat([DISCRIMINATORS.klendFlashRepay, u64(BORROW), Buffer.from([2])])),
      ixn(SYSTEM_PROGRAM_ID, [PAYER, TIP], Buffer.concat([u32(2), u64(25_000n)])),
    ],
    addressTableLookups: [lookup],
  };
  const plan = {
    planId: "speed-stack-test",
    flashProvider: "klend",
    payer: PAYER,
    tipAccount: TIP,
    tipAccountSeed: 3n,
    wsolAccounts: [WSOL_ATA],
    intermediateTokenAccounts: [LST_ATA],
    computeUnits: 400_000n,
    microLamportsPerCu: 25_000n,
    borrowLamports: BORROW,
    flashFeeLamports: computeKaminoFlashFeeLamports({ amountLamports: BORROW, flashLoanFeeSf: (1n << 60n) / 10_000n }),
    tipLamports: 25_000n,
    minProfitLamports: 100_000n,
    hops: [
      { venue: "orca_whirlpool", programId: ORCA },
      { venue: "raydium_clmm", programId: RAYDIUM },
    ],
  };
  return { unsignedTx: { message }, plan, lookupTables: [{ key: ALT_KEY, addresses: ALT_ADDRS }] };
}

async function warmStack(nowRef) {
  const rpc = fakeRpc();
  const stack = createSolJitoSpeedStack({
    env: ENV0,
    rpcClient: rpc,
    leaderReader: fakeLeaderReader(),
    jitoValidatorIdentities: [LEADER],
    nowFn: () => nowRef.now,
  });
  await stack.cache.refreshAll();
  return { stack, rpc };
}

test("speed-stack shadow bundle: zero hot-path RPC, leader-optimal tip, EV re-check, pre-sim invariants, multi-land plan", async () => {
  const nowRef = { now: 1_800_000_000_000 };
  const { stack, rpc } = await warmStack(nowRef);
  const before = { ...rpc.calls };
  const bundle = klendBundle();
  const res = evaluateSpeedStackShadowBundle({
    speedStack: stack,
    slot: 300_000_101n,
    slotElapsedMs: 40,
    grossProfitLamports: 2_000_000n,
    computeUnits: 400_000n,
    programs: [ORCA, RAYDIUM],
    ...bundle,
    nowMs: nowRef.now,
    env: ENV0,
  });
  assert.equal(res.accepted, true, JSON.stringify(res.reasons));
  assert.equal(res.hotPathRpcCalls, 0);
  assert.deepEqual(rpc.calls, before);
  assert.equal(res.leader.leaderPubkey, LEADER);
  assert.ok(res.leader.optimalTipLamports >= 1_000n);
  assert.equal(res.jitoEv.passed, true);
  assert.equal(res.jitoEv.netLamports, 2_000_000n - res.leader.optimalTipLamports - BigInt(res.leader.optimalCuPriceMicroLamports * 400_000n + 999_999n) / 1_000_000n - 5_000n);
  assert.equal(res.preSim.ok, true);
  assert.equal(res.zeroRevertBurnVerified, true);
  assert.equal(res.preSim.rpcCallsMade, 0);
  assert.deepEqual(res.landing.lands.map((l) => l.endpointId), ["JITO_BAM"]);
  assert.equal(res.broadcastsAttempted, 0);
  assert.equal(res.liveBroadcastCapable, false);

  // Non-Jito leader slot: refused by the controller, no atomic lane either
  const nonJito = evaluateSpeedStackShadowBundle({ speedStack: stack, slot: 300_000_103n, slotElapsedMs: 40, grossProfitLamports: 2_000_000n, nowMs: nowRef.now, env: ENV0 });
  assert.equal(nonJito.accepted, false);
  assert.ok(nonJito.reasons.includes("LEADER_TIP_NON_JITO_LEADER"));

  // Drift in the plan: unsigned verifier fails closed before any RPC
  const drift = klendBundle();
  drift.plan.hops = [{ venue: "drift_v2", programId: DRIFT_PROGRAM_ID }, ...drift.plan.hops];
  const driftRes = evaluateSpeedStackShadowBundle({ speedStack: stack, slot: 300_000_101n, slotElapsedMs: 40, grossProfitLamports: 2_000_000n, ...drift, nowMs: nowRef.now, env: ENV0 });
  assert.ok(driftRes.reasons.includes("PRE_SIM_BLOCKED_PROTOCOL_DRIFT"));

  // ALT tables must already be cached (no RTT on the hot path)
  const uncached = evaluateSpeedStackShadowBundle({ speedStack: stack, slot: 300_000_101n, slotElapsedMs: 40, grossProfitLamports: 2_000_000n, altPubkeys: [K("alt")], nowMs: nowRef.now, env: ENV0 });
  assert.ok(uncached.reasons.includes("ALT_TABLE_NOT_CACHED"));

  // Stale blockhash: fail closed
  nowRef.now += 6_000;
  const stale = evaluateSpeedStackShadowBundle({ speedStack: stack, slot: 300_000_101n, slotElapsedMs: 40, grossProfitLamports: 2_000_000n, nowMs: nowRef.now, env: ENV0 });
  assert.equal(stale.accepted, false);
  assert.ok(stale.reasons.includes("BLOCKHASH_STALE"));
  assert.throws(() => evaluateSpeedStackShadowBundle({ speedStack: stack, grossProfitLamports: 1n, env: { SOL_JITO_LIVE_ARMED: "1" } }), LiveArmViolationError);
});

test("speed-stack hop quotes: exact kernel memoised by dependency content, deterministic refusals skipped until content changes", async () => {
  const { stack } = await warmStack({ now: 1_800_000_000_000 });
  const deps = [{ address: K("pool"), owner: ORCA, dataSha256: sha("pool-v1"), slot: 1 }];
  const pool = { reserveIn: 10_000n, reserveOut: 10_000n, feeNum: 30n, feeDen: 10_000n };
  const first = quoteHopWithSpeedStack(stack, { hopId: "raydium:pool", kind: "cpmm", pool, amountIn: 1_000n, dependencies: deps });
  assert.equal(first.ok, true);
  assert.equal(first.cacheHit, false);
  assert.equal(first.quote.amountOut, 906n);
  const slotOnly = quoteHopWithSpeedStack(stack, { hopId: "raydium:pool", kind: "cpmm", pool, amountIn: 1_000n, dependencies: [{ ...deps[0], slot: 2 }] });
  assert.equal(slotOnly.cacheHit, true);

  const emptyPool = { ...pool, reserveIn: 0n };
  const refused = quoteHopWithSpeedStack(stack, { hopId: "empty:pool", kind: "cpmm", pool: emptyPool, amountIn: 1_000n, dependencies: deps });
  assert.equal(refused.ok, false);
  assert.match(refused.reason, /KERNEL_REFUSED/);
  const skipped = quoteHopWithSpeedStack(stack, { hopId: "empty:pool", kind: "cpmm", pool: emptyPool, amountIn: 1_000n, dependencies: deps });
  assert.equal(skipped.reason, "DETERMINISTIC_FAILURE_CACHED");
  const moved = quoteHopWithSpeedStack(stack, { hopId: "empty:pool", kind: "cpmm", pool, amountIn: 1_000n, dependencies: [{ ...deps[0], dataSha256: sha("pool-v2") }] });
  assert.equal(moved.ok, true);
  assert.equal(quoteHopWithSpeedStack(stack, { hopId: "x", kind: "orderbook", pool, amountIn: 1n }).reason, "UNSUPPORTED_HOP_KIND");
  const snap = stack.snapshot();
  assert.equal(snap.hopQuoteCache.hits, 1);
  assert.equal(snap.nativeKernels.source, "js");
});

test("runScanOnce reads its chain head from the warm background cache (zero RTT) and falls back to RPC when stale", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-speed-stack-scan-"));
  try {
    const nowRef = { now: 1_800_000_000_000 };
    const { stack, rpc } = await warmStack(nowRef);
    const config = loadRunnerConfig(ENV0, { stateDir: dir });
    const warm = await runScanOnce({ env: ENV0, config, rpcClient: rpc, speedStack: stack, obligations: [], lstOpportunities: [], nowFn: () => nowRef.now });
    assert.equal(warm.status.speedStack.chainHeadSource, "background_cache");
    assert.equal(warm.status.rpcHead.cached, true);
    assert.equal(rpc.calls.fetchChainHead, 0);
    assert.equal(warm.status.broadcastsAttempted, 0);

    nowRef.now += 10_000;
    const cold = await runScanOnce({ env: ENV0, config, rpcClient: rpc, speedStack: stack, obligations: [], lstOpportunities: [], nowFn: () => nowRef.now });
    assert.equal(cold.status.speedStack.chainHeadSource, "rpc");
    assert.equal(rpc.calls.fetchChainHead, 1);

    const plain = await runScanOnce({ env: ENV0, config, rpcClient: rpc, obligations: [], lstOpportunities: [], nowFn: () => nowRef.now });
    assert.equal("speedStack" in plain.status, false, "status shape unchanged without a speed stack");
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
test("blockhash is refused immediately after its last valid block height", async () => {
  const nowRef = { now: 1_800_000_000_000 };
  const { stack, rpc } = await warmStack(nowRef);
  rpc.state.blockHeight = 289_500_194n;
  await stack.cache.refreshBlockhash();
  assert.equal(stack.cache.getBlockhash().ok, true);
  rpc.state.blockHeight += 1n;
  await stack.cache.refreshBlockhash();
  assert.equal(stack.cache.getBlockhash().reason, "BLOCKHASH_EXPIRED");
});

test("hop quote keys bind amount, freshness and normalized state, and require complete evidence", () => {
  const stack = createSolJitoSpeedStack({ env: ENV0, rpcClient: fakeRpc() });
  const dependencies = [{ address: K("pool"), owner: ORCA, dataSha256: sha("pool") }];
  const pool = { reserveIn: 10_000n, reserveOut: 10_000n, feeNum: 30n, feeDen: 10_000n };
  const quote = (overrides) => quoteHopWithSpeedStack(stack, { hopId: "pool", kind: "cpmm", pool, amountIn: 1000n, dependencies, ...overrides });
  for (const dep of [[], [{ address: K("pool"), missing: true }]]) {
    assert.equal(quote({ dependencies: dep }).cacheHit, false);
    assert.equal(quote({ dependencies: dep }).cacheHit, false);
  }
  assert.equal(quote({}).cacheHit, false);
  assert.equal(quote({}).cacheHit, true);
  const changed = quote({ pool: { ...pool, reserveOut: 5_000n } });
  assert.equal(changed.cacheHit, false);
  assert.equal(changed.quote.amountOut, 453n);
  assert.equal(quote({ amountIn: 2000n }).cacheHit, false);
  assert.equal(quote({ freshnessState: "refreshed" }).cacheHit, false);

  assert.equal(quote({ pool: { ...pool, reserveIn: 0n } }).ok, false);
  assert.equal(quote({}).ok, true);
});

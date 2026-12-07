/**
 * Adversarial HTTP `Date` repros against the head-trust layer (W68 head plausibility, review r2 of fdffe8d8: Gemini
 * REQUEST_CHANGES). Each repro takes the evm_rpc module under test (`R`) so the same scenario can be replayed against
 * the frozen reference head (e45980b2) and against this change. In-process fixtures only: no network, no keys of value,
 * no real time.
 *
 * A `Date` header is untrusted input from a possibly hostile endpoint: these scenarios put a slow / forged-old /
 * forged-new / `ts - 15` / regressed-witness `Date` on a SECONDARY or BACKUP endpoint (never only on endpoint 0).
 */
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import * as F from "./attested_multicall_fixture.mjs";

const wire = (n) => `0x${BigInt(n).toString(16)}`;
const hashOf = (label) => `0x${crypto.createHash("sha256").update(String(label)).digest("hex")}`;
export const T0 = 1_800_000_000;
export const DUMMY_CALLS = Object.freeze([{ target: "0x1111111111111111111111111111111111111111", allowFailure: true, callData: "0x12345678" }]);

/** A clientFactory over `serveFn(url) -> { number, timestamp, httpDateS, tag } | { error }` (Multicall3 attested). */
export function simClientFactory(R, chainId, serveFn) {
  const MC = R.MULTICALL3_ADDRESS.toLowerCase();
  const servedByHash = new Map();
  return (url) => {
    const callMeta = async (method, params) => {
      if (method === "eth_chainId") return { result: wire(chainId), httpDateS: null };
      if (method === "eth_getBlockByNumber") {
        const s = serveFn(url);
        if (s.error) throw Object.assign(new Error(s.error), { transport: true });
        const hash = hashOf(`${chainId}-${s.tag}-${s.number}-${s.timestamp}`);
        const b = { number: wire(s.number), hash, parentHash: F.parentOf(hash), timestamp: wire(s.timestamp), baseFeePerGas: wire(25_000_000_000n) };
        servedByHash.set(hash, { s, b });
        return { result: b, httpDateS: s.httpDateS ?? null };
      }
      if (method === "eth_call") {
        const tag = params[1];
        const rec = tag && typeof tag === "object" ? servedByHash.get(tag.blockHash) : null;
        if (!rec) throw new Error("header not found");
        const tx = params[0];
        if (String(tx.to).toLowerCase() !== MC) return { result: `0x${"0".repeat(64)}`, httpDateS: null };
        return {
          result: F.answerBatch(tx.data, { chain: chainId, number: rec.s.number, parentHash: rec.b.parentHash }, (calls) => calls.map(() => ({ success: true, returnData: `0x${"0".repeat(64)}` }))),
          httpDateS: null,
        };
      }
      throw new Error(`unexpected method ${method}`);
    };
    return { call: async (m, p) => (await callMeta(m, p)).result, callMeta, redacted: url.replace(/\/K.*/, "/***") };
  };
}

const H1 = "https://mainnet.infura.io/v3/K1";
const H2 = "https://eth-mainnet.g.alchemy.com/v2/K2";
const M3 = "https://rpc.ankr.com/eth/K3";

/**
 * 1A: cold start, this PC's clock exact, two honest Date-sending providers and a BACKUP (idx 2) serving a low-numbered
 * fork 25 s behind real time with a `Date` 35 s behind. Returns how many of 20 cycles admitted the fork.
 */
export async function repro1A(R) {
  const w = { utc: T0, mono: 0 };
  const clientFactory = simClientFactory(R, 1, (url) => {
    const k = Math.floor((w.utc - T0) / 12);
    if (url === M3) return { number: 100 + k, timestamp: w.utc - 25, httpDateS: w.utc - 35, tag: `evil-${w.utc}` };
    return { number: 22_000_000 + k, timestamp: T0 + k * 12, httpDateS: w.utc, tag: `honest-${k}` };
  });
  const health = new Map();
  const mk = () => R.makeFailoverEvmRpc([H1, H2, M3], { expectedChainId: 1, clientFactory, health, retries: 0, now: () => w.utc * 1000, monotonicNow: () => w.mono });
  let forkAdmitted = 0;
  let honestAdmitted = 0;
  for (let cycle = 0; cycle < 20; cycle++) {
    const s = await R.openScan(mk(), { expectedChainId: 1, maxHeadAgeS: 30 });
    if (!s.staleReason) {
      await s.multicall3(DUMMY_CALLS);
      if (Number(s.block.number) < 22_000_000) forkAdmitted++;
      else honestAdmitted++;
    }
    w.utc += 3;
    w.mono += 3000;
  }
  return { forkAdmitted, honestAdmitted };
}

/** 1C: this PC 8 s slow; the backup's forged `Date` sits within FUTURE_SKEW_S of the wall clock (|Date - wall| = 8). */
export async function repro1C(R) {
  const clientFactory = simClientFactory(R, 1, (url) =>
    url === M3 ? { number: 100, timestamp: T0 - 16, httpDateS: T0 - 16, tag: "evil-100" } : { number: 22_000_000, timestamp: T0, httpDateS: T0, tag: "honest" },
  );
  const rpc = R.makeFailoverEvmRpc([H1, M3], { expectedChainId: 1, clientFactory, health: new Map(), retries: 0, now: () => (T0 - 8) * 1000, monotonicNow: () => 0 });
  const s = await R.openScan(rpc, { expectedChainId: 1, maxHeadAgeS: 30 });
  return { block: Number(s.block.number), staleReason: s.staleReason, forkAdmitted: !s.staleReason && Number(s.block.number) < 22_000_000 };
}

/**
 * 1D: a warm keeper on [M (primary), H]; M turns hostile (low-numbered fork, forged-old `Date`) while H stays honest.
 * Counts the honest-but-refused cycles over 45 cycles (3 s each: past the 120 s deadman), then replays a cold start
 * (the deadman restart forgets the evidence) and reports what it admits.
 */
export async function repro1D(R) {
  const M = "https://rpc.ankr.com/eth/K1";
  const H = "https://mainnet.infura.io/v3/K2";
  let attack = false;
  const w = { utc: T0, mono: 0 };
  const clientFactory = simClientFactory(R, 1, (url) => {
    const k = Math.floor((w.utc - T0) / 12);
    if (attack && url === M) return { number: 100, timestamp: w.utc - 25, httpDateS: w.utc - 35, tag: `evil-${w.utc}` };
    return { number: 22_000_000 + k, timestamp: T0 + k * 12, httpDateS: w.utc, tag: `h-${k}` };
  });
  const health = new Map();
  const mk = (h) => R.makeFailoverEvmRpc([M, H], { expectedChainId: 1, clientFactory, health: h, retries: 0, now: () => w.utc * 1000, monotonicNow: () => w.mono });
  for (let i = 0; i < 2; i++) {
    const s = await R.openScan(mk(health), { expectedChainId: 1 });
    if (!s.staleReason) await s.multicall3(DUMMY_CALLS);
    w.utc += 12;
    w.mono += 12_000;
  }
  attack = true;
  let refused = 0;
  let anchorBlocked = 0;
  let forkAdmitted = 0;
  for (let i = 0; i < 45; i++) {
    w.utc += 3;
    w.mono += 3000;
    const s = await R.openScan(mk(health), { expectedChainId: 1 });
    if (s.staleReason) refused++;
    else {
      await s.multicall3(DUMMY_CALLS);
      if (Number(s.block.number) < 22_000_000) forkAdmitted++;
    }
    if (s.anchorBlocked) anchorBlocked++;
  }
  const s = await R.openScan(mk(new Map()), { expectedChainId: 1 });
  return { refused, anchorBlocked, forkAdmitted, afterRestart: { block: Number(s.block.number), staleReason: s.staleReason, forkAdmitted: !s.staleReason && Number(s.block.number) < 22_000_000 } };
}

/**
 * 2A: Base, this PC 20 s slow, Date-less primary A; honest slow-clock heads become evidence; then A sticks at a head
 * that is 36 s (then 48 s) old while a SECONDARY W, 4 blocks regressed, sends a `Date` equal to the (slow) wall clock.
 */
export async function repro2A(R) {
  const A = "https://rpc.ankr.com/base/K1";
  const W = "https://mainnet.base.org/K2";
  const w = { utc: T0, skewS: -20, mono: 0 };
  let phase = "honest";
  const clientFactory = simClientFactory(R, 8453, (url) => {
    if (phase === "honest") {
      const k = Math.floor((w.utc - T0) / 2);
      return { number: 30_000_000 + k, timestamp: T0 + k * 2, httpDateS: null, tag: `h-${k}` };
    }
    if (url === A) return { number: 30_000_012, timestamp: T0 + 24, httpDateS: null, tag: "stuck-A" };
    if (phase === "withW") return { number: 30_000_008, timestamp: T0 + 16, httpDateS: w.utc + w.skewS, tag: "regressed-W" };
    return { error: "HTTP 503" };
  });
  const health = new Map();
  const mk = () => R.makeFailoverEvmRpc([A, W], { expectedChainId: 8453, clientFactory, health, retries: 0, now: () => (w.utc + w.skewS) * 1000, monotonicNow: () => w.mono });
  for (const dt of [0, 12, 24]) {
    w.utc = T0 + dt;
    w.mono = dt * 1000;
    const s = await R.openScan(mk(), { expectedChainId: 8453, maxHeadAgeS: 30 });
    if (!s.staleReason) await s.multicall3(DUMMY_CALLS);
  }
  phase = "withW";
  w.utc = T0 + 60;
  w.mono = 60_000;
  const s60 = await R.openScan(mk(), { expectedChainId: 8453, maxHeadAgeS: 30 });
  if (!s60.staleReason) await s60.multicall3(DUMMY_CALLS);
  phase = "wDead";
  w.utc = T0 + 72;
  w.mono = 72_000;
  const s72 = await R.openScan(mk(), { expectedChainId: 8453, maxHeadAgeS: 30 });
  return { age36: s60.staleReason, age48: s72.staleReason };
}

/**
 * 2B: Ethereum, this PC 16 s slow: a Date-less cold-start fork 20 s ahead (provisional), then two missed slots: the
 * honest head is 28 s old and a SECONDARY sends `Date = ts - 15`; 14 s later the same head (42 s old) comes back with
 * no `Date` at all.
 */
export async function repro2B(R) {
  const A = "https://rpc.ankr.com/eth/K1";
  const H = "https://mainnet.infura.io/v3/K2";
  const w = { utc: T0, skewS: -16, mono: 0 };
  let step = 0;
  const clientFactory = simClientFactory(R, 1, (url) => {
    if (step === 0) return url === A ? { number: 22_000_002, timestamp: T0 + 20, httpDateS: null, tag: "cold-fork" } : { error: "HTTP 503" };
    if (step === 1) return { number: 22_000_000, timestamp: T0, httpDateS: url === H ? T0 - 15 : null, tag: "h0" };
    return { number: 22_000_000, timestamp: T0, httpDateS: null, tag: "h0" };
  });
  const health = new Map();
  const mk = () => R.makeFailoverEvmRpc([A, H], { expectedChainId: 1, clientFactory, health, retries: 0, now: () => (w.utc + w.skewS) * 1000, monotonicNow: () => w.mono });
  await R.openScan(mk(), { expectedChainId: 1, maxHeadAgeS: 30 });
  step = 1;
  w.utc = T0 + 28;
  w.mono = 28_000;
  const s1 = await R.openScan(mk(), { expectedChainId: 1, maxHeadAgeS: 30 });
  if (!s1.staleReason) await s1.multicall3(DUMMY_CALLS);
  const ev = health.get(R.headEvidenceKey(1));
  step = 2;
  w.utc = T0 + 42;
  w.mono = 42_000;
  const s2 = await R.openScan(mk(), { expectedChainId: 1, maxHeadAgeS: 30 });
  // anchor offset vs a head of age 0 at the time of step 1 (negative: the anchor sits behind real time)
  return { step1: s1.staleReason, anchorBehindRealS: Number.isFinite(ev?.anchorOffsetS) ? ev.anchorOffsetS - (T0 + 28 - 28) : null, step2: s2.staleReason };
}

/**
 * 2C: a scan refused by the caller's clock (keeper_runner passes `nowS` read before openScan; `ask()` crossed into a
 * later second, here 16 s apart) still gets its slow-clock attestation; that refused head must never apply the
 * disputes its open computed. Setup: a Date-less cold-start fork 30 s ahead (provisional P), then an honest head whose
 * own current `Date` would dispute P - opened with a caller clock that refuses it as FUTURE_BLOCK_TIMESTAMP.
 * Returns whether P survived the refused scan.
 */
export async function repro2C(R) {
  const A = "https://rpc.ankr.com/eth/K1";
  const w = { utc: T0, mono: 0 };
  let step = 0;
  const clientFactory = simClientFactory(R, 1, () =>
    step === 0 ? { number: 22_000_003, timestamp: T0 + 30, httpDateS: null, tag: "cold-fork" } : { number: 22_000_001, timestamp: T0 + 12, httpDateS: T0 + 12, tag: "h1" },
  );
  const health = new Map();
  const mk = () => R.makeFailoverEvmRpc([A], { expectedChainId: 1, clientFactory, health, retries: 0, now: () => w.utc * 1000, monotonicNow: () => w.mono });
  const s0 = await R.openScan(mk(), { expectedChainId: 1, maxHeadAgeS: 30 });
  step = 1;
  w.utc = T0 + 12;
  w.mono = 12_000;
  const before = health.get(R.headEvidenceKey(1));
  const floorBefore = before?.maxNumber ?? null;
  const anchorBefore = before?.anchorOffsetS ?? null;
  // the caller's clock was read 16 s earlier than the client's (FUTURE_BLOCK_TIMESTAMP by the caller only)
  const s1 = await R.openScan(mk(), { expectedChainId: 1, maxHeadAgeS: 30, nowS: T0 - 4 });
  const after = health.get(R.headEvidenceKey(1));
  return {
    s0: s0.staleReason,
    s1: s1.staleReason,
    floorBefore: floorBefore === null ? null : Number(floorBefore),
    floorAfter: after?.maxNumber == null ? null : Number(after.maxNumber),
    anchorKept: anchorBefore !== null && after?.anchorOffsetS >= anchorBefore,
  };
}

/**
 * minBlockTimeS override probe: Base, this PC 20 s slow; a fresh slow-clock head from H, then H fails and two backups
 * both serve the same chain 10 blocks (20 s) behind. A 12 s override (larger than Base's 2 s) makes the honest pair
 * look like two chains.
 */
export async function reproMinBlockTimeOverride(R, minBlockTimeS) {
  const H = "https://mainnet.base.org/K1";
  const L1 = "https://rpc.ankr.com/base/K2";
  const L2 = "https://base.llamarpc.com/K3";
  const w = { utc: T0, skewS: -20, mono: 0 };
  let cycle = 0;
  const clientFactory = simClientFactory(R, 8453, (url) => {
    if (cycle === 0) return url === H ? { number: 30_000_010, timestamp: T0, httpDateS: null, tag: "fresh" } : { error: "HTTP 503" };
    if (url === H) return { error: "HTTP 503" };
    return { number: 30_000_000, timestamp: T0 - 20, httpDateS: null, tag: "lag-10" };
  });
  const health = new Map();
  let mk;
  try {
    mk = () => R.makeFailoverEvmRpc([H, L1, L2], { expectedChainId: 8453, clientFactory, health, retries: 0, now: () => (w.utc + w.skewS) * 1000, monotonicNow: () => w.mono, ...(minBlockTimeS != null ? { minBlockTimeS } : {}) });
    mk();
  } catch (err) {
    return { rejected: true, error: String(err?.message ?? err) };
  }
  await R.openScan(mk(), { expectedChainId: 8453 });
  cycle = 1;
  w.utc = T0 + 5;
  w.mono = 5000;
  const s1 = await R.openScan(mk(), { expectedChainId: 8453 });
  return { rejected: false, block: Number(s1.block.number), staleReason: s1.staleReason, lagAdmitted: !s1.staleReason };
}

/**
 * 1B: an ARMED keeper cycle. Scan RPCs [H1 (primary), M (backup)], signer RPCs [H1, H2] (both honest). On the honest
 * chain PegKeeper pays 5 LP-WAD at ETH = $3,000 (net loss after ~$18 of gas); the backup serves a same-number fork 25 s
 * behind real time with a `Date` 35 s behind and ETH = $200, which makes the reward look like more than the gas.
 * Returns the bundles sent to the relay (must be 0: the honest-chain plan is a loser).
 */
export async function repro1B({ R, KR, PK, S }) {
  const RELAY = "https://relay.flashbots.net";
  const FEED = "0x5f4ec3df9cbd43714fe2740f5e3616155c5b8419";
  const POOL = { id: "pk0", address: "0x1111111111111111111111111111111111111111", lpTokenAddress: "0x2222222222222222222222222222222222222222" };
  const MC = R.MULTICALL3_ADDRESS.toLowerCase();
  const wPad = (n) => R.padUint256(BigInt(n));
  const okWord = (v) => ({ success: true, returnData: `0x${wPad(v)}` });
  const httpDate = (s) => new Date(s * 1000).toUTCString();
  const reply = (body, payload, date) => {
    const headers = new Headers({ "Content-Type": "application/json" });
    if (date) headers.set("Date", date);
    return { ok: true, status: 200, headers, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, ...payload }) };
  };
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-khp-1b-"));
  const keyFile = path.join(dir, "op.key");
  const authFile = path.join(dir, "auth.key");
  fs.writeFileSync(keyFile, `0x${"11".repeat(32)}\n`, { mode: 0o600 });
  fs.writeFileSync(authFile, `0x${"22".repeat(32)}\n`, { mode: 0o600 });
  const bundles = [];
  const honestHash = hashOf("honest-22m");
  const forkHash = hashOf("evil-22m");
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    if (url === RELAY) {
      bundles.push(body.params?.[0]?.blockNumber ?? null);
      return reply(body, { result: { bundleHash: hashOf("bundle") } }, httpDate(T0));
    }
    const node =
      url === M3
        ? { number: 22_000_000, hash: forkHash, timestamp: T0 - 25, date: httpDate(T0 - 35), ethUsd: 200n }
        : { number: 22_000_000, hash: honestHash, timestamp: T0, date: httpDate(T0), ethUsd: 3000n };
    const pegReward = 5n * R.WAD;
    const parentHash = F.parentOf(node.hash);
    switch (body.method) {
      case "eth_chainId": return reply(body, { result: "0x1" }, node.date);
      case "eth_getBlockByNumber": return reply(body, { result: { number: wire(node.number), hash: node.hash, parentHash, timestamp: wire(node.timestamp), baseFeePerGas: wire(25n * R.GWEI) } }, node.date);
      case "eth_getBalance": return reply(body, { result: wire(R.WAD) }, node.date);
      case "eth_getTransactionCount": return reply(body, { result: "0x0" }, node.date);
      case "eth_getTransactionReceipt": return reply(body, { result: null }, node.date);
      case "eth_estimateGas": return reply(body, { result: wire(230_000) }, node.date);
      case "eth_call": {
        const tag = body.params[1];
        if (tag && typeof tag === "object" && tag.blockHash !== node.hash) return reply(body, { error: { code: -32000, message: "header not found" } }, node.date);
        const tx = body.params[0];
        if (String(tx.to).toLowerCase() === MC) {
          return reply(body, {
            result: F.answerBatch(tx.data, { chain: 1, number: node.number, parentHash }, (calls) =>
              calls.map((c) => {
                if (c.target.toLowerCase() === FEED) {
                  return c.callData === "0x313ce567" ? okWord(8) : { success: true, returnData: `0x${[100, node.ethUsd * 10n ** 8n, node.timestamp - 5, node.timestamp - 5, 100].map(wPad).join("")}` };
                }
                if (c.callData === PK.PEG_KEEPER_SELECTORS.estimateCallerProfit) return okWord(pegReward);
                if (c.callData === PK.PEG_KEEPER_SELECTORS.lastChange) return okWord(node.timestamp - 5000);
                if (c.callData === PK.PEG_KEEPER_SELECTORS.actionDelay) return okWord(900);
                return okWord(10n ** 24n);
              }),
            ),
          }, node.date);
        }
        return reply(body, { result: `0x${wPad(pegReward)}` }, node.date);
      }
      default: throw new Error(`unexpected ${body.method}`);
    }
  };
  const realFetch = globalThis.fetch;
  globalThis.fetch = fetchImpl;
  R.resetFailoverHealth();
  try {
    const env = {
      KEEPER_LIVE_ARMED: "1",
      KEEPER_PRIVATE_KEY_FILE: keyFile,
      KEEPER_RELAY_AUTH_KEY_FILE: authFile,
      KEEPER_ETH_RPC_URLS: `${H1},${M3}`,
      KEEPER_LIVE_RPC_URLS_1: `${H1},${H2}`,
      KEEPER_RELAYS_1: `fb=${RELAY}`,
      KEEPER_ENABLE_SKY: "0",
      KEEPER_ENABLE_AVANTIS: "0",
      KEEPER_ETH_USD_FEED: FEED,
      KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify([POOL]),
      KEEPER_STATE_DIR: path.join(dir, "state"),
    };
    const arming = S.resolveLiveArming(env, KR.keeperDynamicBidSpec(env));
    const config = KR.loadRunnerConfig(S.scanPlaneEnv(env, "KEEPER_LIVE_ARMED"), { stateDir: path.join(dir, "state") });
    config.o1LatencyDir = null;
    const breaker = { check: () => ({ ok: true, halted: false }), recordRevert: () => {}, recordSuccess: () => {} };
    const live = await KR.openKeeperLive({ env, config, armedConfig: arming.config, breaker, deps: { now: () => T0 * 1000, live: { fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } } });
    try {
      const ethRpc = R.makeFailoverEvmRpc([H1, M3], { expectedChainId: 1, fetchImpl, health: new Map(), retries: 0, now: () => T0 * 1000, monotonicNow: () => 0 });
      const res = await KR.runKeeperCycle({ config, breaker, now: () => T0 * 1000, live, ethRpc });
      const price = res.ethUsdOracle?.ethereum?.priceUsdWad;
      return {
        ethUsdRead: price ? (BigInt(price) / R.WAD).toString() : null,
        scanBlockHash: res.ethUsdOracle?.ethereum?.blockHash === forkHash ? "fork" : res.ethUsdOracle?.ethereum?.blockHash ? "honest" : null,
        broadcast: res.liveExecution?.broadcast ?? null,
        bundlesSent: bundles.length,
      };
    } finally {
      live.close();
    }
  } finally {
    globalThis.fetch = realFetch;
    R.resetFailoverHealth();
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

/**
 * W68 keepers_evm engineering pass (Lane B) - regression tests for:
 *   1. makeFailoverEvmRpc: a dead primary is not rediscovered (and its retries / timeouts paid) by every per-cycle client;
 *      the next endpoint is the retry, health is remembered across clients, the primary is re-probed off the hot path.
 *   2. Scanner round trips: the chain-id check, the head block and the state multicall leave together, and every
 *      candidate's eth_call + eth_estimateGas (plus the Avantis L1 data fee read) leave together, in bounded parallel.
 *      No check is dropped: a wrong chain still fails the scan with CHAIN_ID_MISMATCH and returns nothing.
 *   3. createKeeperBreaker: a HALT file that cannot be probed (any stat error but ENOENT) counts as present.
 * Pure node:test, no network, no keys.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import {
  GWEI,
  WAD,
  allInOrder,
  createKeeperBreaker,
  makeFailoverEvmRpc,
  mapLimit,
  padUint256,
  parseDecimalToBigInt,
  simulateCallAndGas,
} from "../../evm_rpc.mjs";
import { PEG_KEEPER_SELECTORS, scanPegKeepersV2 } from "../../pegkeeper_v2.mjs";
import { SKY_SELECTORS, scanSkyBarkRedo } from "../../sky_bark_redo.mjs";
import { AVANTIS_SELECTORS, BASE_GAS_PRICE_ORACLE, scanAvantisBase } from "../../avantis_base_keeper.mjs";

const NOW_S = 1_800_000_000;
const KEEPER = "0x9999999999999999999999999999999999999999";
const w = (n) => padUint256(BigInt(n));
const tick = () => new Promise((resolve) => setImmediate(resolve));

// ---------------------------------------------------------------------------------------------------------------
// 1. Failover
// ---------------------------------------------------------------------------------------------------------------
const DEAD = "https://primary.example.invalid/SECRET_A";
const GOOD = "https://backup.example.invalid/SECRET_B";

/** fetch mock: `dead()` decides per request whether the primary throws; every request is logged as [host, method]. */
function failoverFetch({ dead = () => true, backupDead = () => false } = {}) {
  const log = [];
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    const host = url === DEAD ? "primary" : "backup";
    log.push([host, body.method]);
    if (host === "primary" ? dead(body, log) : backupDead(body, log)) throw new Error(`ECONNREFUSED ${url}`);
    return { status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result: body.method === "eth_chainId" ? "0x1" : "0x64" }) };
  };
  return { fetchImpl, log, hits: (host, method = null) => log.filter(([h, m]) => h === host && (method === null || m === method)).length };
}

test("failover: a dead primary costs one attempt once, not four attempts and three backoff sleeps every cycle", async () => {
  const net = failoverFetch();
  const health = new Map();
  const sleeps = [];
  const realSetTimeout = globalThis.setTimeout;
  globalThis.setTimeout = (fn, ms, ...rest) => {
    if (ms > 0) sleeps.push(ms);
    return realSetTimeout(fn, 0, ...rest);
  };
  try {
    // keeper_runner builds a fresh failover client per cycle (main passes ethRpc: null): three cycles, three clients
    const perCycle = [];
    for (let cycle = 0; cycle < 3; cycle++) {
      const before = net.hits("primary");
      const rpc = makeFailoverEvmRpc([DEAD, GOOD], { fetchImpl: net.fetchImpl, health });
      assert.equal(await rpc.eth_blockNumber(), 100n);
      assert.equal(await rpc.eth_chainId(), 1n);
      assert.equal(rpc.activeIndex(), 1);
      perCycle.push(net.hits("primary") - before);
    }
    assert.deepEqual(perCycle, [1, 0, 0], "one attempt on the dead primary in cycle 1, none afterwards");
    assert.deepEqual(sleeps, [], "no retry backoff is slept on a dead endpoint while a healthy one answers");
  } finally {
    globalThis.setTimeout = realSetTimeout;
  }
});

test("failover: a demoted primary is re-probed off the hot path with eth_chainId, never with a live read", async () => {
  let primaryDead = true;
  const net = failoverFetch({ dead: () => primaryDead });
  const health = new Map();
  const switches = [];
  let clock = 1_000_000;
  const mk = () => makeFailoverEvmRpc([DEAD, GOOD], { fetchImpl: net.fetchImpl, health, now: () => clock, primaryRetryMs: 60_000, onSwitch: (s) => switches.push(s) });

  assert.equal(await mk().eth_blockNumber(), 100n);
  assert.equal(net.hits("primary", "eth_blockNumber"), 1);

  // probe due, primary still dead: the live read goes straight to the backup; only eth_chainId touches the primary
  clock += 60_000;
  const r2 = mk();
  assert.equal(await r2.eth_blockNumber(), 100n);
  await tick();
  assert.equal(net.hits("primary", "eth_blockNumber"), 1, "no live read was routed to the demoted primary");
  assert.equal(net.hits("primary", "eth_chainId"), 1, "one background probe");
  assert.equal(r2.activeIndex(), 1);

  // not due again yet: no further probe
  clock += 1_000;
  await mk().eth_blockNumber();
  await tick();
  assert.equal(net.hits("primary", "eth_chainId"), 1);

  // primary back: the next due probe promotes it for the following call
  primaryDead = false;
  clock += 60_000;
  const r3 = mk();
  await r3.eth_blockNumber();
  await tick();
  assert.equal(net.hits("primary", "eth_chainId"), 2);
  assert.equal(r3.activeIndex(), 0);
  assert.equal(switches.at(-1).reason, "primary_recovered");
  assert.ok(!JSON.stringify(switches).includes("SECRET"), "switch events stay redacted");
  const before = net.hits("backup");
  assert.equal(await mk().eth_blockNumber(), 100n);
  assert.equal(net.hits("backup"), before, "served by the recovered primary");
});

test("failover: when every endpoint fails its single attempt, the full retry policy still gets the answer", async () => {
  const seen = { primary: 0, backup: 0 };
  const net = failoverFetch({ dead: () => ++seen.primary <= 2, backupDead: () => ++seen.backup <= 1 });
  const rpc = makeFailoverEvmRpc([DEAD, GOOD], { fetchImpl: net.fetchImpl, health: new Map(), retryBaseMs: 1 });
  assert.equal(await rpc.eth_blockNumber(), 100n);
  assert.deepEqual(net.log.map(([h]) => h), ["primary", "backup", "primary", "primary"], "pass 1: one each; pass 2: primary with retries");
  assert.equal(rpc.activeIndex(), 0);
});

test("failover: a JSON-RPC error never demotes an endpoint, and a single endpoint keeps its own retries", async () => {
  const health = new Map();
  const revert = async (_url, init) => ({ status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: JSON.parse(init.body).id, error: { code: 3, message: "execution reverted", data: "0x" } }) });
  const a = makeFailoverEvmRpc([DEAD, GOOD], { fetchImpl: revert, health });
  await assert.rejects(() => a.eth_call({ to: KEEPER, data: "0xa2e62045" }), /reverted/);
  assert.equal(makeFailoverEvmRpc([DEAD, GOOD], { fetchImpl: revert, health }).activeIndex(), 0, "the primary is still the active endpoint");

  let attempts = 0;
  const single = makeFailoverEvmRpc([GOOD], {
    health: new Map(), retries: 1, retryBaseMs: 1,
    fetchImpl: async (_url, init) => {
      attempts += 1;
      if (attempts === 1) throw new Error("ECONNRESET");
      return { status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: JSON.parse(init.body).id, result: "0x64" }) };
    },
  });
  assert.equal(await single.eth_blockNumber(), 100n);
  assert.equal(attempts, 2);
});

// ---------------------------------------------------------------------------------------------------------------
// 2. Scanner round trips
// ---------------------------------------------------------------------------------------------------------------
/**
 * A scanner rpc whose every call takes one event-loop turn. `waves` counts sequential round trips: a call that starts
 * while nothing is in flight opens a new one; calls issued together share it.
 */
function waveRpc(handlers, { chainId = 1n } = {}) {
  const log = { waves: 0, inflight: 0, calls: [] };
  const wrap = (name, fn) => async (...args) => {
    log.calls.push(name);
    if (log.inflight === 0) log.waves += 1;
    log.inflight += 1;
    try {
      await tick();
      return await fn(...args);
    } finally {
      log.inflight -= 1;
    }
  };
  const base = {
    verifyChainId: async (expected) => {
      if (BigInt(expected) !== chainId) throw new Error(`CHAIN_ID_MISMATCH: expected ${expected}, got ${chainId}`);
      return chainId;
    },
    eth_getBlockByNumber: async () => ({ number: 20_000_000n, timestamp: BigInt(NOW_S), baseFeePerGas: 10n * GWEI, gasLimit: 30_000_000n }),
    eth_gasPrice: async () => 10n * GWEI,
    eth_estimateGas: async () => 200_000n,
    ...handlers,
  };
  const rpc = { log, redacted: "mock://rpc" };
  for (const [k, v] of Object.entries(base)) rpc[k] = wrap(k, v);
  return rpc;
}

const POOLS = ["0x1111111111111111111111111111111111111111", "0x2222222222222222222222222222222222222222", "0x3333333333333333333333333333333333333333"]
  .map((address, i) => ({ id: `pk${i}`, address }));
const pegMulticall = (profitOf) => async (calls) => calls.map((c) => ({
  success: true,
  returnData: `0x${w(c.callData === PEG_KEEPER_SELECTORS.estimateCallerProfit ? profitOf(c.target) : c.callData === PEG_KEEPER_SELECTORS.lastChange ? NOW_S - 5_000 : c.callData === PEG_KEEPER_SELECTORS.actionDelay ? 900 : 10n ** 24n)}`,
}));
const scanPeg = (rpc, extra = {}) => scanPegKeepersV2({ rpc, pools: POOLS, ethPriceUsdWad: 3_000n * WAD, keeperAddress: KEEPER, nowS: () => NOW_S, ...extra });

test("PegKeeper scan: chain check + head block + state multicall share one round trip (was three)", async () => {
  const rpc = waveRpc({ multicall3: pegMulticall(() => 0n), eth_call: async () => `0x${w(0)}` });
  const res = await scanPeg(rpc);
  assert.equal(res.scanned, 3);
  assert.equal(res.ready, 0);
  assert.deepEqual([...rpc.log.calls].sort(), ["eth_getBlockByNumber", "multicall3", "verifyChainId"]);
  assert.equal(rpc.log.waves, 1);
});

test("PegKeeper scan: every ready pool simulates in the same round trip, results keep pool order (was 3 + 2 per pool)", async () => {
  const profit = { [POOLS[0].address]: 50n * WAD, [POOLS[1].address]: 0n, [POOLS[2].address]: 70n * WAD };
  const rpc = waveRpc({ multicall3: pegMulticall((t) => profit[t]), eth_call: async (tx) => `0x${w(profit[tx.to])}` });
  const res = await scanPeg(rpc);
  assert.deepEqual(res.opportunities.map((o) => [o.poolId, o.action]), [["pk0", "SIMULATED_READY"], ["pk1", "SKIP"], ["pk2", "SIMULATED_READY"]]);
  assert.equal(res.opportunities[2].simReturnedProfitRaw, (70n * WAD).toString());
  assert.equal(rpc.log.calls.filter((c) => c === "eth_call").length, 2);
  assert.equal(rpc.log.calls.filter((c) => c === "eth_estimateGas").length, 2);
  assert.equal(rpc.log.waves, 2);
});

test("PegKeeper scan: a wrong chain still fails with CHAIN_ID_MISMATCH and returns nothing, whatever raced it", async () => {
  // the multicall on the wrong chain answers garbage first; the chain verdict must still be the error reported
  const rpc = waveRpc({ multicall3: async () => { throw new Error("MULTICALL3_LENGTH_MISMATCH: wrong chain garbage"); }, eth_call: async () => "0x" }, { chainId: 8453n });
  await assert.rejects(() => scanPeg(rpc), /CHAIN_ID_MISMATCH/);
  assert.equal(rpc.log.calls.includes("eth_call"), false, "no candidate was simulated");
});

test("PegKeeper scan: a failed simulation reports the eth_call revert, not whichever error arrived first", async () => {
  const revert = Object.assign(new Error("execution reverted"), { data: `0x08c379a0${w(32)}${w(4)}${Buffer.from("peg!").toString("hex").padEnd(64, "0")}` });
  const rpc = waveRpc({
    multicall3: pegMulticall(() => 50n * WAD),
    eth_estimateGas: async () => { throw new Error("gas estimation failed first"); },
    eth_call: async () => { await tick(); throw revert; },
  });
  const res = await scanPeg(rpc, { pools: POOLS.slice(0, 1) });
  assert.equal(res.ready, 0);
  assert.equal(res.opportunities[0].skipReason, "SIMULATION_FAILED: Error(peg!)");
});

const DOG = "0xd0d0d0d0d0d0d0d0d0d0d0d0d0d0d0d0d0d0d0d0";
const VAT = "0x7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a";
const CLIP = "0xc1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1";
const ok = (hex) => ({ success: true, returnData: `0x${hex}` });
function skyAnswer(c) {
  const sel = c.callData.slice(0, 10);
  if (c.target === DOG && sel === SKY_SELECTORS.dogHole) return ok(w(10n ** 53n));
  if (c.target === DOG && sel === SKY_SELECTORS.dogDirt) return ok(w(0));
  if (c.target === DOG && sel === SKY_SELECTORS.dogIlks) return ok(w(BigInt(CLIP)) + w(113n * 10n ** 16n) + w(10n ** 52n) + w(0));
  if (c.target === VAT && sel === SKY_SELECTORS.vatIlks) return ok(w(0) + w(10n ** 27n) + w(1_000n * 10n ** 27n) + w(0) + w(10n ** 48n));
  if (c.target === VAT && sel === SKY_SELECTORS.vatUrns) return ok(w(10n * WAD) + w(20_000n * WAD)); // 10 ETH x $1,000 < $20,000 debt
  if (sel === SKY_SELECTORS.clipperTip) return ok(w(300n * 10n ** 45n));
  if (sel === SKY_SELECTORS.clipperChip) return ok(w(10n ** 15n));
  if (sel === SKY_SELECTORS.clipperTail) return ok(w(8_400));
  if (sel === SKY_SELECTORS.clipperCusp) return ok(w(4n * 10n ** 26n));
  if (sel === SKY_SELECTORS.clipperChost) return ok(w(0));
  if (sel === SKY_SELECTORS.clipperIlk) return ok(Buffer.from("ETH-A").toString("hex").padEnd(64, "0"));
  if (sel === SKY_SELECTORS.clipperSales) return ok(w(0) + w(50_000n * 10n ** 45n) + w(10n * WAD) + w(BigInt(DOG)) + w(NOW_S - 9_000) + w(3_000n * 10n ** 27n));
  if (sel === SKY_SELECTORS.clipperStatus) return ok(w(1) + w(2_900n * 10n ** 27n) + w(10n * WAD) + w(50_000n * 10n ** 45n));
  return { success: false, returnData: "0x" };
}

test("Sky scan: 3 barks + 3 redos in 5 round trips (was 17), opportunities stay in vault-then-auction order", async () => {
  const rpc = waveRpc({ multicall3: async (calls) => calls.map(skyAnswer), eth_call: async () => `0x${w(7)}` });
  const vaults = ["a", "b", "c"].map((d) => ({ ilk: "ETH-A", urn: `0x${d.repeat(40)}` }));
  const auctions = [1, 2, 3].map((auctionId) => ({ ilk: "ETH-A", clipper: CLIP, auctionId }));
  const res = await scanSkyBarkRedo({ rpc, dogAddress: DOG, vatAddress: VAT, keeperAddress: KEEPER, vaults, auctions, ethPriceUsdWad: 3_000n * WAD });
  assert.equal(res.ready, 6);
  assert.deepEqual(res.opportunities.map((o) => o.urn ?? o.auctionId), [...vaults.map((v) => v.urn), "1", "2", "3"]);
  assert.ok(res.opportunities.every((o) => o.action === "SIMULATED_READY" && o.simulated === true));
  assert.equal(res.opportunities[0].simAuctionId, "7");
  assert.equal(res.blockNumber, "20000000");
  // [chain + block + vault multicall] [clipper tip/chip] [3 bark sims] [auction multicall] [3 redo sims]
  assert.equal(rpc.log.waves, 5);
  assert.equal(rpc.log.calls.filter((c) => c === "eth_call").length, 6);
});

test("Sky scan: a wrong chain fails closed with CHAIN_ID_MISMATCH before any candidate is evaluated", async () => {
  const rpc = waveRpc({ multicall3: async (calls) => calls.map(skyAnswer), eth_call: async () => "0x" }, { chainId: 8453n });
  await assert.rejects(
    () => scanSkyBarkRedo({ rpc, dogAddress: DOG, vatAddress: VAT, keeperAddress: KEEPER, vaults: [{ ilk: "ETH-A", urn: `0x${"a".repeat(40)}` }], ethPriceUsdWad: 3_000n * WAD }),
    /CHAIN_ID_MISMATCH/,
  );
  assert.equal(rpc.log.calls.includes("eth_call"), false);
  // nothing to scan: the chain check still runs before the (empty) result is returned
  await assert.rejects(() => scanSkyBarkRedo({ rpc, keeperAddress: KEEPER, ethPriceUsdWad: 3_000n * WAD }), /CHAIN_ID_MISMATCH/);
});

const TRADING = "0x8888888888888888888888888888888888888881";
const avantisTrade = (tradeIndex) => ({
  tradeId: `tp-${tradeIndex}`, trader: "0x8888888888888888888888888888888888888882", pairIndex: 0n, tradeIndex: BigInt(tradeIndex), market: "ETH/USD", side: "long",
  collateralUsdWad: parseDecimalToBigInt("500", 18), notionalUsdWad: parseDecimalToBigInt("5000", 18), openPriceUsdWad: parseDecimalToBigInt("3000", 18),
  tpPriceUsdWad: parseDecimalToBigInt("3350", 18), executionFeeUsdWad: parseDecimalToBigInt("1.20", 18),
});
const baseBlock = async () => ({ number: 30_000_000n, timestamp: BigInt(NOW_S), baseFeePerGas: 5_000_000n, gasLimit: 60_000_000n }); // 0.005 gwei
const scanAvantis = (rpc, trades) => scanAvantisBase({
  rpc, tradingContract: TRADING, keeperAddress: KEEPER, ethPriceUsdWad: 3_000n * WAD, nowS: () => NOW_S, trades,
  oracleQuotes: { "ETH/USD": { priceUsdWad: parseDecimalToBigInt("3400", 18), publishTimeS: NOW_S - 3, priceUpdateData: ["0xabcd"] } },
});

test("Avantis scan: L1 data fee read + eth_call + eth_estimateGas of every trade share one round trip (was 2 + 3 per trade)", async () => {
  const rpc = waveRpc({ eth_getBlockByNumber: baseBlock, eth_call: async (tx) => (tx.to === BASE_GAS_PRICE_ORACLE ? `0x${w(10_000_000_000_000n)}` : "0x") }, { chainId: 8453n });
  const res = await scanAvantis(rpc, [avantisTrade(1), avantisTrade(2)]);
  assert.deepEqual(res.opportunities.map((o) => [o.tradeId, o.action]), [["tp-1", "SIMULATED_READY"], ["tp-2", "SIMULATED_READY"]]);
  assert.equal(res.opportunities[0].l1DataFeeWei, "10000000000000", "the L1 data fee is still charged in the net check");
  assert.ok(res.opportunities[0].tx.data.startsWith(AVANTIS_SELECTORS.executeLimitOrder));
  assert.equal(rpc.log.waves, 2);
});

test("Avantis scan: an unreadable L1 fee oracle still fails the trade closed (and the raced simulation is never unhandled)", async () => {
  const rpc = waveRpc({
    eth_getBlockByNumber: baseBlock,
    eth_call: async (tx) => { throw new Error(tx.to === BASE_GAS_PRICE_ORACLE ? "oracle down" : "execution reverted"); },
    eth_estimateGas: async () => { throw new Error("execution reverted"); },
  }, { chainId: 8453n });
  const res = await scanAvantis(rpc, [avantisTrade(1)]);
  await tick();
  assert.equal(res.ready, 0);
  assert.match(res.opportunities[0].skipReason, /^L1_FEE_ORACLE_FAILED: oracle down/);
});

test("mapLimit / allInOrder / simulateCallAndGas: bounded, ordered, first error in list order wins", async () => {
  let inflight = 0;
  let peak = 0;
  const out = await mapLimit([5, 4, 3, 2, 1, 0], 2, async (v, i) => {
    inflight += 1;
    peak = Math.max(peak, inflight);
    for (let k = 0; k < v; k++) await tick();
    inflight -= 1;
    return `${i}:${v}`;
  });
  assert.deepEqual(out, ["0:5", "1:4", "2:3", "3:2", "4:1", "5:0"]);
  assert.equal(peak, 2);
  assert.deepEqual(await mapLimit([], 8, async () => 1), []);
  await assert.rejects(() => mapLimit([1, 2, 3], 3, async (v) => { if (v === 2) throw new Error("boom"); return v; }), /boom/);

  const late = (ms, err) => new Promise((_, reject) => setTimeout(() => reject(new Error(err)), ms));
  await assert.rejects(() => allInOrder([late(5, "first in list"), Promise.reject(new Error("first in time"))]), /first in list/);
  assert.deepEqual(await allInOrder([null, Promise.resolve(2), 3]), [null, 2, 3]);

  const rpc = { eth_call: async () => { await tick(); throw new Error("call revert"); }, eth_estimateGas: async () => { throw new Error("estimate revert"); } };
  await assert.rejects(() => simulateCallAndGas(rpc, {}), /call revert/);
  assert.deepEqual(await simulateCallAndGas({ eth_call: async () => "0x01", eth_estimateGas: async () => 21_000n }, {}), { ret: "0x01", gas: 21_000n });
});

// ---------------------------------------------------------------------------------------------------------------
// 3. Breaker HALT probe
// ---------------------------------------------------------------------------------------------------------------
test("breaker: a HALT file that cannot be probed counts as present, and a tripped breaker is not reset by the error", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w68-breaker-"));
  const haltPath = path.join(dir, "HALT");
  const realStat = fs.statSync;
  try {
    const b = createKeeperBreaker({ statePath: path.join(dir, "breaker_state.json"), haltPath, maxConsecutiveReverts: 1 });
    assert.equal(b.check().ok, true);
    assert.equal(b.recordRevert({ gasUsdWad: 1n, reason: "LIVE_TX_REVERTED" }).ok, false);
    assert.equal(fs.existsSync(haltPath), true);

    // the volume / directory holding HALT becomes unreadable (EACCES): the old existsSync probe read that as "removed"
    fs.statSync = (p, ...rest) => {
      if (path.resolve(String(p)) === path.resolve(haltPath)) throw Object.assign(new Error("EACCES: permission denied"), { code: "EACCES" });
      return realStat(p, ...rest);
    };
    const blind = b.check();
    assert.equal(blind.ok, false);
    assert.equal(blind.reason, "HALT_PROBE_ERROR:EACCES");
    assert.equal(blind.halted, true);
    assert.match(blind.tripped, /MAX_CONSECUTIVE_REVERTS_EXCEEDED/, "the trip survives the probe error");
    fs.statSync = realStat;

    // readable again and the owner removes HALT: the designed resume still works
    fs.rmSync(haltPath);
    assert.equal(b.check().ok, true);

    // a fresh breaker with an unprobeable HALT path is halted too (never "no file, carry on")
    fs.statSync = (p, ...rest) => {
      if (path.resolve(String(p)) === path.resolve(haltPath)) throw Object.assign(new Error("EIO"), { code: "EIO" });
      return realStat(p, ...rest);
    };
    assert.equal(createKeeperBreaker({ haltPath }).check().reason, "HALT_PROBE_ERROR:EIO");
  } finally {
    fs.statSync = realStat;
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("breaker: a HALT file inside a directory the process may not search is honoured (POSIX, real permissions)", { skip: process.platform === "win32" || process.getuid?.() === 0 }, () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w68-breaker-posix-"));
  const locked = path.join(dir, "locked");
  fs.mkdirSync(locked);
  const haltPath = path.join(locked, "HALT");
  fs.writeFileSync(haltPath, "owner halt\n");
  try {
    fs.chmodSync(locked, 0o000);
    const st = createKeeperBreaker({ haltPath }).check();
    assert.equal(st.ok, false);
    assert.equal(st.reason, "HALT_PROBE_ERROR:EACCES");
  } finally {
    fs.chmodSync(locked, 0o700);
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

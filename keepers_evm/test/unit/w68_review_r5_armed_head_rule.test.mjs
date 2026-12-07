/**
 * W68 keepers_evm, cross-vendor review round 5 of PR #731 (reviewed head db6253ae). Regression tests built on the
 * reviewer's repros (attack_r5.mjs, attack_r5b.mjs, attack_r5_pegkeeper.mjs):
 *   P1-1  ONE rule at the armed boundary: every plan (keeper, cascade, backrun, multi-hop) carries its chain id and the
 *         block it was priced at (`pricedAtBlock`) and is forwarded only if signerHead - pricedAtBlock <= 3; no
 *         pricedAtBlock -> SCAN_SIGNER_HEAD_UNBOUND; a FAILED scan refuses its chain (SCAN_FAILED), never "unscanned";
 *   P1-2  scanPegKeepersV2 skips every pool on scan.staleReason before any read;
 *   P2-3  the signer head is the highest chain-verified head of ALL the armed chain's read URLs (one aggregate3 each);
 *   P2-4  a head the endpoint's Date or the monotonic anchor puts in the future never becomes evidence (floor/anchor),
 *         and a cold start never prefers it over a head with a valid timestamp;
 *   P2-5  an armed chain needs read URLs on two distinct hosts (main() preflight);
 *   P2-6  a wrapped scan forwards reportStaleHead / withholdEvidence to the scan it wraps.
 * Wall clock, monotonic clock and HTTP Date are injected; nothing waits in real time. Pure node:test, no network: every
 * key is a throwaway test key, every URL is .invalid and answered by a fixture. Nothing is armed outside a test.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import {
  GWEI,
  MULTICALL3_ADDRESS,
  WAD,
  anchorFutureLeadS,
  headEvidenceKey,
  makeFailoverEvmRpc,
  openScan,
  padUint256,
  resetFailoverHealth,
} from "../../evm_rpc.mjs";
import { PEG_KEEPER_SELECTORS, scanPegKeepersV2 } from "../../pegkeeper_v2.mjs";
import {
  armedChainRpcHostProblems,
  keeperBackrunMultihopSettings,
  keeperCascadeSettings,
  keeperDynamicBidSpec,
  loadRunnerConfig,
  main as runKeeperMain,
  openKeeperLive,
  readMaxSignerHead,
  runKeeperCycle,
} from "../../keeper_runner.mjs";
import * as S from "../../evm_live_signer.mjs";
import * as E from "../../executor_v3_encoder.mjs";
import * as BE from "../../backrun_multihop_auction_engine.mjs";
import { answerBatch, decodeAggregate3Calls, isAttested, parentOf } from "./attested_multicall_fixture.mjs";
import { RPC_URL, RPC_URL_B, SIGNER_HEAD_BATCH, aggregate3WordsReturn, armedEnv, createMockEvm, headHashOf, tempDir, writeKeyFile } from "./live_harness.mjs";
import { answerPegKeeperMembership } from "./pegkeeper_membership_fixture.mjs";

const w = (n) => padUint256(BigInt(n));
const wire = (n) => `0x${BigInt(n).toString(16)}`;
const hashOf = (label) => `0x${Buffer.from(label).toString("hex").padEnd(64, "0").slice(0, 64)}`;
const okWord = (v) => ({ success: true, returnData: `0x${w(v)}` });
const MC = MULTICALL3_ADDRESS.toLowerCase();
const FEED = "0x5f4ec3df9cbd43714fe2740f5e3616155c5b8419";
const FEED_SEL = { latestRoundData: "0xfeaf968c", decimals: "0x313ce567" };
const POOL = { id: "pk0", address: "0x1111111111111111111111111111111111111111", lpTokenAddress: "0x2222222222222222222222222222222222222222" };
const T_REAL_S = 1_800_003_890;
const T_OLD_S = T_REAL_S - 3_890;
const REAL_DATE = new Date(T_REAL_S * 1_000).toUTCString();
const RELAY = "https://relay.example.invalid";
const breakerOk = () => ({ check: () => ({ ok: true, halted: false }), recordRevert: () => {}, recordSuccess: () => {} });
const jsonBig = (x) => JSON.stringify(x, (_, v) => (typeof v === "bigint" ? String(v) : v));

function reply(body, payload, date = null) {
  const headers = new Headers({ "Content-Type": "application/json" });
  if (date) headers.set("Date", date);
  return { ok: true, status: 200, headers, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, ...payload }) };
}
/** W68 scan price trust: the honest chain's hash of a historical block (the same on every honest host). */
const histHash = (chain, n) => `0x${Buffer.from(`hist-${chain}-${n}`).toString("hex").padEnd(64, "0").slice(0, 64)}`;
const http503 = () => ({ ok: false, status: 503, headers: new Headers(), text: async () => "{}" });

/**
 * One honest node (the reviewer's fixture): head `number` / `hash` at `timestamp`, ETH at `usd`, PegKeeper pays $50.
 * Answers the scans' attested batches AND the runner's signer-head batch (an aggregate3 of the attestation views only).
 */
function nodeReply(body, node, date = null) {
  const parentHash = parentOf(node.hash);
  const ok = (result) => reply(body, { result }, date);
  switch (body.method) {
    case "eth_chainId": return ok(wire(node.chain ?? 1));
    case "eth_getBlockByNumber": {
      // W68 scan price trust: a numbered block other than the head is history (histHash), past the head it is null
      const tag = body.params?.[0];
      if (/^0x[0-9a-fA-F]+$/.test(String(tag)) && BigInt(tag) !== BigInt(node.number)) {
        const n = BigInt(tag);
        return ok(n > BigInt(node.number) ? null : { number: wire(n), hash: histHash(node.chain ?? 1, n), parentHash: histHash(node.chain ?? 1, n - 1n), timestamp: wire(node.timestamp), baseFeePerGas: wire(25n * GWEI) });
      }
      return ok({ number: wire(node.number), hash: node.hash, parentHash, timestamp: wire(node.timestamp), baseFeePerGas: wire(25n * GWEI) });
    }
    case "eth_getBalance": return ok(wire(WAD));
    case "eth_getTransactionCount": return ok("0x0");
    case "eth_getTransactionReceipt": return ok(null);
    case "eth_estimateGas":
    case "eth_call": {
      const tag = body.params[1];
      if (tag && typeof tag === "object" && tag.blockHash !== node.hash) return reply(body, { error: { code: -32000, message: "header not found" } }, date);
      if (body.method === "eth_estimateGas") return ok(wire(230_000));
      const tx = body.params[0];
      const pkWord = answerPegKeeperMembership(tx, [POOL]); // W69 r2: the armed startup PegKeeper membership proof
      if (pkWord) return ok(pkWord);
      if (String(tx.to).toLowerCase() === MC) {
        return ok(answerBatch(tx.data, { chain: node.chain ?? 1, number: node.number, parentHash }, (calls) => calls.map((c) => {
          if (c.target.toLowerCase() === FEED) {
            return c.callData === FEED_SEL.decimals ? okWord(8) : { success: true, returnData: `0x${[100, BigInt(node.usd ?? 3_000) * 10n ** 8n, node.feedUpdatedAt ?? node.timestamp - 5, node.feedUpdatedAt ?? node.timestamp - 5, 100].map(w).join("")}` };
          }
          if (c.callData === PEG_KEEPER_SELECTORS.estimateCallerProfit) return okWord(50n * WAD);
          if (c.callData === PEG_KEEPER_SELECTORS.lastChange) return okWord(node.timestamp - 5_000);
          if (c.callData === PEG_KEEPER_SELECTORS.actionDelay) return okWord(900);
          return okWord(10n ** 24n);
        })));
      }
      return ok(`0x${w(50n * WAD)}`); // PegKeeper.update(beneficiary): $50 crvUSD
    }
    default: throw new Error(`fixture: ${body.method} must never be sent`);
  }
}

/** One armed keeper process over `fetchImpl` (throwaway keys, fixture relay); runs fn({ cycle, bundles }). */
async function withArmedKeeper({ env: extraEnv, fetchImpl, pcNowMs }, fn) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w68-r5-"));
  const keyFile = path.join(dir, "op.key");
  const authFile = path.join(dir, "auth.key");
  fs.writeFileSync(keyFile, `0x${"11".repeat(32)}\n`, { mode: 0o600 });
  fs.writeFileSync(authFile, `0x${"22".repeat(32)}\n`, { mode: 0o600 });
  const bundles = [];
  const wrapped = async (url, init) => {
    const body = JSON.parse(init.body);
    if (url === RELAY) {
      bundles.push(body.params?.[0]?.blockNumber ?? null);
      return reply(body, { result: { bundleHash: hashOf("bundle") } });
    }
    return fetchImpl(url, init, body);
  };
  const realFetch = globalThis.fetch;
  globalThis.fetch = wrapped;
  resetFailoverHealth();
  try {
    const env = {
      KEEPER_LIVE_ARMED: "1", KEEPER_PRIVATE_KEY_FILE: keyFile, KEEPER_RELAY_AUTH_KEY_FILE: authFile, KEEPER_RELAYS_1: `fb=${RELAY}`,
      KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0", KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify([POOL]), ...extraEnv,
    };
    const arming = S.resolveLiveArming(env, keeperDynamicBidSpec(env));
    const config = loadRunnerConfig(S.scanPlaneEnv(env, "KEEPER_LIVE_ARMED"), { stateDir: dir });
    config.o1LatencyDir = null;
    const breaker = breakerOk();
    const live = await openKeeperLive({ env, config, armedConfig: arming.config, breaker, deps: { now: () => pcNowMs(), live: { fetchImpl: wrapped, lockDir: dir } } });
    try {
      return await fn({ cycle: (opts = {}) => runKeeperCycle({ config, breaker, now: () => pcNowMs(), live, ...opts }), bundles });
    } finally {
      live.close();
    }
  } finally {
    globalThis.fetch = realFetch;
    resetFailoverHealth();
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

// =====================================================================================================================
// P2-3: the signer head is read from EVERY read URL; the highest chain-verified head wins
// =====================================================================================================================
const SCAN_UA = "APEX-Keepers-EVM/1.0";
const FRESH = { number: 101, hash: hashOf("eth-101"), timestamp: T_REAL_S, usd: 3_000 };
const LAG = { number: 70, hash: hashOf("eth-70"), timestamp: T_OLD_S, usd: 1_000 };

test("r5 P2-3 repro attack_r5 #1 (2-URL failover split): scan on the lagging URL, the signer's first URL lagging then 503 -> the head is read from BOTH URLs, SCAN_SIGNER_HEAD_DRIFT, 0 bundles (reviewer: BROADCAST, 3 bundles, -$8.72)", async () => {
  const PRIMARY = "https://eth-lagging.example.invalid/KEY1";
  const BACKUP = "https://eth-fresh.example.invalid/KEY2";
  let phase = "open";
  const fetchImpl = async (url, init, body) => {
    if (url === BACKUP) {
      if (phase === "cycle" && init.headers?.["User-Agent"] === SCAN_UA) return http503();
      return nodeReply(body, FRESH);
    }
    return nodeReply(body, LAG);
  };
  await withArmedKeeper({ env: { KEEPER_ETH_RPC_URLS: `${PRIMARY},${BACKUP}`, KEEPER_ETH_USD_FEED: FEED }, fetchImpl, pcNowMs: () => T_OLD_S * 1_000 }, async ({ cycle, bundles }) => {
    phase = "cycle";
    const c = await cycle();
    assert.equal(c.ethUsdOracle.ethereum.blockNumber, "70");
    assert.deepEqual(c.liveExecution.headDriftRefusal, { reason: "SCAN_SIGNER_HEAD_DRIFT", chainId: 1, pricedAtBlock: "70", signerHead: "101" });
    assert.equal(c.liveExecution.broadcast, 0);
    assert.deepEqual(bundles, []);
  });
});

test("r5 P2-3 repro attack_r5b #1B (load-balanced signer URL, zero HTTP errors): a lagging replica answers a plain getBlockNumber, the aggregate3 head read is chain-verified -> DRIFT, 0 bundles (reviewer: BROADCAST, 3 bundles)", async () => {
  const SCAN_URL = "https://eth-scan-lagging.invalid/K1";
  const LB = "https://eth-live-lb.invalid/K2";
  const fetchImpl = async (url, _init, body) => {
    if (url === SCAN_URL) return nodeReply(body, LAG);
    if (body.method === "eth_call" && body.params?.[0]?.data === "0x42cbb15c") return nodeReply(body, LAG); // the r4 head read
    return nodeReply(body, FRESH);
  };
  await withArmedKeeper({ env: { KEEPER_ETH_RPC_URLS: SCAN_URL, KEEPER_LIVE_RPC_URLS_1: LB, KEEPER_ETH_USD_FEED: FEED }, fetchImpl, pcNowMs: () => T_OLD_S * 1_000 }, async ({ cycle, bundles }) => {
    const c = await cycle();
    assert.equal(c.liveExecution.headDriftRefusal?.reason, "SCAN_SIGNER_HEAD_DRIFT");
    assert.deepEqual(bundles, []);
  });
});

test("r5 healthy keeper control: scan and both signer URLs at block 101 -> the PegKeeper plan (pricedAtBlock 101) forwards and broadcasts once", async () => {
  const A1 = "https://eth-a.example.invalid/K1";
  const B1 = "https://eth-b.example.invalid/K2";
  const fetchImpl = async (_url, _init, body) => nodeReply(body, FRESH, REAL_DATE);
  await withArmedKeeper({ env: { KEEPER_ETH_RPC_URLS: `${A1},${B1}`, KEEPER_ETH_USD_FEED: FEED }, fetchImpl, pcNowMs: () => T_REAL_S * 1_000 }, async ({ cycle, bundles }) => {
    const c = await cycle();
    assert.equal(c.keepers.curve_pegkeeper_v2.ready, 1);
    assert.equal(c.liveExecution.headDriftRefusal, undefined);
    assert.equal(c.liveExecution.broadcast, 1, jsonBig(c.liveExecution.results));
    assert.ok(bundles.length > 0);
  });
});

test("readMaxSignerHead: every URL in parallel, the highest chain-verified head; a URL on another chain or malformed is refused; none -> SCAN_SIGNER_HEAD_UNREADABLE; Arbitrum refused", async () => {
  const probe = (answer) => ({ calls: [], async call(method, params) {
    this.calls.push([method, params]);
    if (typeof answer === "function") return answer();
    return answer;
  } });
  const head = (chain, n) => aggregate3WordsReturn([BigInt(chain), BigInt(n), 1n]);
  const a = probe(head(1, 70));
  const b = probe(head(1, 101));
  assert.equal(await readMaxSignerHead([a, b], 1), 101n);
  assert.deepEqual(a.calls[0], ["eth_call", [{ to: MC, data: SIGNER_HEAD_BATCH }, "latest"]], "one aggregate3 of Multicall3's own views at latest");
  assert.equal(await readMaxSignerHead([probe(head(8453, 999)), probe(head(1, 70))], 1), 70n, "another chain's (higher) head never counts");
  assert.equal(await readMaxSignerHead([probe("0x1234"), probe(() => { throw new Error("503"); }), probe(head(1, 5))], 1), 5n);
  await assert.rejects(readMaxSignerHead([probe(head(8453, 999))], 1), /SCAN_SIGNER_HEAD_UNREADABLE.*1 on another chain/);
  await assert.rejects(readMaxSignerHead([probe(() => { throw new Error("down"); })], 1), /SCAN_SIGNER_HEAD_UNREADABLE/);
  await assert.rejects(readMaxSignerHead([], 1), /SCAN_SIGNER_HEAD_UNREADABLE/);
  await assert.rejects(readMaxSignerHead([probe(head(42161, 5))], 42161), /parent chain/);
});

// =====================================================================================================================
// P1-1: one rule for every plan kind (cascade, multi-hop): reviewer repros attack_r5 #2B, attack_r5b #2A
// =====================================================================================================================
const COMET = "0xc3d688b66703497daa19211eedff47f25384cdc3";
const ABSORB_SEL = "0x82cde6e8";
const E6 = 1_000_000n;
const E8 = 100_000_000n;
const cometSource = (pricedAtBlock) => ({
  baseFeeWei: 10n * GWEI,
  ...(pricedAtBlock === undefined ? {} : { pricedAtBlock, pricedAtBlockHash: headHashOf(pricedAtBlock) }),
  candidates: {
    compoundV3: [{
      id: "comet-70",
      input: {
        comet: {
          address: COMET, basePrice: E8, baseScale: E6, storeFrontPriceFactor: WAD / 2n, reserves: 5_000_000n * E6, targetReserves: 20_000_000n * E6,
          assets: [{ asset: "WETH", price: 3_000n * E8, scale: WAD, liquidationFactor: 930_000_000_000_000_000n, collateralReserves: 0n, pools: [{ kind: "V2", id: "p", reserveIn: 20_000n * WAD, reserveOut: 60_000_000n * E6, feeBps: 30n }] }],
        },
        borrowers: [{ account: "0xA1", isLiquidatable: true, debtBase: 28_000n * E6, collateral: { WETH: 10n * WAD } }],
        lenders: [{ id: "BALANCER", capacity: 1_000_000n * E6 }],
        absorber: "0xKEEPER", executor: "0xEXEC", baseUnitsPerEth: 3_000n * E6, gasPriceWei: 10n * GWEI, minNetProfitBase: 50n * E6,
      },
      livePlan: { chainId: 1, kind: "EOA", to: COMET, data: `${ABSORB_SEL}${"0".repeat(64)}`, value: 0n },
    }],
  },
});

/** An armed session on the createMockEvm chain (signer head 101, Comet.absorb a non-reverting no-op). */
async function withMockSession({ extraEnv = {}, executor = null, onCall = () => ({ result: "0x" }), estimateGas = 85_000n, scanUrl = null }, fn) {
  const dir = tempDir("apex-w68-r5-mock-");
  const mock = createMockEvm({ chainId: 1, headNumber: 101n, baseFeeWei: 25n * GWEI, estimateGas, onCall, pegKeepers: [POOL], ...(executor ? { executor } : {}) });
  const fetchImpl = async (url, init) => (scanUrl && url === scanUrl ? http503() : mock.fetchImpl(url, init));
  const realFetch = globalThis.fetch;
  globalThis.fetch = fetchImpl;
  resetFailoverHealth();
  try {
    const env = armedEnv("KEEPER", {
      chainId: 1, keyFile: writeKeyFile(dir), ...(executor ? { executor } : {}),
      extra: {
        KEEPER_STATE_DIR: path.join(dir, "state"), KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0", KEEPER_LIVE_RPC_URLS_1: `${RPC_URL},${RPC_URL_B}`,
        ...(scanUrl ? { KEEPER_ETH_RPC_URLS: scanUrl, KEEPER_ENABLE_PEGKEEPER: "1", KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify([POOL]) } : { KEEPER_ENABLE_PEGKEEPER: "0" }),
        ...extraEnv,
      },
    });
    const config = loadRunnerConfig({ ...env, KEEPER_LIVE_ARMED: "0" });
    config.o1LatencyDir = null;
    config.cascade = keeperCascadeSettings({ KEEPER_CASCADE_LIVE_PLANS: "1" });
    config.backrunMultihop = keeperBackrunMultihopSettings({ KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1" });
    const breaker = breakerOk();
    const live = await openKeeperLive({
      env, config, armedConfig: S.resolveLiveArming(env, keeperDynamicBidSpec(env)).config, breaker,
      deps: { live: { fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } },
    });
    try {
      return await fn({ cycle: (opts) => runKeeperCycle({ config, breaker, live, now: () => 1_800_000_000_000, ...opts }), mock });
    } finally {
      live.close();
    }
  } finally {
    globalThis.fetch = realFetch;
    resetFailoverHealth();
    fs.rmSync(dir, { recursive: true, force: true });
  }
}
const bundleCount = (mock) => mock.state.relayLog.filter((e) => e.method === "eth_sendBundle").length;
const COMET_ENV = { KEEPER_ALLOWED_CALLS_JSON: JSON.stringify([{ chainId: 1, to: COMET, selector: ABSORB_SEL, maxValueWei: "0" }]) };

for (const [label, priced, reason] of [
  ["no pricedAtBlock (the reviewer's source)", undefined, "SCAN_SIGNER_HEAD_UNBOUND"],
  ["priced at block 70 (31 back)", 70n, "SCAN_SIGNER_HEAD_DRIFT"],
  ["priced 4 blocks back (97)", 97n, "SCAN_SIGNER_HEAD_DRIFT"],
]) {
  test(`r5 P1-1 repro attack_r5 #2B (cascade Comet.absorb, a non-reverting no-op at the live head): ${label} -> ${reason}, 0 bundles (reviewer: BROADCAST, -$118.62)`, async () => {
    await withMockSession({ extraEnv: COMET_ENV }, async ({ cycle, mock }) => {
      const c = await cycle({ cascade: cometSource(priced) });
      assert.deepEqual(c.cascadeOverdrive.signerPlanIds, ["cascade:compoundV3:comet-70"], "the planner still plans it");
      assert.equal(c.liveExecution.headDriftRefusal?.reason, reason);
      assert.deepEqual(c.liveExecution.results.map((r) => [r.outcome, r.reason]), [["SKIPPED", reason]]);
      assert.equal(bundleCount(mock), 0);
      assert.equal(mock.state.readLog.includes("eth_estimateGas"), false, "nothing was simulated for signing");
    });
  });
}

test("r5 healthy cascade control: the same Comet plan priced 3 blocks back (98) forwards and broadcasts once", async () => {
  await withMockSession({ extraEnv: COMET_ENV }, async ({ cycle, mock }) => {
    const c = await cycle({ cascade: cometSource(98n) });
    assert.equal(c.liveExecution.headDriftRefusal, undefined);
    assert.equal(c.liveExecution.broadcast, 1, jsonBig(c.liveExecution.results));
    assert.ok(bundleCount(mock) > 0);
  });
});

// the reviewer's DAI(18) -> USDC(6) -> WBTC(8) -> DAI(18) flash arb, its source snapshot priced at a stale head
const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const EXECUTOR = A(0xe9e9);
const ROUTER_V2 = A(0x3302);
const ROUTER_V3 = A(0x3301);
const TOKENS = {
  DAI: { address: "0x6b175474e89094c44da98b954eedeac495271d0f", decimals: 18 },
  USDC: { address: "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48", decimals: 6 },
  WBTC: { address: "0x2260fac5e5542a773aa44fbcb7dec7c95b20c599", decimals: 8 },
};
const BTC_SP = BE.sqrtPriceX96FromPriceWad(WAD / 600n);
const arbPools = (wbtcDai = 60_600n) => [
  { id: "UNIV2_DAI_USDC", kind: "v2", token0: "DAI", token1: "USDC", feePpm: 100n, reserve0: 10_000_000n * 10n ** 18n, reserve1: 10_000_000n * 10n ** 6n },
  { id: "UNIV3_USDC_WBTC", kind: "v3", token0: "USDC", token1: "WBTC", feePpm: 100n, sqrtPriceX96: BTC_SP, segments: [{ sqrtLowerX96: BE.sqrtPriceX96FromPriceWad(WAD / 1_200n), sqrtUpperX96: BE.sqrtPriceX96FromPriceWad(WAD / 300n), liquidity: BE.v3LiquidityFromReserve0(10n ** 13n, BTC_SP) }] },
  { id: "UNIV2_WBTC_DAI", kind: "v2", token0: "WBTC", token1: "DAI", feePpm: 100n, reserve0: 100n * 10n ** 8n, reserve1: 100n * wbtcDai * 10n ** 18n },
];
const ARB_POOLS = arbPools();
const FLASH_ARGS = ["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"];
const arbSource = ({ pricedAtBlock, targetBlock = 71n, ethUsd = 1_000n, baseFeeWei = 10n * GWEI, pools = ARB_POOLS } = {}) => ({
  chainId: 1, executor: EXECUTOR, tokens: TOKENS, stepTargetAllowlist: [ROUTER_V2, ROUTER_V3],
  poolSteps: {
    UNIV2_DAI_USDC: { kind: "uniV3ExactInputSingle", router: ROUTER_V2, fee: 100 },
    UNIV3_USDC_WBTC: { kind: "uniV3ExactInputSingle", router: ROUTER_V3, fee: 100 },
    UNIV2_WBTC_DAI: { kind: "uniV3ExactInputSingle", router: ROUTER_V2, fee: 100 },
  },
  graphState: { pools }, poolAllowlist: pools.map((p) => p.id), dirtyPools: ["UNIV2_WBTC_DAI"],
  anchors: [{ token: "DAI", decimals: 18, weiPerTokenWad: WAD / ethUsd }],
  lenders: [{ name: "MORPHO", feeBps: 0n, liquidity: { DAI: 100_000_000n * WAD }, flashKind: "MORPHO", provider: A(0xb0b) }],
  maxHops: 3n,
  ...(pricedAtBlock === undefined ? {} : { pricedAtBlock, pricedAtBlockHash: headHashOf(pricedAtBlock) }),
  auctionContext: { chainId: 1, baseFeeWei, ...(targetBlock === null ? {} : { targetBlock }), builders: [{ name: "flashbots", url: "https://relay.flashbots.net" }] },
});
const arbExecutor = (actualDai) => ({ to, data }) => {
  if (to !== EXECUTOR) return null;
  const minProfit = E.abiDecode(FLASH_ARGS, `0x${data.slice(10)}`)[6];
  return minProfit > actualDai ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actualDai, minProfit]) } : { result: "0x" };
};

for (const [label, opts, scanUrl, reason] of [
  ["the reviewer's source (targetBlock 71, no pricedAtBlock), chain 1 scan 503 -> SCAN_FAILED (a failed scan is never 'unscanned')", {}, "https://dead-scan.invalid/K", "SCAN_FAILED"],
  ["chain 1 scan 503, even a plan claiming the live head -> SCAN_FAILED", { pricedAtBlock: 101n, targetBlock: 102n }, "https://dead-scan.invalid/K", "SCAN_FAILED"],
  ["no scan configured, no pricedAtBlock -> SCAN_SIGNER_HEAD_UNBOUND", {}, null, "SCAN_SIGNER_HEAD_UNBOUND"],
  ["no scan configured, priced at block 70 -> SCAN_SIGNER_HEAD_DRIFT", { pricedAtBlock: 70n }, null, "SCAN_SIGNER_HEAD_DRIFT"],
  ["no scan configured, priced at 100 but targeting block 71 -> SCAN_SIGNER_TARGET_BLOCK_STALE", { pricedAtBlock: 100n }, null, "SCAN_SIGNER_TARGET_BLOCK_STALE"],
]) {
  test(`r5 P1-1 repro attack_r5b #2A (token-anchored multihop at a stale $1,000 ETH): ${label}, 0 bundles (reviewer: BROADCAST, -$15.43)`, async () => {
    await withMockSession({ executor: EXECUTOR, onCall: arbExecutor(62n * WAD), estimateGas: 250_000n, scanUrl }, async ({ cycle, mock }) => {
      const c = await cycle({ backrunMultihop: arbSource(opts) });
      assert.equal(c.backrunMultihop.signerPlanIds.length, 1, jsonBig(c.backrunMultihop));
      assert.equal(c.liveExecution.headDriftRefusal?.reason, reason, jsonBig(c.liveExecution));
      assert.equal(bundleCount(mock), 0);
    });
  });
}

test("r5 healthy multihop control: the arb priced at the live head (101, targeting 102, ETH $3,000, 25 gwei; a wider real edge) forwards and broadcasts once", async () => {
  await withMockSession({ executor: EXECUTOR, onCall: arbExecutor(10_000n * WAD), estimateGas: 250_000n }, async ({ cycle, mock }) => {
    // (at the true $3,000 the reviewer's 60,600 pool has no edge at all: the planner itself refuses it)
    const c = await cycle({ backrunMultihop: arbSource({ pricedAtBlock: 101n, targetBlock: 102n, ethUsd: 3_000n, baseFeeWei: 25n * GWEI, pools: arbPools(62_000n) }) });
    assert.equal(c.liveExecution.headDriftRefusal, undefined, jsonBig(c.liveExecution));
    assert.equal(c.liveExecution.broadcast, 1, jsonBig(c.liveExecution.results));
    assert.ok(bundleCount(mock) > 0);
  });
});

test("planners carry pricedAtBlock and targetBlock exactly as their source stated them; malformed values refuse", async () => {
  const { planKeeperBackrunMultihopOverdrive, planKeeperCascadeOverdrive } = await import("../../keeper_runner.mjs");
  const br = planKeeperBackrunMultihopOverdrive(arbSource({ pricedAtBlock: 100n, targetBlock: 101n }), keeperBackrunMultihopSettings({ KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1" }));
  assert.deepEqual([br.signerPlans[0].chainId, br.signerPlans[0].pricedAtBlock, br.signerPlans[0].targetBlock], [1, 100n, 101n]);
  assert.equal(br.signerPlans[0].pricedAtBlockHash, headHashOf(100n), "W68 scan price trust: and the hash of that block");
  assert.equal("pricedAtBlock" in planKeeperBackrunMultihopOverdrive(arbSource({}), keeperBackrunMultihopSettings({})).signerPlans[0], false);
  assert.throws(() => planKeeperBackrunMultihopOverdrive(arbSource({ pricedAtBlock: 100 }), keeperBackrunMultihopSettings({})), /PRICED_AT_BLOCK_INVALID/);
  assert.throws(() => planKeeperBackrunMultihopOverdrive(arbSource({ pricedAtBlock: 100n, targetBlock: 101 }), keeperBackrunMultihopSettings({})), /TARGET_BLOCK_INVALID/);
  const settings = { ...keeperCascadeSettings({}), liveForwarding: true };
  assert.equal(planKeeperCascadeOverdrive({ ...cometSource(55n), settings }).signerPlans[0].pricedAtBlock, 55n);
  const own = cometSource(55n);
  own.candidates.compoundV3[0].pricedAtBlock = 60n;
  assert.equal(planKeeperCascadeOverdrive({ ...own, settings }).signerPlans[0].pricedAtBlock, 60n, "a candidate's own block wins");
  assert.equal("pricedAtBlock" in planKeeperCascadeOverdrive({ ...cometSource(undefined), settings }).signerPlans[0], false);
  assert.throws(() => planKeeperCascadeOverdrive({ ...cometSource(55), settings }), /pricedAtBlock/);
});

// =====================================================================================================================
// P1-2: scanPegKeepersV2 honours scan.staleReason (every reason), before any read
// =====================================================================================================================
function pegNet() {
  const state = { node: { number: 101, hash: hashOf("b101"), timestamp: T_REAL_S }, date: null, poolBatches: 0 };
  const fetchImpl = async (_u, init) => {
    const body = JSON.parse(init.body);
    if (body.method === "eth_call" && String(body.params[0].to).toLowerCase() === MC) {
      const calls = decodeAggregate3Calls(body.params[0].data);
      if ((isAttested(calls) ? calls.slice(3) : calls).some((c) => c.target.toLowerCase() === POOL.address)) state.poolBatches += 1;
    }
    return nodeReply(body, state.node, state.date);
  };
  return { state, fetchImpl };
}
const pegScan = (net, health, { wallS, monoMs }) => scanPegKeepersV2({
  rpc: makeFailoverEvmRpc(["https://eth.example.invalid/K"], { expectedChainId: 1, fetchImpl: net.fetchImpl, health, retries: 0, now: () => wallS * 1_000, monotonicNow: () => monoMs }),
  pools: [POOL], ethPriceUsdWad: 3_000n * WAD, nowS: () => wallS,
});

for (const [reason, setup] of [
  ["STALE_BLOCK_TELEMETRY", async (net) => ({ wallS: T_REAL_S + 100, monoMs: 0 })],
  ["FUTURE_BLOCK_TIMESTAMP", async () => ({ wallS: T_REAL_S - 100, monoMs: 0 })],
  ["STALE_HEAD_HTTP_DATE", async (net) => ((net.state.date = new Date((T_REAL_S + 100) * 1_000).toUTCString()), { wallS: T_REAL_S, monoMs: 0 })],
  ["FUTURE_HEAD_HTTP_DATE", async (net) => ((net.state.date = new Date((T_REAL_S - 100) * 1_000).toUTCString()), { wallS: T_REAL_S, monoMs: 0 })],
  ["HEAD_REGRESSED", async (net, health) => {
    assert.equal((await pegScan(net, health, { wallS: T_REAL_S, monoMs: 0 })).ready, 1, "block 101 admitted and attested");
    net.state.node = { number: 70, hash: hashOf("b70"), timestamp: T_REAL_S + 1 };
    return { wallS: T_REAL_S + 1, monoMs: 1_000 };
  }],
  ["STALE_HEAD", async (net, health) => {
    assert.equal((await pegScan(net, health, { wallS: T_REAL_S, monoMs: 0 })).ready, 1);
    net.state.node = { number: 102, hash: hashOf("b102"), timestamp: T_REAL_S + 1 }; // 100 s on the anchor, the PC clock frozen
    return { wallS: T_REAL_S + 1, monoMs: 100_000 };
  }],
  ["FUTURE_HEAD_ANCHOR", async (net, health) => {
    assert.equal((await pegScan(net, health, { wallS: T_REAL_S, monoMs: 0 })).ready, 1);
    net.state.node = { number: 102, hash: hashOf("b102"), timestamp: T_REAL_S + 1_000 }; // 1,000 s ahead, 1 s later
    return { wallS: T_REAL_S + 1_000, monoMs: 1_000 };
  }],
]) {
  test(`r5 P1-2: scanPegKeepersV2 on a ${reason} head skips every pool with that reason and sends no pool read`, async () => {
    const net = pegNet();
    const health = new Map();
    const clocks = await setup(net, health);
    const before = net.state.poolBatches;
    const res = await pegScan(net, health, clocks);
    assert.equal(res.staleReason, reason);
    assert.equal(res.ready, 0);
    assert.deepEqual(res.opportunities.map((o) => [o.poolId, o.action, o.executable, o.skipReason]), [["pk0", "SKIP", false, reason]]);
    assert.equal(net.state.poolBatches - before, 0, "no pool state was read on the refused head");
  });
}

test("r5 P1-2 repro attack_r5_pegkeeper (armed, KEEPER_ALLOW_STATIC_ETH_PRICE=1): block 101 attested, then block 70 -> HEAD_REGRESSED, PegKeeper skips, 0 bundles (reviewer: 3 bundles)", async () => {
  // the signer reads the SAME lagging URL as the scan, so the head rule cannot catch it: only the scanner's skip does
  const URL_A = "https://eth-a.example.invalid/K";
  const URL_B = "https://eth-b.example.invalid/K";
  let node = { number: 101, hash: hashOf("b101"), timestamp: T_REAL_S };
  const fetchImpl = async (_url, _init, body) => nodeReply(body, node, REAL_DATE);
  let pcMs = T_OLD_S * 1_000;
  await withArmedKeeper({ env: { KEEPER_ETH_RPC_URLS: `${URL_A},${URL_B}`, KEEPER_ALLOW_STATIC_ETH_PRICE: "1", KEEPER_ETH_PRICE_USD: "3000" }, fetchImpl, pcNowMs: () => pcMs }, async ({ cycle, bundles }) => {
    const c1 = await cycle({ monotonicNow: () => 0 });
    assert.equal(c1.keepers.curve_pegkeeper_v2.opportunities[0].skipReason, "FUTURE_BLOCK_TIMESTAMP", "the slow PC clock refuses the fresh head");
    node = { number: 70, hash: hashOf("b70"), timestamp: T_OLD_S };
    pcMs += 3_000;
    const c2 = await cycle({ monotonicNow: () => 3_000 });
    const peg = c2.keepers.curve_pegkeeper_v2;
    assert.deepEqual([peg.ready, peg.opportunities[0].action, peg.opportunities[0].skipReason], [0, "SKIP", "HEAD_REGRESSED"]);
    assert.equal(c2.liveExecution.broadcast, 0);
    assert.deepEqual(bundles, []);
  });
});

// =====================================================================================================================
// P2-4: a future-dated head never becomes evidence; a cold start never prefers it
// =====================================================================================================================
const T = 1_800_000_000;
const HONEST = "https://honest.example.invalid/K";
const FORK = "https://anvil-fork.example.invalid/K";
function forkNet({ forkDate = new Date(T * 1_000).toUTCString(), forkTs = T + 86_400 } = {}) {
  const st = { forkAlive: true, honest: { number: 21_000_000, hash: hashOf("honest-head"), timestamp: T }, forkBatches: 0 };
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    if (url === FORK && !st.forkAlive) return http503();
    if (url === FORK) {
      if (body.method === "eth_call") st.forkBatches += 1;
      return nodeReply(body, { number: 22_000_000, hash: hashOf("fork-head"), timestamp: forkTs }, forkDate);
    }
    return nodeReply(body, st.honest, new Date(T * 1_000).toUTCString());
  };
  return { st, fetchImpl };
}

test("r5 P2-4 repro attack_r5 #3: cold start [HONEST, FORK(+24 h, Date says now)] -> HONEST is chosen; the fork, forced alone, is FUTURE_HEAD_HTTP_DATE and never raises the floor; HONEST is then admitted (reviewer: fork chosen, floor 22,000,000, HONEST refused HEAD_REGRESSED until restart)", async () => {
  const net = forkNet();
  const health = new Map();
  const mk = (urls) => makeFailoverEvmRpc(urls, { expectedChainId: 1, fetchImpl: net.fetchImpl, health, retries: 0, now: () => T * 1_000, monotonicNow: () => 0 });
  const s1 = await openScan(mk([HONEST, FORK]), { expectedChainId: 1 });
  assert.deepEqual([s1.endpoint, s1.block.number, s1.staleReason], ["https://honest.example.invalid/***", 21_000_000n, null]);
  // the fork alone (as if every other URL were down): refused, and nothing it serves becomes evidence
  const f = await openScan(mk([FORK]), { expectedChainId: 1 });
  assert.equal(f.staleReason, "FUTURE_HEAD_HTTP_DATE");
  assert.equal(f.evidenceWithheld, true);
  await f.multicall3([{ target: POOL.address, allowFailure: true, callData: "0x12345678" }]); // a caller that ignores staleReason
  assert.equal(f.attested, true, "the batch itself attested");
  assert.equal(health.get(headEvidenceKey(1)).maxNumber, null, "...but the floor was never raised");
  const s2 = await openScan(mk([HONEST]), { expectedChainId: 1 });
  assert.deepEqual([s2.block.number, s2.staleReason, s2.headEvidence.regressed], [21_000_000n, null, false]);
});

test("r5 P2-4 (r6 rule): FUTURE_HEAD_ANCHOR - after an honest head is attested, a same-chain fork whose own Date agrees with its +24 h head (the PC clock correct) is refused and withheld; the honest endpoint is never idled", async () => {
  const net = forkNet({ forkDate: new Date((T + 86_400) * 1_000).toUTCString() });
  const health = new Map();
  let mono = 0;
  let wall = T;
  const mk = (urls) => makeFailoverEvmRpc(urls, { expectedChainId: 1, fetchImpl: net.fetchImpl, health, retries: 0, now: () => wall * 1_000, monotonicNow: () => mono });
  const h = await openScan(mk([HONEST]), { expectedChainId: 1 });
  await h.multicall3([{ target: POOL.address, allowFailure: true, callData: "0x12345678" }]);
  assert.equal(health.get(headEvidenceKey(1)).maxNumber, 21_000_000n, "the honest head is evidence");
  mono = 12_000;
  // review r6: a lone endpoint's own Date vouches for its head only while this PC's wall clock agrees (a PC clock as
  // far off as the fork is a stated residual: w68_review_r6_anchor_and_head_ahead.test.mjs)
  wall = T + 12;
  const f = await openScan(mk([FORK]), { expectedChainId: 1 });
  assert.equal(f.staleReason, "FUTURE_HEAD_ANCHOR");
  assert.ok(f.anchorLeadS > anchorFutureLeadS(30));
  await f.multicall3([{ target: POOL.address, allowFailure: true, callData: "0x12345678" }]);
  assert.equal(health.get(headEvidenceKey(1)).maxNumber, 21_000_000n, "the fork never raised the floor");
  mono = 13_000;
  wall = T + 13;
  net.st.honest = { number: 21_000_001, hash: hashOf("honest-head-2"), timestamp: T + 12 };
  const s = await openScan(mk([HONEST]), { expectedChainId: 1 });
  assert.equal(s.staleReason, null, "the honest endpoint keeps serving");
});

test("r5 P2-4: a cold start never prefers a future-dated head, whatever the URL order; with no Date and no anchor the wall clock cannot tell a fork from a slow PC (stated residual: the higher head is chosen, refused, and attested once as round 4 requires)", async () => {
  const net = forkNet();
  const mk = (urls, wallS) => makeFailoverEvmRpc(urls, { expectedChainId: 1, fetchImpl: net.fetchImpl, health: new Map(), retries: 0, now: () => wallS * 1_000, monotonicNow: () => 0 });
  assert.equal((await openScan(mk([FORK, HONEST], T), { expectedChainId: 1 })).endpoint, "https://honest.example.invalid/***");
  // round 4 kept: a slow PC clock (HTTP Date says "now") still records an honest fresh head through one batch
  const health = new Map();
  const slow = makeFailoverEvmRpc([HONEST], { expectedChainId: 1, fetchImpl: net.fetchImpl, health, retries: 0, now: () => (T - 3_890) * 1_000, monotonicNow: () => 0 });
  const s = await openScan(slow, { expectedChainId: 1 });
  assert.deepEqual([s.staleReason, s.evidenceWithheld, s.attested], ["FUTURE_BLOCK_TIMESTAMP", false, true]);
  assert.equal(health.get(headEvidenceKey(1)).maxNumber, 21_000_000n);
});

// =====================================================================================================================
// P2-5: two read hosts per armed chain; P2-6: a wrapped scan forwards routing and evidence verdicts
// =====================================================================================================================
test("r5 P2-5: armedChainRpcHostProblems needs two DISTINCT hosts per armed chain; main() refuses LIVE_ARMED_REFUSED before any I/O", async () => {
  const cfg = (urls) => ({ chains: new Map([[1, { chainId: 1, readRpcUrls: urls }]]) });
  assert.deepEqual(armedChainRpcHostProblems(cfg([RPC_URL, RPC_URL_B])), []);
  assert.match(armedChainRpcHostProblems(cfg([RPC_URL]))[0], /^ARMED_CHAIN_NEEDS_TWO_RPC_HOSTS: chain 1: 1 distinct/);
  assert.equal(armedChainRpcHostProblems(cfg([RPC_URL, "https://rpc.live.invalid/other-key"])).length, 1, "two keys on one host are one provider");
  const dir = tempDir();
  try {
    const errs = [];
    let fetched = 0;
    const env = armedEnv("KEEPER", { keyFile: writeKeyFile(dir), extra: { KEEPER_STATE_DIR: path.join(dir, "state") } });
    const code = await runKeeperMain(["--once"], env, { stderr: { write: (s) => errs.push(s) }, stdout: { write: () => {} }, live: { fetchImpl: async () => { fetched += 1; throw new Error("no I/O"); } } });
    assert.equal(code, 2);
    assert.match(errs.join(""), /LIVE_ARMED_REFUSED: armed preflight failed: ARMED_CHAIN_NEEDS_TWO_RPC_HOSTS: chain 1/);
    assert.equal(fetched, 0);
    assert.ok(!errs.join("").includes("SECRET_TOKEN_SHOULD_NEVER_LEAK"));
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("r5 P2-6: openScan on a scan forwards reportStaleHead (routing) and withholdEvidence (future head) to the scan it wraps", async () => {
  const seen = [];
  const inner = (ts, date) => ({
    redacted: "inner", nowS: () => T, headEvidence: { httpDateS: date, anchorAgeS: null, anchorLeadS: null, regressed: false },
    verifyChainId: async () => 1n,
    eth_getBlockByNumber: async () => ({ number: 5n, hash: hashOf("h5"), parentHash: parentOf(hashOf("h5")), timestamp: BigInt(ts), baseFeePerGas: GWEI }),
    reportStaleHead: () => seen.push("stale"),
    withholdEvidence: () => seen.push("withhold"),
  });
  const stale = await openScan(inner(T - 100, null), { expectedChainId: 1 });
  assert.equal(stale.staleReason, "STALE_BLOCK_TELEMETRY");
  assert.deepEqual(seen, ["withhold", "stale"]);
  seen.length = 0;
  const future = await openScan(inner(T, T - 100), { expectedChainId: 1 });
  assert.equal(future.staleReason, "FUTURE_HEAD_HTTP_DATE");
  assert.deepEqual(seen, ["withhold", "stale"]);
  seen.length = 0;
  assert.equal((await openScan(inner(T, T), { expectedChainId: 1 })).staleReason, null);
  assert.deepEqual(seen, [], "an admitted head reports nothing");
});

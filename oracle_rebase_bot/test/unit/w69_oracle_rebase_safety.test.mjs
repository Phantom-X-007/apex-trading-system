// W69 (Lane B): oracle_rebase_bot safety pass. Every case failed on feat/agent-desk @ 96513dae and passes after the fix.
//   P0  an armed L2 cycle with no L1-data-fee evidence reached the signer and broadcast
//   P1  a lagging RPC head produced plans in all three scanners (our stale read looked like a lagging oracle / pool)
//   P1  a reference OLDER than the on-chain oracle's own update still qualified as oracle lag
//   P1  a replayed hours-old Hermes price was fresh by receipt time
//   P1  a failed decimals() read silently became 8 decimals
//   P2  V2 pool decimals swapped when the vault is token1; failed PT oracle read fell back to a static price;
//       pyth_hermes was accepted with no endpoint / no price ids
//   latency: head + reads in ONE Multicall3 round trip (was two)
// Offline: mock RPC / mock EVM only. No key, no network, nothing signed for a real chain.
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import * as S from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { SEQUENCER_URL, armedEnv, createMockEvm, tempDir, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { buildOracleLagEvidence } from "../../oracle_lag_evidence.mjs";
import { createLiveRefPriceStreamAdapter, evaluateOracleLagOpportunity, oracleLagConfigFromEnv, sampleOracleLagInputs, scanOracleLag } from "../../oracle_lag_watcher.mjs";
import { oracleRebaseLiveSpec } from "../../oracle_rebase_live_plans.mjs";
import { buildConfig, openOracleRebaseLive, runCycle } from "../../oracle_rebase_runner.mjs";
import { pendleArbConfigFromEnv, scanPendleArb } from "../../pendle_arb_scanner.mjs";
import { rebaseArbConfigFromEnv, scanRebaseArb, sqrtPriceX96FromRateWad } from "../../rebase_arb_scanner.mjs";
import * as RS from "../../rpc_safety.mjs";

// namespace import: on a tree without the new helpers each case fails on its own instead of the file failing to load
const {
  FN_AGGREGATE3, FN_GET_RESERVES, FN_LATEST_ROUND_DATA, FN_MC_GET_BLOCK_NUMBER, FN_MC_GET_BLOCK_TIMESTAMP, FN_SLOT0, HEAD_MAX_AHEAD_MS,
  MULTICALL3_ADDRESS, abiDecode, abiEncode, assertHeadLive, callManyWithHead, createCircuitBreaker,
} = RS;

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const GWEI = 1_000_000_000n;
const NOW_S = 1_800_000_000n;
const NOW_MS = Number(NOW_S * 1_000n);
const FEED = A(0x1111), VAULT = A(0x2222), POOL = A(0x3333), MARKET = A(0x4444), PT_ORACLE = A(0x5555);
const u256 = (v) => [true, abiEncode(["uint256"], [v])];
const round = (answer, updatedAtS) => [true, abiEncode(FN_LATEST_ROUND_DATA.outTypes, [5n, answer, updatedAtS, updatedAtS, 5n])];

/** Mock read RPC. `mcHead: true` answers Multicall3 getBlockNumber / getCurrentBlockTimestamp inside the aggregate3. */
function mockRpc({ headTsS = NOW_S, headNumber = 100n, mcHead = true, handlers }) {
  const log = [];
  return {
    log,
    async call(method, params) {
      log.push(method === "eth_call" ? `eth_call@${params[1]}` : method);
      if (method === "eth_getBlockByNumber") return { number: `0x${headNumber.toString(16)}`, timestamp: `0x${headTsS.toString(16)}`, baseFeePerGas: "0x3b9aca00" };
      assert.equal(method, "eth_call");
      const [calls] = abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
      return abiEncode(FN_AGGREGATE3.outTypes, [calls.map(([target, , callData]) => {
        const sel = callData.slice(0, 10);
        if (target === MULTICALL3_ADDRESS) {
          if (!mcHead) return [false, "0x"];
          return sel === FN_MC_GET_BLOCK_NUMBER.selector ? u256(headNumber) : sel === FN_MC_GET_BLOCK_TIMESTAMP.selector ? u256(headTsS) : [false, "0x"];
        }
        return handlers(target, sel) ?? [false, "0x"];
      })]);
    },
  };
}

function withTmp(fn) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-oracle-"));
  const file = (name, value) => {
    const p = path.join(dir, name);
    fs.writeFileSync(p, JSON.stringify(value));
    return p;
  };
  return Promise.resolve(fn({ dir, file })).finally(() => fs.rmSync(dir, { recursive: true, force: true }));
}

const feedRow = (over = {}) => ({ opportunityId: "f1", asset: "ETH", oracleKind: "chainlink", feedAddress: FEED, decimals: 8, deviationThresholdBp: 50, heartbeatS: 3600, pmmOpportunity: { venue: "v", maxFillUsd: "100000", gasCostUsd: "2" }, ...over });
const vaultRow = (over = {}) => ({ opportunityId: "v1", vaultSymbol: "wstETH", assetSymbol: "WETH", vaultAddress: VAULT, poolAddress: POOL, poolKind: "v3_slot0", dexPoolLiquidityUsd: "50000000", vaultInstantCapacityUsd: "1000000", maxFlashLoanUsd: "1500000", gasCostUsd: "5", ...over });
const marketRow = (over = {}) => ({ opportunityId: "m1", marketSymbol: "PT-X", sySymbol: "SY-X", marketAddress: MARKET, oracleAddress: PT_ORACLE, ytPriceInSy: "0.068", ptAmmLiquidityUsd: "25000000", ytAmmLiquidityUsd: "5000000", maxFlashLoanUsd: "500000", gasCostUsd: "5", ...over });
const SP = sqrtPriceX96FromRateWad(1_184_000_000_000_000_000n);
const lagHandlers = (headTsS) => (t, sel) => (t === FEED && sel === FN_LATEST_ROUND_DATA.selector ? round(320_000_000_000n, headTsS - 100n) : null);
const rebaseHandlers = (t, sel) => (t === VAULT ? u256(1_186_000_000_000_000_000n) : t === POOL && sel === FN_SLOT0.selector ? [true, abiEncode(FN_SLOT0.outTypes, [SP, 0n, 0n, 0n, 0n, 0n, true])] : null);
const pendleHandlers = (headTsS) => (t) => (t === MARKET ? u256(headTsS + 86_400n * 40n) : t === PT_ORACLE ? u256(942_000_000_000_000_000n) : null);

describe("P0: an armed L2 cycle with no L1-data-fee evidence never reaches the signer", () => {
  const EXECUTOR = A(0xe7e7);
  const BASE_WETH = E.WRAPPED_NATIVE_BY_CHAIN[8453];
  const SHARE = A(0x31);
  const ID = "rebase-base-susds-drip-02"; // the sample scan's Base plan
  const route = {
    chainId: 8453, path: "FLASH_STEPS", profitToken: BASE_WETH, minProfit: "1000", flashUsdMicroToRaw: "1000000000000",
    flash: { kind: "BALANCER", provider: A(0xba), loanToken: BASE_WETH, amount: "FROM_PLAN" },
    steps: [
      { kind: "uniV3ExactInputSingle", router: A(0x33), tokenIn: BASE_WETH, tokenOut: SHARE, fee: 100, recipient: "$EXECUTOR" },
      { kind: "erc4626Redeem", vault: SHARE, asset: BASE_WETH, receiver: "$EXECUTOR", owner: "$EXECUTOR" },
    ],
  };
  const PROBED = 1_000_000_000_000_000n; // the executor reports 0.001 ETH: above L2 execution gas, the L1 data fee is unknown
  const onCall = ({ to, data }) => {
    if (to !== EXECUTOR) return null;
    const minProfit = E.abiDecode(["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[6];
    return minProfit > PROBED ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [PROBED, minProfit]) } : { result: "0x" };
  };

  /** One real armed cycle on Base 8453 (real openOracleRebaseLive + signer against the mock EVM), as main() runs it. */
  async function armedBaseCycle(extraCtx = {}) {
    const dir = tempDir();
    const mock = createMockEvm({ chainId: 8453, executor: EXECUTOR, baseFeeWei: GWEI / 100n, onCall });
    try {
      const env = {
        ...armedEnv("ORACLE_REBASE", { keyFile: writeKeyFile(dir), chainId: 8453, executor: EXECUTOR, extra: { ORACLE_REBASE_SUBMIT_MODE_8453: "sequencer", ORACLE_REBASE_SEQUENCER_URLS_8453: SEQUENCER_URL } }),
        ORACLE_REBASE_EXECUTION_ROUTES_JSON: JSON.stringify({ [ID]: route }),
      };
      const cfg = buildConfig({ ...env, ORACLE_REBASE_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "s") });
      const breaker = createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => NOW_MS });
      const live = await openOracleRebaseLive({
        env, cfg, armedConfig: S.resolveLiveArming(env, oracleRebaseLiveSpec(env)).config, breaker,
        deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } }, now: () => NOW_MS,
      });
      try {
        const doc = await runCycle({ cfg, now: () => NOW_MS, cycle: 1, sample: true, breaker, rpcFor: () => null, lastAlerts: new Map(), rateHistory: new Map(), say: () => {}, live, ...extraCtx });
        return { doc, sequencerSends: mock.state.sequencerLog.length };
      } finally {
        live.close();
      }
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  }

  it("no evidence source (the CLI default): vetoed L2_L1_DATA_FEE_UNACCOUNTED, nothing signed or sent", async () => {
    const { doc, sequencerSends } = await armedBaseCycle();
    assert.equal(sequencerSends, 0, "nothing may reach the sequencer");
    assert.equal(doc.liveExecution.broadcast, 0);
    const ev = doc.oracleEvidenceGate.evaluations.find((e) => e.opportunityId === ID);
    assert.deepEqual([ev.status, ev.reason, ev.chainId], ["VETOED", "L2_L1_DATA_FEE_UNACCOUNTED", 8453]);
    assert.equal(doc.oracleEvidenceGate.acceptedIds.includes(ID), false);
    assert.ok(doc.liveExecution.planSkips.some((s) => s.id === `rebase_arb:${ID}` && s.reason === "LATENCY_GATE_NOT_ACCEPTED"));
  });

  it("control: the same cycle WITH L1-data-fee evidence below the probed profit still broadcasts once", async () => {
    const l2 = { chainId: 8453, gasUnits: 900_000n, baseFeePerGasWei: GWEI / 100n, l1DataFeeWei: 100_000_000_000_000n, nativeUsdMicro: 3_000_000_000n, minNetProfitUsdMicro: 1n };
    const { doc, sequencerSends } = await armedBaseCycle({ oracleEvidence: { byOpportunity: { [ID]: { l2 } } } });
    assert.equal(doc.liveExecution.broadcast, 1, JSON.stringify(doc.liveExecution.results));
    assert.equal(sequencerSends, 1);
  });
});

describe("P1: a lagging RPC head is our stale read, never an edge", () => {
  const scanAll = ({ file }, headTsS, nowMs = NOW_MS) => Promise.all([
    scanOracleLag({
      cfg: oracleLagConfigFromEnv({ ORACLE_LAG_FEEDS_FILE: file("feeds.json", [feedRow()]), ORACLE_LAG_REF_QUOTES_FILE: file("refs.json", { generatedAtMs: nowMs - 200, mids: { ETH: "3232" } }) }),
      rpc: mockRpc({ headTsS, handlers: lagHandlers(headTsS) }), nowMs,
    }),
    scanRebaseArb({ cfg: rebaseArbConfigFromEnv({ REBASE_ARB_VAULTS_FILE: file("vaults.json", [vaultRow()]) }), rpc: mockRpc({ headTsS, handlers: rebaseHandlers }), nowMs, rateHistory: new Map() }),
    scanPendleArb({ cfg: pendleArbConfigFromEnv({ PENDLE_ARB_MARKETS_FILE: file("markets.json", [marketRow()]) }), rpc: mockRpc({ headTsS, handlers: pendleHandlers(headTsS) }), nowMs }),
  ]);

  it("control: a live head yields one plan per scanner", () => withTmp(async (t) => {
    for (const scan of await scanAll(t, NOW_S - 12n)) assert.deepEqual([scan.status, scan.plans.length], ["OK", 1], scan.scanner);
  }));

  it("a head two hours behind the local clock: every scanner reports ERROR STALE_HEAD and emits no plan", () => withTmp(async (t) => {
    for (const scan of await scanAll(t, NOW_S - 7_200n)) {
      assert.deepEqual([scan.status, scan.error, scan.plans.length, scan.results.length], ["ERROR", "STALE_HEAD", 0, 0], scan.scanner);
      assert.match(scan.summary.detail, /RPC lagging or sequencer down/);
    }
  }));

  it("a head far ahead of the local clock (one clock is wrong) refuses too; the default bound is 30 s", () => withTmp(async (t) => {
    for (const scan of await scanAll(t, NOW_S + 3_600n)) assert.deepEqual([scan.status, scan.error, scan.plans.length], ["ERROR", "HEAD_AHEAD_OF_CLOCK", 0], scan.scanner);
    for (const scan of await scanAll(t, NOW_S - 31n)) assert.equal(scan.error, "STALE_HEAD", scan.scanner);
    for (const scan of await scanAll(t, NOW_S - 30n)) assert.equal(scan.status, "OK", scan.scanner);
  }));

  it("assertHeadLive: exact boundaries, small forward skew tolerated, junk refused", () => {
    const head = (ts) => ({ number: 7n, timestampS: ts });
    assert.equal(assertHeadLive(head(NOW_S - 30n), NOW_MS, 30_000n).number, 7n);
    assert.throws(() => assertHeadLive(head(NOW_S - 30n), NOW_MS + 1, 30_000n), /STALE_HEAD/);
    assert.equal(assertHeadLive(head(NOW_S + HEAD_MAX_AHEAD_MS / 1_000n), NOW_MS, 30_000n).number, 7n, "a block a few seconds ahead of the PC clock is live");
    assert.throws(() => assertHeadLive(head(NOW_S + HEAD_MAX_AHEAD_MS / 1_000n + 1n), NOW_MS, 30_000n), /HEAD_AHEAD_OF_CLOCK/);
    for (const [h, now] of [[head(0n), NOW_MS], [{ number: 7n, timestampS: 1_800_000_000 }, NOW_MS], [null, NOW_MS], [head(NOW_S), Number.NaN], [head(NOW_S), 0]]) {
      assert.throws(() => assertHeadLive(h, now, 30_000n), /INVALID_HEAD/);
    }
  });

  it("ORACLE_LAG_MAX_HEAD_AGE_MS is read from env and bounded", () => {
    assert.equal(oracleLagConfigFromEnv({}).maxHeadAgeMs, 30_000n);
    assert.equal(oracleLagConfigFromEnv({ ORACLE_LAG_MAX_HEAD_AGE_MS: "5000" }).maxHeadAgeMs, 5_000n);
    assert.throws(() => oracleLagConfigFromEnv({ ORACLE_LAG_MAX_HEAD_AGE_MS: "abc" }), /ORACLE_LAG_MAX_HEAD_AGE_MS/);
  });
});

describe("latency: head and reads in one Multicall3 round trip", () => {
  const items = [{ target: FEED, fn: FN_LATEST_ROUND_DATA, args: [] }];
  const handlers = lagHandlers(NOW_S);

  it("fast path: ONE eth_call at latest returns the head and the same replies as the two-step path", async () => {
    const fast = mockRpc({ headNumber: 4_242n, handlers });
    const a = await callManyWithHead(fast, items, { chainId: 1 });
    assert.deepEqual(fast.log, ["eth_call@latest"]);
    assert.deepEqual([a.head.number, a.head.timestampS], [4_242n, NOW_S]);
    const slow = mockRpc({ headNumber: 4_242n, handlers });
    const b = await callManyWithHead(slow, items, { chainId: 42161 });
    assert.deepEqual(slow.log, ["eth_getBlockByNumber", "eth_call@0x1092"], "Arbitrum: block.number is the L1 block, so the head comes from eth_getBlockByNumber");
    assert.deepEqual([b.head.number, b.head.timestampS], [4_242n, NOW_S]);
    assert.deepEqual(a.replies, b.replies);
  });

  it("a Multicall3 without the head calls falls back once, then goes straight to the two-step path", async () => {
    const rpc = mockRpc({ mcHead: false, handlers });
    const first = await callManyWithHead(rpc, items, { chainId: 1 });
    assert.deepEqual(rpc.log, ["eth_call@latest", "eth_getBlockByNumber", "eth_call@0x64"]);
    assert.equal(first.replies[0].ok, true);
    rpc.log.length = 0;
    await callManyWithHead(rpc, items, { chainId: 1 });
    assert.deepEqual(rpc.log, ["eth_getBlockByNumber", "eth_call@0x64"]);
  });

  it("a batch too large for one aggregate3 keeps the block-pinned two-step path", async () => {
    const rpc = mockRpc({ handlers });
    const many = Array.from({ length: 9 }, () => items[0]);
    const out = await callManyWithHead(rpc, many, { chainId: 1, chunkSize: 10 });
    assert.equal(rpc.log[0], "eth_getBlockByNumber");
    assert.ok(rpc.log.slice(1).every((l) => l === "eth_call@0x64"));
    assert.equal(out.replies.length, 9);
  });

  it("each scanner now costs one RPC round trip (was two)", () => withTmp(async ({ file }) => {
    const lag = mockRpc({ handlers });
    await scanOracleLag({ cfg: oracleLagConfigFromEnv({ ORACLE_LAG_FEEDS_FILE: file("feeds.json", [feedRow()]), ORACLE_LAG_REF_QUOTES_FILE: file("refs.json", { generatedAtMs: NOW_MS - 200, mids: { ETH: "3232" } }) }), rpc: lag, nowMs: NOW_MS });
    const reb = mockRpc({ handlers: rebaseHandlers });
    await scanRebaseArb({ cfg: rebaseArbConfigFromEnv({ REBASE_ARB_VAULTS_FILE: file("vaults.json", [vaultRow()]) }), rpc: reb, nowMs: NOW_MS, rateHistory: new Map() });
    const pen = mockRpc({ handlers: pendleHandlers(NOW_S) });
    await scanPendleArb({ cfg: pendleArbConfigFromEnv({ PENDLE_ARB_MARKETS_FILE: file("markets.json", [marketRow()]) }), rpc: pen, nowMs: NOW_MS });
    for (const rpc of [lag, reb, pen]) assert.deepEqual(rpc.log, ["eth_call@latest"]);
  }));
});

describe("P1: the reference must be the newer side", () => {
  const cl = (updatedAt) => ({ answer: 320_000_000_000n, decimals: 8, roundId: 100n, answeredInRound: 100n, updatedAt });
  const py = (publishTime) => ({ price: 317_440_000_000n, conf: 150_000_000n, expo: -8, publishTime }); // -80 bp
  const build = (over) => buildOracleLagEvidence({ nowS: NOW_S, deviationBps: 50n, heartbeatS: 3_600n, maxPythAgeS: 5n, ...over });

  it("evidence: Pyth published BEFORE the Chainlink update is refused REFERENCE_OLDER_THAN_ORACLE", () => {
    const ev = build({ chainlink: cl(NOW_S - 1n), pyth: py(NOW_S - 4n) });
    assert.deepEqual([ev.verified, ev.oracleLagDetected, ev.stale, ev.reason], [false, false, true, "REFERENCE_OLDER_THAN_ORACLE"]);
    assert.equal(ev.pyth, null, "an unverified record carries no feed payload");
    const dex = build({ chainlink: cl(NOW_S - 1n), dexSpot: { priceWad: 3_174_400_000_000_000_000_000n, publishTime: NOW_S - 4n } });
    assert.equal(dex.reason, "REFERENCE_OLDER_THAN_ORACLE");
  });

  it("control: a reference at or after the Chainlink update still qualifies", () => {
    for (const pub of [NOW_S - 1n, NOW_S]) {
      const ev = build({ chainlink: cl(NOW_S - 1n), pyth: py(pub) });
      assert.deepEqual([ev.verified, ev.oracleLagDetected, ev.reason], [true, true, "ORACLE_LAG_DEVIATION"]);
    }
  });

  it("watcher: a Hermes reference published before the on-chain update skips REF_OLDER_THAN_ORACLE", () => {
    const [base] = sampleOracleLagInputs(NOW_MS); // executable; oracle updated at nowS - 420
    const updatedAtS = base.oracle.updatedAtS;
    assert.equal(evaluateOracleLagOpportunity(base).executable, true);
    const older = evaluateOracleLagOpportunity({ ...base, refPublishTimeS: updatedAtS - 1n });
    assert.deepEqual([older.executable, older.skipReason], [false, "REF_OLDER_THAN_ORACLE"]);
    assert.equal(evaluateOracleLagOpportunity({ ...base, refPublishTimeS: updatedAtS }).executable, true);
  });
});

describe("P1: Hermes freshness is the publisher's publish_time, not our receipt time", () => {
  class FakeWs {
    constructor() { FakeWs.last = this; this.h = {}; }
    addEventListener(type, fn) { this.h[type] = fn; }
    send() {}
    close() {}
  }
  const id = "ff".repeat(32);
  const open = () => {
    const stream = createLiveRefPriceStreamAdapter({ url: "wss://hermes.example.invalid/ws", protocol: "pyth_hermes", priceIdToSymbol: { [id]: "ETH" }, WebSocketImpl: FakeWs, nowMs: () => NOW_MS, env: {} });
    FakeWs.last.h.open();
    return stream;
  };
  const frame = (price) => ({ data: JSON.stringify({ type: "price_update", price_feed: { id, price: { price: "320000000000", conf: "100000000", expo: -8, ...price } } }) });
  const fresh = (stream) => stream.getFreshMids({ nowMs: NOW_MS, maxAgeMs: 15_000n }).mids;

  it("a six-hour-old price replayed on connect is not a fresh mid", () => {
    const stream = open();
    FakeWs.last.h.message(frame({ publish_time: Number(NOW_S) - 6 * 3_600 }));
    assert.deepEqual(Object.keys(fresh(stream)), []);
    stream.close();
  });

  it("a frame with no usable publish_time is rejected", () => {
    const stream = open();
    for (const p of [{}, { publish_time: "soon" }, { publish_time: 0 }, { publish_time: 1.5 }]) FakeWs.last.h.message(frame(p));
    assert.deepEqual(Object.keys(fresh(stream)), []);
    assert.equal(stream.stats().rejectedFrames, 4);
    stream.close();
  });

  it("control: a current price is fresh and carries its publish time; 17 s old is past the 15 s bound", () => {
    const stream = open();
    FakeWs.last.h.message(frame({ publish_time: Number(NOW_S) - 16 }));
    assert.equal(fresh(stream).ETH.publishTimeS, NOW_S - 16n, "16 s: inside maxAgeMs plus the 1 s publish_time resolution");
    FakeWs.last.h.message(frame({ publish_time: Number(NOW_S) - 17 }));
    assert.deepEqual(Object.keys(fresh(stream)), []);
    stream.close();
  });

  it("pyth_hermes refuses to start incomplete instead of degrading to the fallback feed", () => {
    const hl = { ORACLE_LAG_HL_INFO_URL: "https://api.example.invalid/info" };
    assert.throws(() => oracleLagConfigFromEnv({ ...hl, ORACLE_LAG_WS_PROTOCOL: "pyth_hermes" }), /BAD_CONFIG.*needs ORACLE_LAG_WS_URL/);
    assert.throws(() => oracleLagConfigFromEnv({ ...hl, ORACLE_LAG_WS_PROTOCOL: "pyth_hermes", ORACLE_LAG_WS_URL: "wss://hermes.example.invalid/ws" }), /BAD_CONFIG.*needs ORACLE_LAG_WS_PRICE_IDS_JSON/);
    const ok = oracleLagConfigFromEnv({ ORACLE_LAG_WS_PROTOCOL: "pyth_hermes", ORACLE_LAG_WS_URL: "wss://hermes.example.invalid/ws", ORACLE_LAG_WS_PRICE_IDS_JSON: JSON.stringify({ [`0x${id}`]: "ETH" }) });
    assert.equal(ok.wsProtocol, "pyth_hermes");
    assert.equal(oracleLagConfigFromEnv({ ORACLE_LAG_WS_PROTOCOL: "pyth_hermes", ORACLE_LAG_ENABLED: "0" }).enabled, false, "a disabled scanner is not validated");
    assert.equal(oracleLagConfigFromEnv({}).wsProtocol, "hyperliquid_allmids", "the default protocol needs no stream");
  });
});

describe("unit safety on the scanner reads", () => {
  it("P1: a failed decimals() read is INVALID_ORACLE_DECIMALS, never an assumed 8", () => withTmp(async ({ file }) => {
    const cfg = oracleLagConfigFromEnv({ ORACLE_LAG_FEEDS_FILE: file("feeds.json", [feedRow({ decimals: undefined })]), ORACLE_LAG_REF_QUOTES_FILE: file("refs.json", { generatedAtMs: NOW_MS - 200, mids: { ETH: "3200" } }) });
    // an 18-decimal feed at exactly the reference price: no edge exists
    const scan = await scanOracleLag({ cfg, nowMs: NOW_MS, rpc: mockRpc({ handlers: (t, sel) => (t === FEED && sel === FN_LATEST_ROUND_DATA.selector ? round(3_200n * 10n ** 18n, NOW_S - 100n) : null) }) });
    assert.deepEqual([scan.status, scan.plans.length, scan.results[0].skipReason], ["OK", 0, "INVALID_ORACLE_DECIMALS"]);
  }));

  it("P2: V2 pool with the vault as token1 reads each token's own decimals", () => withTmp(async ({ file }) => {
    // token0 = USDC (6 dec) reserve 1,000,000; token1 = vault share (18 dec) reserve 900,000 -> 1.1111 asset per share
    const r0 = 1_000_000n * 10n ** 6n;
    const r1 = 900_000n * 10n ** 18n;
    const cfg = rebaseArbConfigFromEnv({ REBASE_ARB_VAULTS_FILE: file("vaults.json", [vaultRow({ poolKind: "v2_reserves", vaultIsToken0: false, token0Decimals: 6, token1Decimals: 18 })]) });
    const scan = await scanRebaseArb({
      cfg, nowMs: NOW_MS, rateHistory: new Map(),
      rpc: mockRpc({ handlers: (t, sel) => (t === VAULT ? u256(1_111_111_111_111_111_111n) : t === POOL && sel === FN_GET_RESERVES.selector ? [true, abiEncode(FN_GET_RESERVES.outTypes, [r0, r1, 0n])] : null) }),
    });
    assert.equal(scan.status, "OK", scan.summary?.detail);
    assert.equal(scan.results[0].poolRateWad, 1_111_111_111_111_111_111n);
    assert.deepEqual([scan.plans.length, scan.results[0].skipReason], [0, "NO_RATE_DISLOCATION"]);
  }));

  it("P2: a failed PT oracle read never falls back to the static ptPriceInSy", () => withTmp(async ({ file }) => {
    const run = (row, ptOracleAnswers) => scanPendleArb({
      cfg: pendleArbConfigFromEnv({ PENDLE_ARB_MARKETS_FILE: file("markets.json", [row]) }), nowMs: NOW_MS,
      rpc: mockRpc({ handlers: (t) => (t === MARKET ? u256(NOW_S + 86_400n * 40n) : t === PT_ORACLE && ptOracleAnswers ? u256(942_000_000_000_000_000n) : null) }),
    });
    const failed = await run(marketRow({ ptPriceInSy: "0.920" }), false);
    assert.deepEqual([failed.plans.length, failed.results.map((r) => r.skipReason)], [0, ["INVALID_PT_PRICE", "INVALID_PT_PRICE"]]);
    const read = await run(marketRow({ ptPriceInSy: "0.920" }), true);
    assert.equal(read.results[0].ptPriceInSyWad, 942_000_000_000_000_000n, "the on-chain read wins over the static value");
    const staticOnly = await run(marketRow({ oracleAddress: undefined, ptPriceInSy: "0.920" }), false);
    assert.equal(staticOnly.results[0].ptPriceInSyWad, 920_000_000_000_000_000n, "no oracle configured: the operator's static price is still the documented source");
  }));
});

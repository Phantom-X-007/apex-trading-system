// W69 (Lane B): PR #808 follow-ups for oracle_rebase_bot oracle-lag simulation & live-input evidence:
//   1. Fast-chain SIM_BLOCK_STALE coalescing: attest the latest head across >= 2 distinct providers, then run the
//      oracle aggregate3 read and the V3 executor simulation pinned to that same block hash in parallel (without
//      relaxing maxBlockLag = 0; genuinely stale fixtures still refuse).
//   2. Forward plan.minBlockNumber (the attested block) through buildOracleRebaseLivePlans to the live signer / bundle
//      so a lagging signer endpoint cannot simulate or land a bundle on an earlier block.
//   3. Strict XOR refusedReason guard: neither oracle evidence nor simulation evidence may carry both evidence and
//      refusedReason, or neither.
//   4. Strict revert & return-data check: simulation succeeds only on an explicit non-reverted status with well-formed
//      return data; data-less reverts, empty, partial, or undecodable results refuse with named codes.
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import * as S from "../../oracle_lag_sim_evidence.mjs";
import * as L from "../../oracle_lag_live_inputs.mjs";
import * as R from "../../oracle_rebase_runner.mjs";
import * as P from "../../oracle_rebase_live_plans.mjs";
import * as RS from "../../rpc_safety.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import * as Signer from "../../../keepers_evm/evm_live_signer.mjs";
import { armedEnv, createMockEvm as createMockEvmAt, tempDir, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const q = (n) => `0x${BigInt(n).toString(16)}`;
const word = (addr) => `0x${addr.slice(2).padStart(64, "0")}`;
const hashOf = (n) => `0x${BigInt(n).toString(16).padStart(64, "a")}`;

const EXECUTOR = A(0xe7e7);
const OPERATOR = A(0x0b0b);
const FEED = A(0x1111);
const USDC = A(0x41);
const WETH = E.WRAPPED_NATIVE_BY_CHAIN[1];
const WSTETH = A(0x31);
const BLOCK = 100n;
const TS = 1_800_000_000n;
const TRUE_S = TS + 2n;
const NOW_MS = Number(TRUE_S * 1_000n);
const GWEI = 1_000_000_000n;
const PROFIT = 50_000_000n; // 50 USDC
const ID = "eth-lag";
const PRICE_ID = "ff".repeat(32);
const SEL_OPERATOR = Signer.functionSelector("operator()");
const BATCH_IN = [`${E.STEP_TUPLE}[]`, "address", "uint256"];

const batchRoute = (over = {}) => ({
  chainId: 1, path: "BATCH_STEPS", profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "250000",
  steps: [
    { kind: "psmSellGem", psm: A(0x43), gem: USDC, outToken: A(0x42), usr: "$EXECUTOR", amountIn: "100000000000" },
    { kind: "curveExchange", pool: A(0x44), i: 1, j: 0, tokenIn: A(0x42), tokenOut: USDC },
  ],
  ...over,
});
const wethBatchRoute = () => ({
  chainId: 1, path: "BATCH_STEPS", profitToken: WETH, minProfit: "1000000000000000",
  steps: [
    { kind: "uniV3ExactInputSingle", router: A(0x33), tokenIn: WETH, tokenOut: WSTETH, fee: 100, recipient: "$EXECUTOR", amountIn: "100000000000000000" },
    { kind: "erc4626Redeem", vault: WSTETH, asset: WETH, receiver: "$EXECUTOR", owner: "$EXECUTOR" },
  ],
});

const ENV = {
  ORACLE_REBASE_EXECUTOR_V3_ADDRESS_1: EXECUTOR,
  ORACLE_REBASE_NATIVE_USD: "3000",
  ORACLE_REBASE_EXECUTION_ROUTES_JSON: JSON.stringify({ [ID]: batchRoute() }),
};
const revertErr = (sig, args = []) => new RS.RpcAnswerError("execution reverted", 3, E.encodeV3Error(sig, args));

function executorAnswer({ from, data }, { operator = OPERATOR, actual = PROFIT, probeError = null, exactResult = "0x", exactError = null } = {}) {
  if (from !== operator) throw revertErr("Unauthorized()");
  const [, , minProfit] = E.abiDecode(BATCH_IN, `0x${data.slice(10)}`);
  if (minProfit === Signer.MAX_UINT256) {
    if (probeError) throw probeError;
    throw revertErr("InsufficientProfit(uint256,uint256)", [actual, Signer.MAX_UINT256]);
  }
  if (exactError) throw exactError;
  return exactResult;
}

class FakeWs {
  static onCreate = null;
  constructor() { this.h = {}; setImmediate(() => FakeWs.onCreate?.(this)); }
  addEventListener(type, fn) { this.h[type] = fn; }
  send() {}
  close() {}
  emit(pub) {
    this.h.message?.({
      data: JSON.stringify({
        type: "price_update",
        price_feed: { id: PRICE_ID, price: { price: "322000000000", conf: "100000000", expo: -8, publish_time: Number(pub) } },
      }),
    });
  }
}

describe("1. Fast-chain SIM_BLOCK_STALE coalescing (latest attested head, parallel oracle + sim, maxBlockLag=0 intact)", () => {
  /**
   * Sub-second block chain transport:
   *   - scanOracleLag sees block 100 (TS).
   *   - By the time evidence/simulation starts, the canonical chain has advanced to block 101 (TS + 1).
   *   - As soon as both providers answer their latest header for 101 (before Round 2 eth_calls arrive), the chain
   *     advances AGAIN to block 102 (TS + 2)! Both providers still serve canonical history by blockHash / number.
   *   - Optional `lagHostBAt`: pins provider B's head at that block (cannot serve newer blocks) to model a genuinely
   *     stale/lagging provider where head > attested block.
   */
  function fastChainTransport({ lagHostBAt = null, blockTimestampOffsetS = 0n } = {}) {
    let chainHead = BLOCK; // starts at 100 for scanOracleLag
    let scanDone = false;
    let latestHeadersServed = 0;
    const timeline = [];
    const blockObj = (n) => ({
      number: q(n),
      hash: hashOf(n),
      timestamp: q(TS + (n - BLOCK) + blockTimestampOffsetS),
      baseFeePerGas: q(GWEI),
    });
    const hostHead = (host) => (lagHostBAt !== null && host.startsWith("b.") && chainHead > lagHostBAt ? lagHostBAt : chainHead);
    const numFromTag = (tag) => {
      if (tag === "latest" || tag === undefined) return null;
      if (typeof tag === "string" && tag.startsWith("0x")) return BigInt(tag);
      if (tag && typeof tag === "object" && typeof tag.blockHash === "string") {
        for (let n = BLOCK; n <= chainHead + 2n; n++) if (hashOf(n) === tag.blockHash.toLowerCase()) return n;
        return -1n;
      }
      return null;
    };

    const fetchImpl = async (url, init) => {
      const host = new URL(url).hostname;
      const body = JSON.parse(init.body);
      const [p0, p1] = body.params ?? [];
      const curHead = hostHead(host);
      const reply = (payload) => ({ ok: true, status: 200, headers: { get: () => null }, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, ...payload }) });

      try {
        if (body.method === "eth_chainId") return reply({ result: "0x1" });
        if (body.method === "eth_blockNumber") {
          timeline.push(`${host}:eth_blockNumber:${curHead}`);
          return reply({ result: q(curHead) });
        }
        if (body.method === "eth_getBlockByNumber") {
          const reqN = p0 === "latest" ? curHead : BigInt(p0);
          timeline.push(`${host}:getBlock:${p0}->${reqN <= curHead ? reqN : "null"}`);
          if (reqN > curHead) return reply({ result: null });
          const out = blockObj(reqN);
          if (p0 === "latest" && scanDone) {
            latestHeadersServed += 1;
            // Sub-second chain advances to 102 right after Round 1 header reads complete, before Round 2 calls run!
            if (latestHeadersServed === 2 && chainHead === BLOCK + 1n) chainHead = BLOCK + 2n;
          }
          return reply({ result: out });
        }
        const at = body.method === "eth_call" || body.method === "eth_estimateGas" ? p1 : null;
        const targetN = numFromTag(at) ?? curHead;
        if (targetN < 0n || targetN > curHead) {
          throw new RS.RpcAnswerError("header not found", -32000);
        }
        if (p0?.to?.toLowerCase() === EXECUTOR) {
          timeline.push(`${host}:${body.method}:executor@${targetN}`);
          if (p0.data === SEL_OPERATOR) return reply({ result: word(OPERATOR) });
          const ret = executorAnswer(p0);
          return reply({ result: body.method === "eth_estimateGas" ? q(300_000n) : ret });
        }
        // #816 round 8: the simulation's pin check (a direct Multicall3.getBlockNumber at the pinned hash)
        if (p0?.data === RS.FN_MC_GET_BLOCK_NUMBER.selector) return reply({ result: RS.abiEncode(["uint256"], [targetN]) });
        // Multicall3 aggregate3 (scanOracleLag at latest=100, then evidence at pinned hash)
        timeline.push(`${host}:mc3@${p1 === "latest" ? `latest(${targetN})` : targetN}`);
        const [items] = RS.abiDecode(RS.FN_AGGREGATE3.inTypes, `0x${p0.data.slice(10)}`);
        const encoded = RS.abiEncode(RS.FN_AGGREGATE3.outTypes, [items.map(([target, , data]) => {
          const sel = data.slice(0, 10);
          if (target === RS.MULTICALL3_ADDRESS) {
            return [true, RS.abiEncode(["uint256"], [sel === RS.FN_MC_GET_BLOCK_NUMBER.selector ? targetN : TS + (targetN - BLOCK) + blockTimestampOffsetS])];
          }
          if (target !== FEED.toLowerCase()) return [false, "0x"];
          return sel === RS.FN_DECIMALS.selector
            ? [true, RS.abiEncode(["uint8"], [8n])]
            : [true, RS.abiEncode(RS.FN_LATEST_ROUND_DATA.outTypes, [5n, 320_000_000_000n, TS - 30n, TS - 30n, 5n])];
        })]);
        if (!scanDone && p1 === "latest") {
          scanDone = true;
          // Fast chain advances from 100 -> 101 as soon as scanOracleLag finishes, before evidence/sim begins!
          chainHead = BLOCK + 1n;
        }
        return reply({ result: encoded });
      } catch (e) {
        if (!(e instanceof RS.RpcAnswerError)) throw e;
        return reply({ error: { code: e.code, message: e.message, data: e.data } });
      }
    };
    return { fetchImpl, timeline };
  }

  async function runFastOnce(opts = {}) {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-fast-chain-"));
    try {
      const feeds = path.join(dir, "feeds.json");
      fs.writeFileSync(feeds, JSON.stringify([{
        opportunityId: ID, asset: "ETH", oracleKind: "chainlink", feedAddress: FEED, decimals: 8,
        deviationThresholdBp: 50, heartbeatS: 3600, pmmOpportunity: { venue: "pmm", maxFillUsd: "100000", gasCostUsd: "2" },
      }]));
      const transport = fastChainTransport(opts);
      FakeWs.onCreate = (ws) => { ws.h.open?.(); ws.emit(TS - 1n); ws.emit(TRUE_S - 1n); };
      const code = await R.main(["--once", "--state-dir", dir], {
        env: {
          ORACLE_REBASE_LIVE_ARMED: "0",
          ORACLE_LAG_RPC_URLS: "https://a.lag.invalid,https://b.lag.invalid",
          ORACLE_LAG_FEEDS_FILE: feeds,
          ORACLE_LAG_WS_URL: "wss://hermes.example.invalid/ws",
          ORACLE_LAG_WS_PROTOCOL: "pyth_hermes",
          ORACLE_LAG_WS_PRICE_IDS_JSON: JSON.stringify({ [`0x${PRICE_ID}`]: "ETH" }),
          ...ENV,
        },
        loadDotenv: false,
        now: () => NOW_MS,
        stdout: { write: () => {} },
        fetchImpl: transport.fetchImpl,
        WebSocketImpl: FakeWs,
        onceWitnessTimeoutMs: 500,
        onceWitnessPollMs: 5,
      });
      const status = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
      return {
        code,
        status,
        timeline: transport.timeline,
        lat: status.nextgenPendlePythGate.evaluations.find((e) => e.opportunityId === ID),
      };
    } finally {
      FakeWs.onCreate = null;
      fs.rmSync(dir, { recursive: true, force: true });
    }
  }

  it("honest fast-chain fixture (head advances 100 -> 101 -> 102 across phases) coalesces onto attested head 101 in parallel and produces evidence", async () => {
    const { code, status, timeline, lat } = await runFastOnce();
    assert.equal(code, 0);
    assert.equal(status.scanners.oracle_lag.summary.blockNumber, "100", "scan ran at block 100");
    assert.equal(status.oracleEvidenceVerdicts[ID].qualified, true);
    const simEntry = status.simulationEvidence.byOpportunity[ID];
    assert.equal(simEntry.refusedReason, undefined, JSON.stringify(simEntry));
    assert.equal(simEntry.simulation.blockNumber, "101", "coalesced onto latest attested head 101");
    assert.equal(simEntry.simulation.blockHash, hashOf(101n));
    assert.equal(simEntry.simulation.headBlock, "101");
    assert.deepEqual([lat.accepted, lat.oraclePassed, lat.revmGateVerified, lat.reasons], [true, true, true, []]);
    // Verify oracle mc3 read and executor simulation calls were both pinned to block 101
    assert.ok(timeline.includes("a.lag.invalid:mc3@101") && timeline.includes("b.lag.invalid:mc3@101"));
    assert.ok(timeline.includes("a.lag.invalid:eth_call:executor@101") && timeline.includes("b.lag.invalid:eth_call:executor@101"));
  });

  it("genuinely stale fixtures still refuse (maxBlockLag=0 is never relaxed)", async () => {
    // Provider A is at head 101 while Provider B is stuck at 100 (cannot attest 101): only 100 is attested by >=2
    // providers, while A's head on that chain is already 101 -> SIM_BLOCK_STALE!
    const staleLag = await runFastOnce({ lagHostBAt: BLOCK });
    assert.equal(staleLag.lat.accepted, false);
    assert.equal(staleLag.status.simulationEvidence.byOpportunity[ID].refusedReason, "SIM_BLOCK_STALE");
    assert.equal(staleLag.status.simulationEvidence.byOpportunity[ID].simulation, undefined);
  });
});

describe("2. Forward plan.minBlockNumber (attested block) to signer/bundle", () => {
  it("stamps attested blockNumber as minBlockNumber on the plan, forwards it in buildOracleRebaseLivePlans, refuses a lagging signer head, and targets > minBlockNumber", async () => {
    const ATTESTED_BLOCK = 20_000_005n;
    const scan = {
      scanner: "oracle_lag",
      chainId: 1,
      summary: { blockNumber: ATTESTED_BLOCK - 1n, blockTimestampS: TS - 1n },
      plans: [{
        kind: "ORACLE_LAG_PRESTAGE_PLAN", scanner: "oracle_lag", opportunityId: ID,
        asset: "ETH", chain: "ethereum", chainId: 1,
        grossProfitUsdMicro: 80_000_000n, totalCostUsdMicro: 10_000_000n, netProfitUsdMicro: 70_000_000n,
      }],
    };
    const evidence = {
      byOpportunity: {
        [ID]: {
          oracle: {
            chainlink: { roundId: 5n, answer: 320_000_000_000n, updatedAt: TS - 30n, answeredInRound: 5n, decimals: 8 },
            pyth: { price: 322_000_000_000n, conf: 100_000_000n, expo: -8, publishTime: TS - 1n },
            nowS: TS, deviationBps: 50n, heartbeatS: 3_600n,
          },
          provenance: {
            chainlink: {
              source: "onchain_multicall3", chainId: 1, feedAddress: FEED,
              blockNumber: ATTESTED_BLOCK, blockHash: hashOf(ATTESTED_BLOCK), blockTimestampS: TS,
              providers: ["a.example", "b.example"],
            },
          },
        },
      },
    };
    const { planVerdicts } = R.attachOracleEvidenceToScans({ scans: [scan], evidence });
    const gated = R.applyOracleRebaseEvidenceGates({
      candidates: R.oracleRebaseCandidates([scan]),
      scans: [scan],
      evidence,
      planVerdicts,
    });
    assert.equal(gated.accepted.length, 1);
    assert.equal(gated.accepted[0].plan.minBlockNumber, ATTESTED_BLOCK, "qualified plan carries attested minBlockNumber");

    const routes = P.loadOracleRebaseRoutes({ ORACLE_REBASE_EXECUTION_ROUTES_JSON: JSON.stringify({ [ID]: wethBatchRoute() }) });
    const built = P.buildOracleRebaseLivePlans({
      accepted: gated.accepted,
      routes,
      executorByChain: new Map([[1, EXECUTOR]]),
      nativeUsdMicro: 3_000_000_000n,
    });
    assert.equal(built.plans.length, 1);
    assert.equal(built.plans[0].minBlockNumber, ATTESTED_BLOCK, "built V3 plan forwards minBlockNumber to the signer");

    // End-to-end signer check: head at ATTESTED_BLOCK - 1 refuses HEAD_BEHIND_PLAN (0 bundles); head at ATTESTED_BLOCK targets ATTESTED_BLOCK + 1
    const dir = tempDir();
    const v3Mock = ({ to, data }) => {
      if (to !== EXECUTOR) return null;
      if (data.slice(0, 10) !== E.V3_SELECTORS.executeBatchSteps) return { revert: E.encodeV3Error("Unauthorized()") };
      const [, , minProfit] = E.abiDecode(BATCH_IN, `0x${data.slice(10)}`);
      return minProfit > 20_000_000_000_000_000n
        ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [20_000_000_000_000_000n, minProfit]) }
        : { result: "0x" };
    };
    try {
      const keyFile = writeKeyFile(dir);
      const env = {
        ...armedEnv("ORACLE_REBASE", { keyFile, executor: EXECUTOR }),
        ORACLE_REBASE_EXECUTION_ROUTES_JSON: JSON.stringify({ [ID]: wethBatchRoute() }),
      };
      const cfg = R.buildConfig({ ...env, ORACLE_REBASE_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "s") });
      const lagMock = createMockEvmAt({ now: () => NOW_MS, headNumber: Number(ATTESTED_BLOCK - 1n), executor: EXECUTOR, onCall: v3Mock });
      const liveBehind = await R.openOracleRebaseLive({
        env, cfg, armedConfig: Signer.resolveLiveArming(env, P.oracleRebaseLiveSpec(env)).config,
        breaker: RS.createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => NOW_MS }),
        deps: { live: { fetchImpl: lagMock.fetchImpl, lockDir: path.join(dir, "l1"), haltFiles: [] } }, now: () => NOW_MS,
      });
      const resBehind = await liveBehind.execute({ accepted: gated.accepted });
      liveBehind.close();
      assert.equal(resBehind.broadcast, 0);
      assert.equal(resBehind.results[0].outcome, "STALE_HEAD");
      assert.match(resBehind.results[0].reason, /HEAD_BEHIND_PLAN/);
      assert.equal(lagMock.state.relayLog.length, 0, "never signs or sends on a block earlier than minBlockNumber");

      const okMock = createMockEvmAt({ now: () => NOW_MS, headNumber: Number(ATTESTED_BLOCK), executor: EXECUTOR, onCall: v3Mock });
      const cfg2 = R.buildConfig({ ...env, ORACLE_REBASE_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "s2") });
      const liveAt = await R.openOracleRebaseLive({
        env, cfg: cfg2, armedConfig: Signer.resolveLiveArming(env, P.oracleRebaseLiveSpec(env)).config,
        breaker: RS.createCircuitBreaker({ stateDir: cfg2.stateDir, ...cfg2.breaker, now: () => NOW_MS }),
        deps: { live: { fetchImpl: okMock.fetchImpl, lockDir: path.join(dir, "l2"), haltFiles: [] } }, now: () => NOW_MS,
      });
      const resAt = await liveAt.execute({ accepted: gated.accepted });
      liveAt.close();
      assert.equal(resAt.broadcast, 1);
      const bundleBlocks = okMock.state.relayLog.filter((e) => e.method === "eth_sendBundle").map((e) => BigInt(e.params[0].blockNumber));
      assert.ok(bundleBlocks.length >= 1 && bundleBlocks.every((b) => b > ATTESTED_BLOCK), `bundle blocks ${bundleBlocks} must all be > ${ATTESTED_BLOCK}`);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

describe("3. refusedReason XOR guard (never both evidence and refusedReason, never neither)", () => {
  const goodOracle = {
    chainlink: { roundId: 5n, answer: 320_000_000_000n, updatedAt: TS - 30n, answeredInRound: 5n, decimals: 8 },
    pyth: { price: 322_000_000_000n, conf: 100_000_000n, expo: -8, publishTime: TS - 1n },
    nowS: TS, deviationBps: 50n, heartbeatS: 3_600n,
  };
  const goodSim = {
    schema: S.SIM_EVIDENCE_SCHEMA, simEngine: "local_eth_call", simReverted: false,
    gasUsed: 300_000n, gasPriceWei: GWEI, grossProfitWei: 20_000_000_000_000_000n,
    blockNumber: BLOCK, blockHash: hashOf(BLOCK), headBlock: BLOCK, simTsMs: NOW_MS,
    providers: ["a.example", "b.example"], from: OPERATOR, to: EXECUTOR,
  };

  it("oracle evidence rejects both { oracle, refusedReason } and empty {} entries fail-closed", () => {
    for (const bad of [
      { oracle: goodOracle, refusedReason: "ONCHAIN_HEAD_STALE" },
      {},
      { oracle: null, refusedReason: null },
      { refusedReason: "" },
    ]) {
      const scan = {
        scanner: "oracle_lag", chainId: 1, summary: { blockNumber: BLOCK, blockTimestampS: TS },
        plans: [{ kind: "ORACLE_LAG_PRESTAGE_PLAN", opportunityId: ID, asset: "ETH", chain: "ethereum", chainId: 1 }],
      };
      const { oracleResults } = R.attachOracleEvidenceToScans({ scans: [scan], evidence: { byOpportunity: { [ID]: bad } } });
      assert.equal(oracleResults.get(ID).qualified, false, `must refuse ${JSON.stringify(Object.keys(bad))}`);
      assert.equal(oracleResults.get(ID).reason, "ORACLE_EVIDENCE_RESULT_INVALID");
      assert.equal(scan.plans[0].oracleEvidence, undefined);
    }
  });

  it("runCycle rejects simulation results carrying both { simulation, refusedReason } or neither {}", async () => {
    for (const badSimRes of [
      { simulation: goodSim, refusedReason: "SIM_REVERTED" },
      {},
      { simulation: null },
      { refusedReason: "" },
    ]) {
      const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-xor-guard-"));
      try {
        const feeds = path.join(dir, "feeds.json");
        fs.writeFileSync(feeds, JSON.stringify([{
          opportunityId: ID, asset: "ETH", oracleKind: "chainlink", feedAddress: FEED, decimals: 8,
          deviationThresholdBp: 50, heartbeatS: 3600, pmmOpportunity: { venue: "pmm", maxFillUsd: "100000", gasCostUsd: "2" },
        }]));
        const cfg = R.buildConfig({ ORACLE_REBASE_LIVE_ARMED: "0", ORACLE_LAG_FEEDS_FILE: feeds, REBASE_ARB_ENABLED: "0", PENDLE_ARB_ENABLED: "0" }, { stateDir: dir });
        const rpc = {
          verifiedChainId: 1,
          serverTime: () => null,
          call: async (method) => {
            if (method === "eth_chainId") return "0x1";
            if (method === "eth_getBlockByNumber") return { number: q(BLOCK), hash: hashOf(BLOCK), timestamp: q(TS) };
            return RS.abiEncode(RS.FN_AGGREGATE3.outTypes, [[
              [true, RS.abiEncode(["uint256"], [BLOCK])],
              [true, RS.abiEncode(["uint256"], [TS])],
              [true, RS.abiEncode(RS.FN_LATEST_ROUND_DATA.outTypes, [5n, 320_000_000_000n, TS - 30n, TS - 30n, 5n])],
            ]]);
          },
        };
        const refStream = {
          protocol: "pyth_hermes",
          getFreshMids: () => ({ source: "ws_pyth_hermes", mids: { ETH: { priceWad: 3_220n * 10n ** 18n, timestampMs: BigInt(NOW_MS) - 100n, publishTimeS: TS - 1n } } }),
          trustedTimes: () => [{ timeS: TS - 1n, heldMs: 100n }],
        };
        const executed = [];
        const live = { isAtomicRoute: () => false, execute: async ({ accepted }) => { executed.push(...accepted); return { planned: 0, broadcast: 0, results: [] }; }, statusFields: () => ({}) };
        const doc = await R.runCycle({
          cfg, now: () => NOW_MS, cycle: 1, sample: false,
          breaker: RS.createCircuitBreaker({ stateDir: dir, ...cfg.breaker, now: () => NOW_MS }),
          rpcFor: () => rpc, refStream, lastAlerts: new Map(), rateHistory: new Map(), say: () => {}, live,
          oracleEvidence: { byOpportunity: { [ID]: { oracle: goodOracle } } },
          simulationEvidence: async ({ scans }) => new Map([[scans[0].plans[0], badSimRes]]),
        });
        const lat = doc.nextgenPendlePythGate.evaluations.find((e) => e.opportunityId === ID);
        assert.equal(lat.accepted, false, "ambiguous/empty simulation result must never pass the latency gate");
        assert.ok(lat.reasons.includes("NO_SIMULATION_EVIDENCE") && lat.reasons.includes("SIM_RESULT_INVALID"), JSON.stringify(lat.reasons));
        assert.equal(executed.length, 0, "ambiguous/empty simulation result must never reach live.execute");
        assert.deepEqual(doc.simulationEvidence.byOpportunity[ID], { refusedReason: "SIM_RESULT_INVALID" });
      } finally {
        fs.rmSync(dir, { recursive: true, force: true });
      }
    }
  });
});

describe("4. Strict revert & return-data check in simulatePlanAtBlock", () => {
  const builtPlan = () => R.oracleLagSimPlanBuilder(ENV)({
    scanner: "oracle_lag", chainId: 1,
    plan: { kind: "ORACLE_LAG_PRESTAGE_PLAN", opportunityId: ID, chain: "ethereum", chainId: 1, netProfitUsdMicro: 60_000_000n },
  }).plan;

  function customProbe(provider, { probeFn, exactFn, gasFn, opFn } = {}) {
    return {
      provider,
      async call(method, params) {
        if (method === "eth_blockNumber") return q(BLOCK);
        if (method === "eth_getBlockByNumber") return { number: q(BLOCK), hash: hashOf(BLOCK), timestamp: q(TS), baseFeePerGas: q(GWEI) };
        const [tx] = params;
        if (method === "eth_call" && String(tx?.to).toLowerCase() === RS.MULTICALL3_ADDRESS) return `0x${BLOCK.toString(16).padStart(64, "0")}`; // pin check
        if (method === "eth_estimateGas") return gasFn ? gasFn(tx) : q(300_000n);
        if (tx.data === SEL_OPERATOR) return opFn ? opFn(tx) : word(OPERATOR);
        const [, , minProfit] = E.abiDecode(BATCH_IN, `0x${tx.data.slice(10)}`);
        if (minProfit === Signer.MAX_UINT256) {
          if (probeFn) return probeFn(tx);
          throw revertErr("InsufficientProfit(uint256,uint256)", [PROFIT, Signer.MAX_UINT256]);
        }
        return exactFn ? exactFn(tx) : "0x";
      },
    };
  }

  // #816 round 6 (redesign): a provider attests only with a fully well-formed success; anything else (here a data-less
  // revert) means it does not attest. Two agreeing providers at the pinned hash outvote it; with only two providers it
  // leaves too few attesting, so the plan is still refused.
  it("a data-less revert on 1 of 3 providers does not attest: the 2 agreeing providers decide; with 2 providers it refuses", async () => {
    const datalessRevert = () => { throw new RS.RpcAnswerError("execution reverted", 3); };
    for (const hook of [{ exactFn: datalessRevert }, { probeFn: datalessRevert }, { gasFn: datalessRevert }]) {
      const three = await S.simulatePlanAtBlock({
        probes: [customProbe("a.example"), customProbe("b.example"), customProbe("c.example", hook)],
        built: builtPlan(),
        block: { number: BLOCK, hash: hashOf(BLOCK) },
        now: () => NOW_MS,
      });
      assert.equal(three.refusedReason, undefined, RS.safeJson(three));
      assert.deepEqual(three.simulation.providers, ["a.example", "b.example"]);
      const two = await S.simulatePlanAtBlock({
        probes: [customProbe("a.example"), customProbe("c.example", hook)],
        built: builtPlan(),
        block: { number: BLOCK, hash: hashOf(BLOCK) },
        now: () => NOW_MS,
      });
      assert.notEqual(two.refusedReason, undefined, RS.safeJson(two));
      assert.equal(two.simulation, undefined);
    }
  });

  it("refuses malformed, non-explicit-status, empty, partial, or undecodable return data with named codes", async () => {
    const base = builtPlan();
    // Void V3 call receiving null, empty non-0x string, odd hex, unexpected bytes, reverted/ambiguous status object, or smuggled revert bytes
    const voidBadCases = [
      [{ exactFn: () => null }, "SIM_RETURN_MALFORMED"],
      [{ exactFn: () => "" }, "SIM_RETURN_MALFORMED"],
      [{ exactFn: () => "0x1" }, "SIM_RETURN_MALFORMED"],
      [{ exactFn: () => "0xdeadbeef" }, "SIM_RETURN_MALFORMED"],
      [{ exactFn: () => ({ returnData: "0x" }) }, "SIM_RETURN_MALFORMED"], // missing explicit non-reverted status
      [{ exactFn: () => ({ status: "0x0", returnData: "0x" }) }, "SIM_REVERTED"],
      [{ exactFn: () => ({ reverted: true, returnData: "0x" }) }, "SIM_REVERTED"],
      [{ exactFn: () => E.encodeV3Error("StepFailed(uint256)", [0n]) }, "SIM_REVERTED"],
      // Overlong InsufficientProfit revert payload (trailing bytes) or wrong minProfit arg
      [{ probeFn: () => { throw new RS.RpcAnswerError("execution reverted", 3, `${E.encodeV3Error("InsufficientProfit(uint256,uint256)", [PROFIT, Signer.MAX_UINT256])}dead`); } }, "SIM_RETURN_MALFORMED"],
      [{ probeFn: () => { throw revertErr("InsufficientProfit(uint256,uint256)", [PROFIT, 250_000n]); } }, "SIM_RETURN_MALFORMED"],
    ];
    for (const [hook, expectedCode] of voidBadCases) {
      const res = await S.simulatePlanAtBlock({
        probes: [customProbe("a.example", hook), customProbe("b.example", hook)],
        built: base,
        block: { number: BLOCK, hash: hashOf(BLOCK) },
        now: () => NOW_MS,
      });
      assert.equal(res.refusedReason, expectedCode, `expected ${expectedCode}, got ${RS.safeJson(res)}`);
      assert.equal(res.simulation, undefined);
    }

    // Non-void returnTypes: empty "0x" -> SIM_RETURN_EMPTY; partial words -> SIM_RETURN_PARTIAL; dirty bool -> SIM_RETURN_UNDECODABLE; valid words -> success
    const nonVoidBuilt = { ...base, returnTypes: ["bool", "uint256"] };
    const nonVoidCases = [
      ["0x", "SIM_RETURN_EMPTY"],
      ["0x00000001", "SIM_RETURN_PARTIAL"],
      [`0x${"00".repeat(31)}01`, "SIM_RETURN_PARTIAL"], // 1 word instead of 2
      [`0x${"00".repeat(31)}02${"00".repeat(31)}05`, "SIM_RETURN_UNDECODABLE"], // dirty bool = 2
    ];
    for (const [retHex, expectedCode] of nonVoidCases) {
      const hook = { exactFn: () => retHex };
      const res = await S.simulatePlanAtBlock({
        probes: [customProbe("a.example", hook), customProbe("b.example", hook)],
        built: nonVoidBuilt,
        block: { number: BLOCK, hash: hashOf(BLOCK) },
        now: () => NOW_MS,
      });
      assert.equal(res.refusedReason, expectedCode, `for ${retHex}: expected ${expectedCode}, got ${RS.safeJson(res)}`);
      assert.equal(res.simulation, undefined);
    }

    const validTwoWords = `0x${"00".repeat(31)}01${"00".repeat(31)}2a`;
    const okHook = { exactFn: () => ({ status: "0x1", returnData: validTwoWords }) };
    const okRes = await S.simulatePlanAtBlock({
      probes: [customProbe("a.example", okHook), customProbe("b.example", okHook)],
      built: nonVoidBuilt,
      block: { number: BLOCK, hash: hashOf(BLOCK) },
      now: () => NOW_MS,
    });
    assert.equal(okRes.refusedReason, undefined);
    assert.equal(okRes.simulation.simReverted, false);
  });
});

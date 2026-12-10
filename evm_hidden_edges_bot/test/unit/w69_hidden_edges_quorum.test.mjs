/**
 * W69 (Lane B): the >= 2-provider trust of evm_hidden_edges_bot, driven directly (the attack matrix drives it through
 * whole cycles with one hostile provider first on every plane).
 *   1. armed preflight: every plane (signer, Morpho scan, Euler scan) names >= 2 distinct providers, before any I/O;
 *   2. scan plane (openScanQuorum, Borrow-log discovery): head, pinned reads and log windows from every provider;
 *   3. signer plane (openHiddenEdgesLive.execute): scan block canonical on >= 2 providers, base fee agreed,
 *      checkLiquidation at the scan block's hash on >= 2 providers;
 *   4. the five ways a sibling quorum fix failed review: a field compared with itself, honest providers a block apart
 *      refused, a provider down at start written off for good, equivalent encodings compared as different, and a
 *      missing answer counted as agreement.
 * Offline: every RPC is an in-memory node; keys are derived at run time and never signed for a real chain.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, it } from "node:test";

import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import * as SG from "../../../keepers_evm/evm_live_signer.mjs";
import { GWEI, RPC_URL, RPC_URL_B, armedEnv, createMockEvm as createMockEvmAt, headHashOf, tempDir, word, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { eulerProfitTokenProblems, evcSubAccount, hiddenEdgesLiveSpec, quorumEthCall } from "../../hidden_edges_live_plans.mjs";
import { signerQuorumEnforced } from "./armed_morpho_fixture.mjs";
import { buildConfig, openHiddenEdgesLive } from "../../hidden_edges_runner.mjs";
import { ABI as MORPHO_ABI, BORROW_EVENT_SIG, discoverMarketBorrowersBounded } from "../../morpho_preliq_watcher.mjs";
import { pinWitnessedLogReaders } from "../../morpho_borrower_indexer.mjs";
import { FN_AGGREGATE3, MULTICALL3_ADDRESS, abiDecode, abiEncode, createCircuitBreaker, defineFn, eventTopic, makeFailoverRpc, openScanQuorum, toQuantity } from "../../rpc_and_safety.mjs";

const NOW = 1_800_000_000_000;
const NOW_S = BigInt(NOW / 1_000);
const N = 22_000_000n;
const A = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const EXECUTOR = A(0xe5e5);
const LOAN = A(0x10);
const COLL = A(0x30);
const EVC = A(0xec0);
const VAULT = A(0xee);
const MARKET = `0x${"ab".repeat(32)}`;
const MORPHO = A(0xb10);
const HOST_A = "https://rpc-a.provider-a.invalid/k";
const HOST_B = "https://rpc-b.provider-b.invalid/k";
const upper = (h) => `0x${String(h).slice(2).toUpperCase()}`;
const reply = (id, payload) => ({ status: 200, ok: true, text: async () => JSON.stringify({ jsonrpc: "2.0", id, ...payload }) });
const transportDown = () => Object.assign(new Error("connect ECONNREFUSED"), { transport: true, network: true }); // (#847 r2: a typed network no-answer, as makeRpc throws)

// =====================================================================================================================
// Scan-plane nodes: one in-memory chain per provider (block n: hash headHashOf(n), 12 s apart, base fee 5 gwei)
// =====================================================================================================================
const PROBE = defineFn("probe(uint256)", ["uint256"], ["uint256"]);
const MC3 = new Map(["getChainId()", "getBlockNumber()", "getCurrentBlockTimestamp()", "getBasefee()"].map((sig) => [defineFn(sig, [], ["uint256"]).selector, sig]));
const tsOf = (n) => NOW_S - 2n - (N - n) * 12n;
/**
 * A provider's node. head: its latest block; value(n, x): what probe(x) answers at block n; lie: rewrites one aggregate3
 * row ({ sig, n, x, row }) -> row; down(method): a transport failure; upperHex: every hash and return word upper-case.
 */
function chainNode({ head = N, value = (_n, x) => x * 2n, lie = null, down = () => false, upperHex = false, logs = [] } = {}) {
  const hex = (h) => (upperHex ? upper(h) : h);
  const block = (n) => ({ number: toQuantity(n), hash: hex(headHashOf(n)), timestamp: toQuantity(tsOf(n)), baseFeePerGas: toQuantity(5n * GWEI) });
  const asked = [];
  return {
    asked,
    redacted: "node",
    async call(method, params = []) {
      asked.push(method);
      if (down(method)) throw transportDown();
      if (method === "eth_chainId") return "0x1";
      if (method === "eth_gasPrice") return toQuantity(6n * GWEI);
      if (method === "eth_getBlockByNumber") return params[0] === "latest" ? block(head) : BigInt(params[0]) <= head ? block(BigInt(params[0])) : null;
      if (method === "eth_getLogs") return logs.map((l) => ({ ...l, blockNumber: toQuantity(l.blockNumber) }));
      if (method === "eth_call") {
        const at = params[1]?.blockHash;
        const n = typeof at === "string" ? BigInt(`0x${at.slice(-48)}`) : head;
        if (typeof at === "string" && (n > head || at.toLowerCase() !== headHashOf(n))) throw new Error("unknown block");
        const [calls] = abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
        const rows = calls.map(([target, , cd]) => {
          const sel = cd.slice(0, 10);
          let row;
          if (target.toLowerCase() === MULTICALL3_ADDRESS && MC3.has(sel)) {
            const sig = MC3.get(sel);
            const v = sig === "getChainId()" ? 1n : sig === "getBlockNumber()" ? n : sig === "getCurrentBlockTimestamp()" ? tsOf(n) : 5n * GWEI;
            row = [true, abiEncode(["uint256"], [v])];
          } else {
            const [x] = abiDecode(["uint256"], `0x${cd.slice(10)}`);
            row = [true, abiEncode(["uint256"], [value(n, x)])];
          }
          return lie ? lie({ sel, n, row }) : row;
        }).filter(Boolean); // (a lie may drop a row)
        const out = abiEncode(FN_AGGREGATE3.outTypes, [rows]);
        return upperHex ? upper(out) : out;
      }
      throw new Error(`unexpected ${method}`);
    },
  };
}
/** A scan client over two providers (A first), as makeFailoverRpc builds it in production. */
const scanRpc = (a, b) => {
  const nodes = new Map([[HOST_A, a], [HOST_B, b]]);
  return makeFailoverRpc([HOST_A, HOST_B], { expectChainId: 1, retries: 0, clientFactory: (u) => nodes.get(u) });
};
const quorum = (rpc) => openScanQuorum(rpc, { chainId: 1, nowMs: NOW, maxHeadLagS: 30, withGasPrice: true });
const probeItems = [1n, 2n, 3n].map((x) => ({ target: A(0x5555), fn: PROBE, args: [x] }));

// =====================================================================================================================
// Signer-plane session over the in-memory EVM (both read URLs on one mock chain unless a test rewrites one)
// =====================================================================================================================
const morphoRoute = () => ({
  chainId: 1, loanToken: LOAN, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1000",
  unwind: [{ kind: "uniV3ExactInputSingle", router: A(0x20), tokenIn: COLL, tokenOut: LOAN, fee: 500, recipient: "$EXECUTOR" }],
});
const eulerRoute = () => ({
  chainId: 1, minYieldBps: 9_950, collaterals: [COLL], profitToken: LOAN, profitTokenDecimals: 6, profitTokenPriceUsd: "1",
  items: [{ kind: "verifyDebtMax", verifier: A(0x5f), vault: "$LIABILITY_VAULT", account: "$LIQUIDATOR", amountMax: "0" }],
});
const CHECK_LIQ = `0x${word(1_000_000_000n)}${word(1_050_000_000n)}`;
/** The chain: the V3 executor pays 50 loan units, checkLiquidation answers CHECK_LIQ, the profit token is a contract. */
const chainAnswers = ({ to, data }) => {
  if (to === LOAN) return { result: `0x${word(0n)}` };
  if (to === VAULT) return { result: CHECK_LIQ };
  if (to === EVC) return { result: "0x" };
  if (to !== EXECUTOR) return null;
  if (data.slice(0, 10) !== E.V3_SELECTORS.executeMorphoPreLiq) return { revert: E.encodeV3Error("Unauthorized()") };
  const minProfit = E.abiDecode(["address", "bytes", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[4];
  return minProfit > 50_000_000n ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [50_000_000n, minProfit]) } : { result: "0x" };
};
const morphoPlan = (over = {}) => ({
  kind: "MORPHO_PRELIQ_ALERT", level: "READY", wouldExecute: true, opportunityId: "m-direct", marketId: MARKET,
  borrower: A(0x1), target: A(0xcc), calldata: MORPHO_ABI.preLiquidate.data([A(0x1), 777n, 0n, "0x"]),
  expectedNetUsdMicro: 30_000_000n, expectedGrossUsdMicro: 40_000_000n, loanToken: LOAN, loanDecimals: 6,
  pricedAtBlock: N, pricedAtBlockHash: headHashOf(N), ...over,
});
const eulerPlan = (signer) => ({
  kind: "EULER_EVC_BATCH_PLAN", wouldExecute: true, opportunityId: "e-direct", vault: VAULT, violator: A(0x77),
  liquidatorSubAccount: evcSubAccount(signer, 255), expectedNetUsdMicro: 50_000_000n, expectedGrossUsdMicro: 60_000_000n,
  steps: [{ op: "Vault.liquidate", vault: VAULT, violator: A(0x77), collateral: COLL }],
});
const eulerScan = (signer, blockHash = headHashOf(N)) => ({ summary: { block: N, blockHash }, plans: [eulerPlan(signer)] });
const codesOf = (res) => (res.planSkips ?? []).map((s) => String(s.reason).split(":")[0]);

/**
 * An armed session on chain 1 over RPC_URL (provider 1) and RPC_URL_B (provider 2). rewrite(host, body, mock) answers
 * a request itself (a payload object) or returns null to let the mock chain answer it.
 */
async function withSession({ euler = false, rewrite = () => null, openSession = null }, fn) {
  const dir = tempDir("apex-w69-he-quorum-");
  const mock = createMockEvmAt({ now: () => NOW, headNumber: N, baseFeeWei: 5n * GWEI, executor: EXECUTOR, onCall: chainAnswers });
  try {
    const keyFile = writeKeyFile(dir);
    const env = {
      ...armedEnv("HIDDEN_EDGES", { keyFile, chainId: 1, executor: EXECUTOR, extra: { HIDDEN_EDGES_LIVE_RPC_URLS_1: `${RPC_URL},${RPC_URL_B}` } }),
      HIDDEN_EDGES_NATIVE_USD_1: "3000", FIREPIT_ENABLED: "0", MORPHO_ENABLED: euler ? "0" : "1", EULER_ENABLED: euler ? "1" : "0",
      EULER_EVC: EVC, EULER_LIQUIDATOR_OWNER: mock.signer.address,
      HIDDEN_EDGES_MORPHO_ROUTES_JSON: JSON.stringify({ [MARKET]: morphoRoute() }),
      ...(euler ? { HIDDEN_EDGES_EULER_ROUTES_JSON: JSON.stringify({ [VAULT]: eulerRoute() }) } : {}),
    };
    const fetchImpl = async (url, init) => {
      const body = JSON.parse(init.body);
      const own = await rewrite(new URL(url).host, body, mock);
      if (own) return reply(body.id, own);
      if (body.method === "eth_getCode" && String(body.params?.[0]).toLowerCase() === LOAN) return reply(body.id, { result: "0x6080604052" });
      return mock.fetchImpl(url, init);
    };
    const arming = SG.resolveLiveArming(env, hiddenEdgesLiveSpec(env));
    const cfg = buildConfig({ ...env, HIDDEN_EDGES_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "state") });
    const breaker = createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => NOW });
    const live = await openHiddenEdgesLive({ env, cfg, armedConfig: arming.config, breaker, deps: { live: { fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] }, ...(openSession ? { openSession } : {}) }, now: () => NOW });
    try {
      return await fn(live, mock);
    } finally {
      live.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}
const HOST_1 = new URL(RPC_URL).host;
const HOST_2 = new URL(RPC_URL_B).host;
const morphoCycle = (live, plan = morphoPlan()) => live.execute({ morpho: { plans: [plan] }, euler: { plans: [] }, nowMs: NOW });

// =====================================================================================================================
describe("W69 armed preflight: every plane of an armed chain names >= 2 distinct providers, refused before any I/O", () => {
  it("a signer plane or a Morpho / Euler scan plane on one registrable domain refuses the start: no fetch, no lock", async () => {
    const dir = tempDir("apex-w69-he-hosts-");
    try {
      const keyFile = writeKeyFile(dir);
      let fetched = 0;
      const fetchImpl = async () => {
        fetched += 1;
        throw new Error("unexpected I/O");
      };
      for (const [label, want, extra] of [
        ["signer", "ARMED_CHAIN_NEEDS_TWO_RPC_HOSTS", { HIDDEN_EDGES_LIVE_RPC_URLS_1: "https://a.onehost.io/k,https://b.onehost.io/k", MORPHO_ENABLED: "0", EULER_ENABLED: "0" }],
        ["Morpho", "ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS", { MORPHO_ENABLED: "1", EULER_ENABLED: "0", MORPHO_RPC_URLS: "https://a.onehost.io/k,https://b.onehost.io/k" }],
        ["Euler", "ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS", { MORPHO_ENABLED: "0", EULER_ENABLED: "1", EULER_EVC: EVC, EULER_RPC_URLS: "https://a.onehost.io/k,https://b.onehost.io/k" }],
      ]) {
        const env = {
          ...armedEnv("HIDDEN_EDGES", { keyFile, chainId: 1, executor: EXECUTOR, extra: { HIDDEN_EDGES_LIVE_RPC_URLS_1: `${RPC_URL},${RPC_URL_B}` } }),
          HIDDEN_EDGES_NATIVE_USD_1: "3000", FIREPIT_ENABLED: "0", ...extra,
        };
        const arming = SG.resolveLiveArming(env, hiddenEdgesLiveSpec(env));
        const cfg = buildConfig({ ...env, HIDDEN_EDGES_LIVE_ARMED: "0" }, { stateDir: path.join(dir, `st-${label}`) });
        const breaker = createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => NOW });
        await assert.rejects(
          openHiddenEdgesLive({ env, cfg, armedConfig: arming.config, breaker, deps: { live: { fetchImpl, lockDir: path.join(dir, `lk-${label}`), haltFiles: [] } }, now: () => NOW }),
          (err) => err.code === want && !String(err.message).includes(`${want}: ${want}`),
          label,
        );
        assert.equal(fetched, 0, `${label}: no network I/O`);
        assert.equal(fs.existsSync(path.join(dir, `lk-${label}`)), false, `${label}: no signer lock taken`);
      }
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

// =====================================================================================================================
describe("W69 scan plane: openScanQuorum and Borrow-log discovery read every provider and compare", () => {
  it("honest baseline: both providers agree, the reads are the pinned block's (and gas is the attested base fee, r2)", async () => {
    const q = await quorum(scanRpc(chainNode(), chainNode()));
    assert.equal(q.head.number, N);
    assert.equal(q.head.hash, headHashOf(N));
    assert.equal(q.providers, 2);
    assert.deepEqual((await q.callMany(probeItems)).map((r) => r.value[0]), [2n, 4n, 6n]);
    assert.equal(q.gasPriceWei, 5n * GWEI, "the pinned block's base fee, not eth_gasPrice (6 gwei)");
    assert.equal(q.freshHead.number, N);
  });

  it("provider A vs provider B: a row only the SECOND provider changes is caught (a field compared with itself would pass it)", async () => {
    const lieB = ({ sel, row }) => (sel === PROBE.selector ? [true, abiEncode(["uint256"], [999n])] : row);
    const q = await quorum(scanRpc(chainNode(), chainNode({ lie: lieB })));
    await assert.rejects(q.callMany(probeItems), (e) => e.code === "SCAN_STATE_MISMATCH");
    // and only the FIRST
    const q2 = await quorum(scanRpc(chainNode({ lie: lieB }), chainNode()));
    await assert.rejects(q2.callMany(probeItems, { mismatchCode: "CONTROLLER_QUORUM_MISMATCH" }), (e) => e.code === "CONTROLLER_QUORUM_MISMATCH");
    // a second provider's head with the same number and another hash
    const forkB = chainNode();
    const inner = forkB.call;
    forkB.call = async (m, p) => (m === "eth_getBlockByNumber" ? { ...(await inner(m, p)), hash: `0x${"cd".repeat(32)}` } : inner(m, p));
    await assert.rejects(quorum(scanRpc(chainNode(), forkB)), (e) => e.code === "SCAN_BLOCK_NOT_CANONICAL");
  });

  it("honest providers one block apart: the LOWER common block is pinned and read on both (never refused)", async () => {
    for (const [a, b] of [[N + 1n, N], [N, N + 1n]]) {
      const q = await quorum(scanRpc(chainNode({ head: a, value: (n, x) => x * 2n + (n > N ? 1n : 0n) }), chainNode({ head: b, value: (n, x) => x * 2n + (n > N ? 1n : 0n) })));
      assert.equal(q.head.number, N, `${a}/${b}`);
      assert.equal(q.head.hash, headHashOf(N));
      assert.deepEqual((await q.callMany(probeItems)).map((r) => r.value[0]), [2n, 4n, 6n], "block N's state, not the higher head's");
    }
  });

  it("a provider down at the first quorum is asked again (and proves its chain) on the next one", async () => {
    let downB = true;
    const b = chainNode({ down: () => downB });
    const rpc = scanRpc(chainNode(), b);
    await assert.rejects(quorum(rpc), (e) => e.code === "SCAN_QUORUM_UNMET");
    downB = false;
    b.asked.length = 0;
    const q = await quorum(rpc);
    assert.equal(q.providers, 2);
    assert.equal(b.asked[0], "eth_chainId", "the chain id is proven before its first answer is used");
    assert.equal((await q.callMany(probeItems)).length, 3);
  });

  it("equivalent encodings agree: upper-case hashes and return data from one provider are the same answer", async () => {
    const q = await quorum(scanRpc(chainNode(), chainNode({ upperHex: true })));
    assert.equal(q.head.hash, headHashOf(N));
    assert.deepEqual((await q.callMany(probeItems)).map((r) => r.value[0]), [2n, 4n, 6n]);
  });

  it("a missing answer is never agreement: a provider whose batch fails, or that has no such block, refuses the read", async () => {
    let downB = false;
    const q = await quorum(scanRpc(chainNode(), chainNode({ down: (m) => downB && m === "eth_call" })));
    downB = true;
    await assert.rejects(q.callMany(probeItems), (e) => e.code === "SCAN_QUORUM_UNMET");
    // a missing ROW (a short aggregate3 answer) is a contradiction, not a skipped row
    const short = await quorum(scanRpc(chainNode(), chainNode({ lie: ({ sel, row }) => (sel === PROBE.selector ? null : row) })));
    await assert.rejects(short.callMany(probeItems), (e) => e.code === "MULTICALL_LENGTH_MISMATCH");
    // one provider only: no quorum at all
    const one = makeFailoverRpc(["https://eth-a.onehost.io/k", "https://eth-b.onehost.io/k"], { expectChainId: 1, retries: 0, clientFactory: () => chainNode() });
    await assert.rejects(quorum(one), (e) => e.code === "SCAN_QUORUM_UNMET");
  });

  describe("Borrow-log discovery: a window is read on every provider; a disagreement or a missing answer is DISCOVERY_BEHIND", () => {
    const TOPIC = eventTopic(BORROW_EVENT_SIG);
    const borrow = (who, blockNumber) => ({ address: MORPHO, blockNumber, topics: [TOPIC, MARKET, `0x${word(BigInt(who))}`, `0x${word(0x999n)}`] });
    // (#847 r3 pre-review: armed discovery reads through the pinned scan quorum's log readers, never the raw providers)
    const discover = async (a, b) => {
      const rpc = scanRpc(a, b);
      const q = await quorum(rpc);
      return discoverMarketBorrowersBounded({ rpc, morpho: MORPHO, marketId: MARKET, headNumber: N, maxBlocks: 500, quorum: pinWitnessedLogReaders(q.scanProviders, q.confirmPin) });
    };

    it("agreeing providers (one upper-case, one with a removed log) find the borrower", async () => {
      const logs = [borrow(0x1001, N - 100n)];
      const upperLogs = logs.map((l) => ({ ...l, address: MORPHO.toUpperCase().replace("0X", "0x"), topics: l.topics.map(upper) }));
      const d = await discover(chainNode({ logs: [...logs, { ...borrow(0x1777, N - 50n), removed: true }] }), chainNode({ logs: upperLogs }));
      assert.equal(d.error, null, JSON.stringify(d.error));
      assert.deepEqual(d.borrowers.map((x) => x.toLowerCase()), [A(0x1001)]);
    });

    it("a log only one provider holds (either one), or a provider that does not answer, is DISCOVERY_BEHIND, never 'no borrower'", async () => {
      const logs = [borrow(0x1001, N - 100n)];
      for (const [a, b] of [[chainNode({ logs: [] }), chainNode({ logs })], [chainNode({ logs }), chainNode({ logs: [] })], [chainNode({ logs }), chainNode({ logs, down: (m) => m === "eth_getLogs" })]]) {
        const d = await discover(a, b);
        assert.equal(d.error?.code, "DISCOVERY_BEHIND", JSON.stringify(d.error));
      }
    });
  });
});

// =====================================================================================================================
describe("W69 signer plane: the scan block is canonical on >= 2 providers, the base fee agreed, checkLiquidation quorum-read", () => {
  it("honest baseline: a Morpho plan and an Euler plan are each proven and signed", async () => {
    await withSession({}, async (live, mock) => {
      const res = await morphoCycle(live);
      assert.equal(res.broadcast, 1, JSON.stringify(res.planSkips ?? res.results));
      assert.equal(res.results[0].outcome, "BROADCAST");
      assert.ok(mock.state.relayLog.length > 0);
    });
    await withSession({ euler: true }, async (live, mock) => {
      const res = await live.execute({ morpho: { plans: [] }, euler: eulerScan(mock.signer.address), nowMs: NOW });
      assert.equal(res.broadcast, 1, JSON.stringify(res.planSkips ?? res.results));
    });
  });

  it("no hash, a hash no provider has, or a hash only ONE provider confirms: refused before the signer", async () => {
    await withSession({}, async (live, mock) => {
      assert.deepEqual(codesOf(await morphoCycle(live, morphoPlan({ pricedAtBlockHash: undefined }))), ["SCAN_BLOCK_HASH_UNBOUND"]);
      assert.deepEqual(codesOf(await morphoCycle(live, morphoPlan({ pricedAtBlockHash: `0x${"ff".repeat(32)}` }))), ["SCAN_BLOCK_NOT_CANONICAL"]);
      assert.equal(mock.state.relayLog.length, 0);
    });
    // provider 2 answers another hash for block N: provider 1's confirmation alone never proves it
    const forkOn2 = (host, body) => (host === HOST_2 && body.method === "eth_getBlockByNumber" && body.params?.[0] === toQuantity(N)
      ? { result: { number: toQuantity(N), hash: `0x${"ee".repeat(32)}`, timestamp: toQuantity(NOW_S), baseFeePerGas: toQuantity(5n * GWEI) } } : null);
    await withSession({ rewrite: forkOn2 }, async (live, mock) => {
      assert.deepEqual(codesOf(await morphoCycle(live)), ["SCAN_BLOCK_NOT_CANONICAL"]);
      assert.equal(mock.state.relayLog.length, 0);
    });
  });

  it("provider A vs provider B: a base fee only the SECOND provider spoofs on the latest block refuses (BASE_FEE_MISMATCH)", async () => {
    for (const liar of [HOST_2, HOST_1]) {
      const spoof = (host, body, mock) => (host === liar && body.method === "eth_getBlockByNumber" && body.params?.[0] === "latest"
        ? { result: { number: toQuantity(mock.state.headNumber), hash: headHashOf(mock.state.headNumber), timestamp: toQuantity(NOW_S), baseFeePerGas: "0x1" } } : null);
      await withSession({ rewrite: spoof }, async (live, mock) => {
        assert.deepEqual(codesOf(await morphoCycle(live)), ["BASE_FEE_MISMATCH"], liar);
        assert.equal(mock.state.relayLog.length, 0);
      });
    }
  });

  it("provider A vs provider B: checkLiquidation only the SECOND provider answers differently refuses (SCAN_STATE_MISMATCH)", async () => {
    const otherOn2 = (host, body) => (host === HOST_2 && body.method === "eth_call" && String(body.params?.[0]?.to).toLowerCase() === VAULT ? { result: `0x${word(0n)}${word(0n)}` } : null);
    await withSession({ euler: true, rewrite: otherOn2 }, async (live, mock) => {
      const res = await live.execute({ morpho: { plans: [] }, euler: eulerScan(mock.signer.address), nowMs: NOW });
      assert.deepEqual(codesOf(res), ["SCAN_STATE_MISMATCH"]);
      assert.equal(mock.state.relayLog.length, 0);
    });
  });

  it("honest providers one block apart: provider 2 at N + 1 (block N canonical on both) is never refused", async () => {
    const ahead = (host, body) => {
      if (host !== HOST_2) return null;
      if (body.method === "eth_getBlockByNumber" && body.params?.[0] === "latest") return { result: { number: toQuantity(N + 1n), hash: headHashOf(N + 1n), timestamp: toQuantity(NOW_S), baseFeePerGas: toQuantity(5n * GWEI) } };
      return null;
    };
    await withSession({ rewrite: ahead }, async (live) => {
      const res = await morphoCycle(live);
      assert.equal(res.broadcast, 1, JSON.stringify(res.planSkips));
    });
  });

  it("a signer provider down at session open is asked again later: refused while down, signed once it answers", async () => {
    let down = true;
    const outage = (host) => (host === HOST_2 && down ? { error: { code: -32603, message: "upstream unavailable" } } : null);
    await withSession({ rewrite: outage }, async (live, mock) => {
      assert.deepEqual(codesOf(await morphoCycle(live)), ["SCAN_BLOCK_UNCONFIRMED"]);
      assert.equal(mock.state.relayLog.length, 0);
      down = false;
      const res = await morphoCycle(live, morphoPlan({ opportunityId: "m-after-outage" }));
      assert.equal(res.broadcast, 1, JSON.stringify(res.planSkips));
    });
  });

  it("equivalent encodings agree: upper-case hashes, return data and a zero-padded base fee from provider 2", async () => {
    const shout = async (host, body, mock) => {
      if (host !== HOST_2) return null;
      const res = JSON.parse(await (await mock.fetchImpl(RPC_URL, { body: JSON.stringify(body) })).text());
      if (body.method === "eth_getBlockByNumber" && res.result) return { result: { ...res.result, hash: upper(res.result.hash), baseFeePerGas: `0x00${res.result.baseFeePerGas.slice(2)}` } };
      if (body.method === "eth_call" && typeof res.result === "string") return { result: upper(res.result) };
      return null;
    };
    await withSession({ euler: true, rewrite: shout }, async (live, mock) => {
      const res = await live.execute({ morpho: { plans: [] }, euler: eulerScan(mock.signer.address), nowMs: NOW });
      assert.equal(res.broadcast, 1, JSON.stringify(res.planSkips));
    });
  });

  it("a missing answer is never agreement: provider 2 silent on checkLiquidation or on block N refuses", async () => {
    const silentCheck = (host, body) => (host === HOST_2 && body.method === "eth_call" && String(body.params?.[0]?.to).toLowerCase() === VAULT ? { error: { code: -32000, message: "header not found" } } : null);
    await withSession({ euler: true, rewrite: silentCheck }, async (live, mock) => {
      const res = await live.execute({ morpho: { plans: [] }, euler: eulerScan(mock.signer.address), nowMs: NOW });
      assert.deepEqual(codesOf(res), ["SCAN_STATE_UNCONFIRMED"]);
      assert.equal(mock.state.relayLog.length, 0);
    });
    const noBlock = (host, body) => (host === HOST_2 && body.method === "eth_getBlockByNumber" && body.params?.[0] === toQuantity(N) ? { result: null } : null);
    await withSession({ rewrite: noBlock }, async (live, mock) => {
      assert.deepEqual(codesOf(await morphoCycle(live)), ["SCAN_BLOCK_UNCONFIRMED"]);
      assert.equal(mock.state.relayLog.length, 0);
    });
  });

  it("proveEarly: a block a scan hands over is proven once, in the background, and that proof is the one execute uses", async () => {
    const blockReads = [];
    const count = (host, body) => {
      if (body.method === "eth_getBlockByNumber" && body.params?.[0] === toQuantity(N)) blockReads.push(host);
      return null;
    };
    await withSession({ rewrite: count }, async (live) => {
      live.proveEarly({ chainId: 1, number: N, hash: headHashOf(N) });
      live.proveEarly({ chainId: 1, number: N, hash: "0xnot-a-hash" }); // ignored
      const res = await morphoCycle(live);
      assert.equal(res.broadcast, 1, JSON.stringify(res.planSkips));
      assert.deepEqual(blockReads.sort(), [HOST_1, HOST_2], "block N read once per provider (the early proof), not again in execute");
      // a later cycle proves its own blocks again (an early proof is used by one execute only)
      blockReads.length = 0;
      await morphoCycle(live, morphoPlan({ opportunityId: "m-next" }));
      assert.deepEqual(blockReads.sort(), [HOST_1, HOST_2]);
    });
  });

  it("quorumEthCall: one answer and one error is unconfirmed; one upper-case twin is agreement; no hash is unbound", async () => {
    const probe = (provider, answer) => ({ provider, call: async () => (answer instanceof Error ? Promise.reject(answer) : answer) });
    const H = headHashOf(N);
    await assert.rejects(quorumEthCall([probe("a", CHECK_LIQ), probe("b", new Error("timeout"))], { to: VAULT, data: "0x" }, H), (e) => e.code === "SCAN_STATE_UNCONFIRMED");
    await assert.rejects(quorumEthCall([probe("a", CHECK_LIQ), probe("a", CHECK_LIQ)], { to: VAULT, data: "0x" }, H), (e) => e.code === "SCAN_STATE_UNCONFIRMED", "two URLs of one provider are one witness");
    await assert.rejects(quorumEthCall([probe("a", CHECK_LIQ), probe("b", `0x${word(0n)}${word(0n)}`)], { to: VAULT, data: "0x" }, H), (e) => e.code === "SCAN_STATE_MISMATCH");
    await assert.rejects(quorumEthCall([probe("a", CHECK_LIQ), probe("b", null)], { to: VAULT, data: "0x" }, H), (e) => e.code === "SCAN_STATE_MISMATCH", "a non-hex answer is a contradiction");
    assert.equal(await quorumEthCall([probe("a", CHECK_LIQ), probe("b", upper(CHECK_LIQ))], { to: VAULT, data: "0x" }, H), CHECK_LIQ.toLowerCase());
    await assert.rejects(quorumEthCall([probe("a", CHECK_LIQ), probe("b", CHECK_LIQ)], { to: VAULT, data: "0x" }, undefined), (e) => e.code === "SCAN_BLOCK_HASH_UNBOUND");
  });
});

// =====================================================================================================================
// W69 review round 2 (#824, OpenAI cross-vendor review): each finding's repro, failing on the round-1 head (759e02fa)
// =====================================================================================================================
describe("W69 r2 #824: the signer-plane proof is judged at submit time, and any answered disagreement refuses", () => {
  it("P1-1: a block proven early, then the signer head moves 4 blocks before execute: SCAN_SIGNER_HEAD_DRIFT, nothing signed", async () => {
    await withSession({}, async (live, mock) => {
      live.proveEarly({ chainId: 1, number: N, hash: headHashOf(N) });
      await new Promise((r) => setImmediate(r)); // (the early proof has started)
      mock.state.headNumber = N + 4n;
      assert.deepEqual(codesOf(await morphoCycle(live)), ["SCAN_SIGNER_HEAD_DRIFT"]);
      assert.equal(mock.state.relayLog.length, 0);
      // inside the limit (head N + 3) the same early proof is used and the plan is signed
      live.proveEarly({ chainId: 1, number: N, hash: headHashOf(N) });
      mock.state.headNumber = N + 3n;
      const res = await morphoCycle(live, morphoPlan({ opportunityId: "m-in-limit" }));
      assert.equal(res.broadcast, 1, JSON.stringify(res.planSkips ?? res.results));
    });
  });

  it("P1-1 (#823 merged): the plan targets the scan's newest head: one the signer plane has not reached is refused", async () => {
    await withSession({}, async (live, mock) => {
      assert.deepEqual(codesOf(await morphoCycle(live, morphoPlan({ freshBlock: N + 2n }))), ["SCAN_SIGNER_TARGET_BLOCK_AHEAD"]);
      assert.equal(mock.state.relayLog.length, 0);
      const res = await morphoCycle(live, morphoPlan({ opportunityId: "m-fresh", freshBlock: N + 1n }));
      assert.equal(res.broadcast, 0, "minBlockNumber N + 1: the signer at N signs nothing");
      assert.match(JSON.stringify(res.results), /HEAD_BEHIND_PLAN/);
    });
  });

  it("P2-3: an explicit revert is an answer: two successes never outvote it; an agreed revert or empty answer is no state", async () => {
    const H = headHashOf(N);
    const probe = (provider, answer) => ({ provider, call: async () => (answer instanceof Error ? Promise.reject(answer) : answer) });
    const reverted = () => Object.assign(new Error("execution reverted"), { rpcCode: 3, data: "0x08c379a0" });
    const call = { to: VAULT, data: "0x" };
    await assert.rejects(quorumEthCall([probe("a", CHECK_LIQ), probe("b", CHECK_LIQ), probe("c", reverted())], call, H), (e) => e.code === "SCAN_STATE_MISMATCH");
    await assert.rejects(quorumEthCall([probe("c", reverted()), probe("a", CHECK_LIQ), probe("b", CHECK_LIQ)], call, H), (e) => e.code === "SCAN_STATE_MISMATCH");
    await assert.rejects(quorumEthCall([probe("a", reverted()), probe("b", reverted())], call, H), (e) => e.code === "SCAN_STATE_EMPTY");
    await assert.rejects(quorumEthCall([probe("a", "0x"), probe("b", "0x")], call, H), (e) => e.code === "SCAN_STATE_EMPTY");
    // a transport failure is still no answer (never a disagreement): the other two agree
    assert.equal(await quorumEthCall([probe("a", CHECK_LIQ), probe("b", CHECK_LIQ), probe("c", transportDown())], call, H), CHECK_LIQ.toLowerCase());
  });

  it("P2-3: at startup a provider that sees no profitToken code refuses, even when its balanceOf timed out", async () => {
    const ok = (provider) => ({ provider, call: async (m) => (m === "eth_getCode" ? "0x6080604052" : `0x${word(0n)}`) });
    const route = { profitToken: LOAN, minYieldBps: 9_950, collaterals: [COLL] };
    const run = (c) => eulerProfitTokenProblems({ routes: new Map([[VAULT, route]]), chainId: 1, ethCall: null, probes: [ok("a"), ok("b"), c], signerAddress: A(0x5151), liquidatorSubAccountId: 255 });
    assert.deepEqual(await run(ok("c")), [], "honest: all three see a contract");
    for (const c of [
      { provider: "c", call: async (m) => (m === "eth_getCode" ? "0x" : Promise.reject(transportDown())) }, // no code, balanceOf timed out
      { provider: "c", call: async (m) => (m === "eth_getCode" ? Promise.reject(transportDown()) : Promise.reject(Object.assign(new Error("execution reverted"), { rpcCode: 3 }))) },
    ]) {
      const problems = await run(c);
      assert.equal(problems.length, 1, JSON.stringify(problems));
      assert.match(problems[0], /PROFIT_TOKEN_NO_CODE/);
    }
  });
});

// ---- #824 P1-2: the shared signer's fee and gas limit (keepers_evm #827 signer quorum) --------------------------------
/** Whether the shared signer has keepers_evm #827's quorumProviders (it refuses 0 before anything else when it does). */
const SIGNER_QUORUM_AVAILABLE = await signerQuorumEnforced();

describe("W69 r2 #824 P1-2: the shared signer is opened with a 2-provider quorum (keepers_evm #827)", () => {
  it("openHiddenEdgesLive asks the signer for quorumProviders 2 over distinct provider keys (deps.live cannot lower it)", async () => {
    let seen = null;
    const openSession = async (args) => {
      seen = args.deps;
      return SG.openEvmLiveSession(args);
    };
    await withSession({ openSession }, async () => {});
    assert.equal(seen?.quorumProviders, 2);
    assert.equal(typeof seen.providerKeyOf, "function");
    const [k1, k2] = [seen.providerKeyOf(RPC_URL), seen.providerKeyOf(RPC_URL_B)];
    assert.ok(k1 && k2 && k1 !== k2, `${k1} / ${k2}`);
    assert.equal(seen.providerKeyOf("https://a.onehost.io/k"), seen.providerKeyOf("https://b.onehost.io/k"), "one registrable domain is one witness");
  });

  it("with #827: one endpoint's gas estimate or later base fee is refused, never signed", { skip: SIGNER_QUORUM_AVAILABLE ? false : "keepers_evm #827 (quorumProviders) is not on this base yet" }, async () => {
    const signed = async (rewrite) => withSession({ rewrite }, async (live) => (await morphoCycle(live)).results ?? []);
    const terms = (results) => results.filter((r) => r.outcome === "BROADCAST").map((r) => [r.gasLimit, r.maxFeePerGas, r.maxPriorityFeePerGas]);
    const honest = terms(await signed(() => null));
    assert.deepEqual(honest, [["300000", "15000000000", "5000000000"]]);
    // provider 1 alone answers a 48,000 gas estimate (before #827: a 48,000-based limit was signed). #827 round 2
    // requires the estimates to agree within 2%: the lone lie is refused, nothing signed (not signed at the baseline)
    const estimate = await signed((host, body) => (host === HOST_1 && body.method === "eth_estimateGas" ? { result: toQuantity(48_000n) } : null));
    assert.deepEqual(terms(estimate), [], JSON.stringify(estimate));
    assert.deepEqual(estimate.map((r) => r.outcome), ["SIMULATION_FAILED"], JSON.stringify(estimate));
    assert.match(estimate[0].reason, /^ESTIMATE_PROVIDER_DISAGREEMENT: /);
    // provider 1 answers the armed boundary honestly, then a 3 gwei base fee to the signer's own head read (before
    // #827: a 13 gwei cap was signed): refused, nothing signed
    let latestReads = 0;
    const laterFee = await signed((host, body, mock) => {
      if (host !== HOST_1 || body.method !== "eth_getBlockByNumber" || body.params?.[0] !== "latest") return null;
      latestReads += 1;
      return latestReads <= 1 ? null : { result: { number: toQuantity(mock.state.headNumber), hash: headHashOf(mock.state.headNumber), timestamp: toQuantity(NOW_S), baseFeePerGas: toQuantity(3n * GWEI) } };
    });
    assert.deepEqual(terms(laterFee), [], JSON.stringify(laterFee));
    assert.match(JSON.stringify(laterFee), /BASE_FEE_MISMATCH/);
  });
});

// =====================================================================================================================
// W69 review round 3 (#824 with keepers_evm #827 merged, OpenAI cross-vendor review of bd09595d): honest one-block skew
// =====================================================================================================================
/**
 * Two honest signer providers one block apart: `aheadHost` is at N + 1 from the start, the other at N until its
 * `catchUpOn`-th latest-block read in the cycle (Infinity: never). Block N + 1 is the same block on both (headHashOf).
 */
function honestSkew(aheadHost, catchUpOn) {
  const latestReads = { [HOST_1]: 0, [HOST_2]: 0 };
  const rewrite = (host, body) => {
    const isHead = body.method === "eth_getBlockByNumber" && body.params?.[0] === "latest";
    if (isHead) latestReads[host] += 1;
    const atNext = host === aheadHost || latestReads[host] >= catchUpOn;
    if (!atNext || !["eth_blockNumber", "eth_getBlockByNumber"].includes(body.method)) return null;
    if (body.method === "eth_blockNumber") return { result: toQuantity(N + 1n) };
    if (!["latest", toQuantity(N + 1n)].includes(body.params[0])) return null;
    return { result: { number: toQuantity(N + 1n), hash: headHashOf(N + 1n), timestamp: toQuantity(NOW_S), baseFeePerGas: toQuantity(5n * GWEI) } };
  };
  return { rewrite, latestReads, lagHost: aheadHost === HOST_1 ? HOST_2 : HOST_1 };
}
const resetReads = (reads) => { reads[HOST_1] = 0; reads[HOST_2] = 0; };

describe("W69 r3 #824 + #827: honest providers one block apart with the scan's freshBlock floor are sent once the lagging one catches up", () => {
  it("Codex repro: the scan pins N (2 providers) with freshBlock N + 1; Morpho in both provider orders is sent after a catch-up read", async () => {
    for (const aheadHost of [HOST_1, HOST_2]) {
      const pinned = await quorum(aheadHost === HOST_1 ? scanRpc(chainNode({ head: N + 1n }), chainNode({ head: N })) : scanRpc(chainNode({ head: N }), chainNode({ head: N + 1n })));
      assert.deepEqual([pinned.head.number, pinned.freshHead.number], [N, N + 1n]);
      // the lagging provider reaches N + 1 one read after the signer's quorum round (boundary read, quorum read, catch-up read)
      const skew = honestSkew(aheadHost, 3);
      await withSession({ rewrite: skew.rewrite }, async (live, mock) => {
        resetReads(skew.latestReads);
        const res = await morphoCycle(live, morphoPlan({ freshBlock: pinned.freshHead.number }));
        // before r3 (#827 at 4a7f0614): broadcast 0, STALE_HEAD HEAD_BEHIND_PLAN: block 22000000 < 22000001
        assert.equal(res.broadcast, 1, `${aheadHost} ahead: ${JSON.stringify(res.results ?? res.planSkips)}`);
        assert.ok(mock.state.relayLog.length > 0);
        assert.ok(skew.latestReads[skew.lagHost] > skew.latestReads[aheadHost], `the lagging provider alone was read again: ${JSON.stringify(skew.latestReads)}`);
      });
    }
  });

  it("Codex repro: Euler on the same skew (freshBlock N + 1, provider 2 ahead) is sent after a catch-up read", async () => {
    const skew = honestSkew(HOST_2, 3);
    await withSession({ euler: true, rewrite: skew.rewrite }, async (live, mock) => {
      const euler = eulerScan(mock.signer.address);
      euler.summary.freshBlock = N + 1n;
      resetReads(skew.latestReads);
      const res = await live.execute({ morpho: { plans: [] }, euler, nowMs: NOW });
      assert.equal(res.broadcast, 1, JSON.stringify(res.results ?? res.planSkips));
      assert.ok(mock.state.relayLog.length > 0);
    });
  });

  it("a lagging provider that never reaches the floor is still refused (HEAD_BEHIND_PLAN after the bounded catch-up), nothing signed", async () => {
    const skew = honestSkew(HOST_2, Infinity);
    await withSession({ rewrite: skew.rewrite }, async (live, mock) => {
      const t0 = performance.now();
      const res = await morphoCycle(live, morphoPlan({ freshBlock: N + 1n }));
      assert.equal(res.broadcast, 0);
      assert.equal(mock.state.relayLog.length, 0);
      assert.match(JSON.stringify(res.results), /HEAD_BEHIND_PLAN: block 22000000 < 22000001 after \d+ catch-up read/);
      assert.ok(performance.now() - t0 < SG.HEAD_CATCH_UP_MS + 1_000, "bounded by the catch-up cap");
    });
  });
});

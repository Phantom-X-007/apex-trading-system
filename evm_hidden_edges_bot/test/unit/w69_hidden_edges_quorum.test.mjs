/**
 * W69 (Lane B): the >= 2-provider trust of evm_hidden_edges_bot, driven directly (the attack matrix drives it through
 * whole cycles with one hostile provider first on every plane).
 *   1. armed preflight: every plane (signer, Morpho scan, Euler scan) names >= 2 distinct providers, before any I/O;
 *   2. scan plane (openScanQuorum, Borrow-log discovery): head, pinned reads and log windows from every provider;
 *   3. the five ways a sibling quorum fix failed review: a field compared with itself, honest providers a block apart
 *      refused, a provider down at start written off for good, equivalent encodings compared as different, and a
 *      missing answer counted as agreement.
 * Offline: every RPC is an in-memory node; keys are derived at run time and never signed for a real chain.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, it } from "node:test";

import * as SG from "../../../keepers_evm/evm_live_signer.mjs";
import { GWEI, RPC_URL, RPC_URL_B, armedEnv, headHashOf, tempDir, word, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { hiddenEdgesLiveSpec } from "../../hidden_edges_live_plans.mjs";
import { buildConfig, openHiddenEdgesLive } from "../../hidden_edges_runner.mjs";
import { BORROW_EVENT_SIG, discoverMarketBorrowersBounded } from "../../morpho_preliq_watcher.mjs";
import { FN_AGGREGATE3, MULTICALL3_ADDRESS, abiDecode, abiEncode, createCircuitBreaker, defineFn, eventTopic, makeFailoverRpc, openScanQuorum, toQuantity } from "../../rpc_and_safety.mjs";

const NOW = 1_800_000_000_000;
const NOW_S = BigInt(NOW / 1_000);
const N = 22_000_000n;
const A = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const EXECUTOR = A(0xe5e5);
const EVC = A(0xec0);
const MARKET = `0x${"ab".repeat(32)}`;
const MORPHO = A(0xb10);
const HOST_A = "https://rpc-a.provider-a.invalid/k";
const HOST_B = "https://rpc-b.provider-b.invalid/k";
const upper = (h) => `0x${String(h).slice(2).toUpperCase()}`;
const transportDown = () => Object.assign(new Error("connect ECONNREFUSED"), { transport: true });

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
    const discover = (a, b) => discoverMarketBorrowersBounded({ rpc: scanRpc(a, b), morpho: MORPHO, marketId: MARKET, headNumber: N, maxBlocks: 500, quorum: true });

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

// W68 review round 3 (Lane B) — regression tests for the cross-vendor reviewer's REQUEST_CHANGES on PR #738:
//   P1-a  a burst of range-limit answers halved the discovery chunk to <= 4 blocks and it never grew back: the 64-block
//         tail no longer fit the 16-request budget, so every later cycle was DISCOVERY_BEHIND and a new borrower at the
//         tip was never found. Accepted reads now grow the chunk back toward the window.
//   P1-b  a lagging head (a later answer below an earlier one) left the stored range above the head: the backfill asked
//         eth_getLogs for blocks above the head and either failed or reported a false "complete" with a borrower the
//         head cannot see. No window above the head is ever asked now, the cycle is not complete, the stored range is
//         kept, and the scan resumes when the head reaches it. "beyond current head" is not a range-size limit.
//   P2-a  an Euler plan whose batch simulation reverts kept its rank and a signer slot every cycle, starving the
//         healthy plans below it. It now sits out a bounded, deterministic number of cycles.
//   P2-b  ARMED_EXECUTION_CHAIN_IDS listed chains the shared signer refuses (17000, 560048).
// Offline: mocked read-only RPC and the in-memory relay / sequencer harness. No network, no real key, no broadcast to
// any real endpoint. No wall-clock assertion: behaviour and counters only.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, it } from "node:test";

import * as SG from "../../../keepers_evm/evm_live_signer.mjs";
import { GWEI, RPC_URL, RPC_URL_B, armedEnv, createMockEvm as createMockEvmAt, headHashOf, tempDir, word as w64, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import * as LP from "../../hidden_edges_live_plans.mjs";
import * as R from "../../hidden_edges_runner.mjs";
import * as S from "../../rpc_and_safety.mjs";
import * as W from "../../morpho_preliq_watcher.mjs";
import * as EUL from "../../euler_evc_scanner.mjs";

const WAD = 10n ** 18n;
const E6 = 10n ** 6n;
const NOW = 1_795_737_600_000;
// W68 round 8 (R7-2b): the mock chain stamps its head from this file's fixed clock, not the wall clock
const createMockEvm = (o = {}) => createMockEvmAt({ now: () => NOW, ...o });
const HEAD = 21_000_000n;
const WINDOW = 7_200n;
const addr = (i) => `0x${BigInt(i).toString(16).padStart(40, "0")}`;
const topicOf = (a) => `0x${"0".repeat(24)}${a.slice(2)}`;
const q = (n) => `0x${BigInt(n).toString(16)}`;
const MORPHO = addr(0xb10);
const MKT = `0x${"a1".repeat(32)}`;
const PRELIQ = addr(0xa15);
const ORACLE = addr(0x0c1);
const LOAN = addr(0x05dc);
const PRICE = 3_000n * 10n ** 24n;
const STATIC = addr(0x1001);
const statics = [{ marketId: MKT, borrower: STATIC, preLiquidation: PRELIQ, loanPriceUsd: "1" }];

/**
 * Read-only in-memory Morpho chain. `logs(from, to, head)` may throw (a provider answer) or return undefined (serve the
 * events). Records every eth_getLogs window asked.
 */
function mockChain({ head = HEAD, events = [], logs = null } = {}) {
  const sel = Object.fromEntries(Object.entries(W.ABI).map(([k, f]) => [f.selector, k]));
  const chain = {
    head, events, logs, windows: [],
    async call(method, params = []) {
      S.assertReadOnlyMethod(method);
      if (method === "eth_chainId") return q(1n);
      if (method === "eth_getBlockByNumber") return { number: q(chain.head), timestamp: q(BigInt(NOW / 1000)), baseFeePerGas: "0x1" };
      if (method === "eth_gasPrice") return q(1_000_000_000n);
      if (method === "eth_getLogs") {
        const f = params[0];
        const from = BigInt(f.fromBlock);
        const to = BigInt(f.toBlock);
        chain.windows.push([from, to]);
        if (chain.logs) {
          const out = chain.logs(from, to, chain.head);
          if (out !== undefined) return out;
        }
        return chain.events.filter((e) => e.block >= from && e.block <= to)
          .map((e) => ({ address: MORPHO, topics: [f.topics[0], MKT, topicOf(e.borrower), topicOf(addr(9))], blockNumber: q(e.block), data: "0x" }));
      }
      if (method === "eth_call") {
        const [calls] = S.abiDecode(S.FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
        const rows = calls.map(([, , cd]) => {
          const name = sel[cd.slice(0, 10)];
          const out = (v) => [true, S.abiEncode(W.ABI[name].outTypes, v)];
          switch (name) {
            case "market": return out([10_000_000n * E6, 0n, 9_000_000n * E6, 9_000_000n * E6 * E6, BigInt(NOW / 1000), 0n]);
            case "idToMarketParams": return out([LOAN, addr(0xe7), ORACLE, addr(0x1e1), 860n * 10n ** 15n]);
            case "preLiquidationParams": return out([800n * 10n ** 15n, 500n * 10n ** 15n, WAD, 1_010n * 10n ** 15n, 1_050n * 10n ** 15n, ORACLE]);
            case "position": return out([0n, 24_900n * E6 * E6, 10n * WAD]);
            case "isAuthorized": return out([true]);
            case "rateAtTarget": return out([(40n * 10n ** 15n) / W.SECONDS_PER_YEAR]);
            case "oraclePrice": return out([PRICE]);
            case "decimals": return out([6n]);
            default: return [false, "0x"];
          }
        });
        return S.abiEncode(S.FN_AGGREGATE3.outTypes, [rows]);
      }
      throw new Error(`unexpected ${method}`);
    },
  };
  return chain;
}
const cfgFor = (blocks = WINDOW) => W.morphoConfigFromEnv({
  MORPHO_RPC_URLS: "https://x.test", MORPHO_BLUE: MORPHO, MORPHO_TARGETS_FILE: "t.json", MORPHO_NATIVE_PRICE_USD: "3000", MORPHO_DISCOVERY_BLOCKS: String(blocks),
});
const scan = (cfg, chain, morphoState) => W.scanMorpho({ cfg, rpc: chain, nowMs: NOW, readFile: () => ({ targets: statics }), cycle: 8, morphoState });
const found = (out) => [...new Set(out.results.map((r) => r.borrower))].filter((b) => b !== STATIC).sort();
const errorsOf = (out) => out.summary.discoveryErrors;
const complete = (out) => errorsOf(out).length === 0 && out.summary.discoveryBacklogBlocks === 0n;
const rangeLimit = () => new S.RpcAnswerError("query timeout / limit exceeded", -32005);
const beyondHead = () => new S.RpcAnswerError("block range extends beyond current head block", -32000);

// =================================================================================================================
describe("W68 round 3 P1-a: a burst of range-limit answers never leaves discovery permanently behind", () => {
  for (const [label, burst, step] of [["5 refusals, head still", 5, 0n], ["5 refusals, +1 block a cycle", 5, 1n], ["4 refusals, +1 block a cycle", 4, 1n]]) {
    it(`${label}: the chunk grows back, discovery completes and catches up to the head (before: chunk stuck <= 4, DISCOVERY_BEHIND forever)`, async () => {
      const cfg = cfgFor();
      let refuse = 0;
      const chain = mockChain({ logs: () => { if (refuse > 0) { refuse -= 1; throw rangeLimit(); } return undefined; } });
      const state = W.createMorphoScanState();
      assert.ok(complete(await scan(cfg, chain, state)), "cycle 1 is clean");
      chain.head = HEAD + 1n;
      refuse = burst; // a short burst on the 65-block tail: 65 -> 32 -> 16 -> 8 -> 4 (-> 2)
      const hit = await scan(cfg, chain, state);
      assert.equal(complete(hit), false, "the burst cycle does not claim completeness");
      // W68 round 4: the tip is read first, so the burst also refuses the 1-block tip read (an error that ends the
      // cycle, never a range limit) instead of halving the tail all the way down; it still shrinks the chunk
      assert.ok(state.discovery.get(MKT).chunk < WINDOW, `the burst shrank the chunk to ${state.discovery.get(MKT).chunk}`);
      refuse = 0; // the burst is over: what the tip-first cycle did not consume never reaches the healthy cycles
      // a healthy provider from here on; a new borrower opens a position at the tip every cycle
      const tip = addr(0xbeef);
      let firstComplete = null;
      let completeCycles = 0;
      for (let c = 1; c <= 30; c++) {
        chain.head += step;
        chain.events = [{ borrower: tip, block: chain.head }];
        chain.windows.length = 0;
        const out = await scan(cfg, chain, state);
        assert.ok(chain.windows.length <= W.MORPHO_DISCOVERY_MAX_REQUESTS);
        assert.ok(chain.windows.every(([, to]) => to <= chain.head), "never a window above the head");
        if (complete(out)) {
          completeCycles += 1;
          firstComplete ??= c;
          assert.deepEqual(found(out), [tip], "the tip borrower is found");
          assert.deepEqual(found(out), found(await scan(cfg, chain, null)), "and equals a stateless scan");
          assert.equal(state.discovery.get(MKT).hi, chain.head, "the cursor is at the head");
        }
      }
      assert.ok(firstComplete !== null && firstComplete <= 2, `caught up by cycle ${firstComplete}`);
      assert.ok(completeCycles >= 29, `${completeCycles} of 30 healthy cycles complete`);
      assert.equal(state.discovery.get(MKT).chunk, WINDOW, "the chunk is back at its configured maximum");
    });
  }

  it("a persistent provider cap is still respected: a refused span is not asked again until enough reads were accepted", async () => {
    // a 100-block provider, the loop 1,000 blocks behind every cycle: a refused probe at most once per 16 accepted reads
    const cfg = cfgFor();
    const chain = mockChain({ logs: (from, to) => (to - from + 1n > 100n ? (() => { throw rangeLimit(); })() : undefined) });
    const state = W.createMorphoScanState();
    let accepted = 0;
    let refused = 0;
    let completes = 0;
    for (let c = 1; c <= 40; c++) {
      chain.windows.length = 0;
      const out = await scan(cfg, chain, state);
      const r = chain.windows.filter(([a, b]) => b - a + 1n > 100n).length;
      refused += r;
      accepted += chain.windows.length - r;
      if (complete(out)) {
        completes += 1;
        assert.deepEqual(found(out), found(await scan(cfg, mockChain({ head: chain.head, events: chain.events }), null)));
      }
      chain.head += 150n;
    }
    assert.ok(completes > 0);
    // the first cycle walks 7,200 -> 100 (7 refusals); after that refusals are bounded by the forget rule
    assert.ok(refused - 7 <= Math.ceil(accepted / W.MORPHO_DISCOVERY_CEILING_FORGET_READS) * 7, `${refused} refused / ${accepted} accepted`);
    assert.ok(refused < accepted / 2, `${refused} refused / ${accepted} accepted`);
  });
});

// =================================================================================================================
describe("W68 round 3 P1-b: a lagging head never reads above itself and never reports a false 'complete'", () => {
  /** Cycle 1 completes at HEAD; cycle 2 sees HEAD + 7,150 and its read fails (lo -> HEAD - 49); cycle 3 lags. */
  const lagSetup = async (logs) => {
    const cfg = cfgFor();
    let failOnce = false;
    const chain = mockChain({
      events: [{ borrower: addr(0xf00d), block: HEAD - 52n }],
      logs: (from, to, head) => {
        if (failOnce) {
          failOnce = false;
          throw new S.RpcTransportError("socket hang up", { network: true });
        }
        return logs ? logs(from, to, head) : undefined;
      },
    });
    const state = W.createMorphoScanState();
    assert.ok(complete(await scan(cfg, chain, state)));
    chain.head = HEAD + 7_150n;
    failOnce = true;
    assert.equal(complete(await scan(cfg, chain, state)), false);
    assert.equal(state.discovery.get(MKT).lo, HEAD - 49n);
    return { cfg, chain, state };
  };

  it("a strict endpoint (refuses windows above its head): nothing above the head is asked (before: 14 windows above it)", async () => {
    const { cfg, chain, state } = await lagSetup((from, to, head) => (to > head ? (() => { throw beyondHead(); })() : undefined));
    const before = { ...state.discovery.get(MKT), byBlock: new Map(state.discovery.get(MKT).byBlock) };
    chain.head = HEAD - 60n;
    chain.windows.length = 0;
    const out = await scan(cfg, chain, state);
    assert.deepEqual(chain.windows.filter(([, to]) => to > chain.head), [], "no window above the head");
    assert.equal(complete(out), false);
    assert.equal(errorsOf(out)[0].code, "DISCOVERY_HEAD_LAGGING");
    assert.equal(out.summary.discoveryBacklogBlocks, WINDOW, "none of this head's window is known");
    const after = state.discovery.get(MKT);
    assert.equal(after.lo, before.lo, "st.lo never moves backwards");
    assert.equal(after.hi, before.hi);
    assert.equal(after.chunk, before.chunk, "the chunk did not shrink");
    assert.deepEqual([...after.byBlock.keys()], [...before.byBlock.keys()]);
  });

  it("a load-balanced endpoint (answers above its head): no false 'complete' and no borrower the head cannot see (before: complete with it)", async () => {
    const { cfg, chain, state } = await lagSetup(null);
    chain.head = HEAD - 60n;
    chain.windows.length = 0;
    const out = await scan(cfg, chain, state);
    assert.equal(complete(out), false, "not complete");
    assert.deepEqual(chain.windows, [], "nothing read");
    assert.deepEqual(found(out), [], "the Borrow at HEAD - 52 is above this head and was never read");
    assert.deepEqual(found(await scan(cfg, chain, null)), []);
    // the head reaches the stored range again: the scan resumes there and equals a stateless scan
    for (const h of [HEAD - 51n, HEAD - 50n, HEAD + 7_151n, HEAD + 7_160n]) {
      chain.head = h;
      const back = await scan(cfg, chain, state);
      if (h === HEAD - 51n) assert.equal(errorsOf(back)[0]?.code, "DISCOVERY_HEAD_LAGGING", "one block short of the stored range: still lagging");
      if (h === HEAD - 50n) {
        assert.equal(errorsOf(back)[0]?.code, undefined, `head ${h} touches the stored range: no lag error`);
      }
      if (complete(back)) assert.deepEqual(found(back), found(await scan(cfg, chain, null)), `head ${h}`);
    }
    assert.ok(complete(await scan(cfg, chain, state)));
  });

  it("an endpoint that stays behind for MORPHO_DISCOVERY_LAG_RESET_CYCLES cycles is answered with a fresh window of its own head", async () => {
    const { cfg, chain, state } = await lagSetup(null);
    chain.head = HEAD - 60n;
    for (let c = 1; c <= W.MORPHO_DISCOVERY_LAG_RESET_CYCLES; c++) {
      const out = await scan(cfg, chain, state);
      assert.equal(errorsOf(out)[0].code, "DISCOVERY_HEAD_LAGGING", `cycle ${c}`);
      assert.equal(state.discovery.get(MKT).lo, HEAD - 49n);
    }
    const fresh = await scan(cfg, chain, state);
    assert.ok(complete(fresh), JSON.stringify(errorsOf(fresh)));
    assert.deepEqual(found(fresh), found(await scan(cfg, chain, null)));
    assert.ok(chain.windows.every(([, to]) => to <= HEAD + 7_150n));
  });

  it("'beyond current head' and its equivalents are not range-size limits; real range limits still are", async () => {
    for (const msg of [
      "block range extends beyond current head block", "toBlock is beyond the current head", "requested block is greater than the current head block",
      "block range is past the latest block", "header not found", "unknown block", "One of the blocks specified in filter (fromBlock, toBlock or blockHash) cannot be found.",
    ]) {
      for (const code of [-32000, -32602, -32005]) {
        assert.equal(W.isLogRangeLimitError(new S.RpcAnswerError(msg, code)), false, `${code} ${msg}`);
      }
      assert.equal(W.LOG_RANGE_LIMIT_RE.test(msg), false, msg);
    }
    for (const msg of ["block range exceeds max 1000 blocks", "query returned more than 10000 results", "eth_getLogs block range limit exceeded (max 500 blocks)", "block range is too wide", "exceed maximum block range: 2000"]) {
      assert.equal(W.isLogRangeLimitError(new S.RpcAnswerError(msg, -32000)), true, msg);
    }
    assert.equal(W.isLogRangeLimitError(new S.RpcAnswerError("limit exceeded", -32005)), true);
    // a provider that answers "beyond current head" to every read: the chunk keeps its size and the cycle fails closed
    const cfg = cfgFor();
    const chain = mockChain();
    const state = W.createMorphoScanState();
    assert.ok(complete(await scan(cfg, chain, state)));
    chain.head = HEAD + 1n;
    chain.logs = () => { throw beyondHead(); };
    chain.windows.length = 0;
    const out = await scan(cfg, chain, state);
    assert.equal(chain.windows.length, 1, "asked once, never halved and retried");
    assert.equal(state.discovery.get(MKT).chunk, WINDOW, "the chunk did not shrink");
    assert.equal(complete(out), false);
    assert.match(errorsOf(out)[0].detail, /beyond current head/);
  });
});

// =================================================================================================================
// Armed-session fixtures (the in-memory EVM, relay and sequencer; no real key, no network)
const EXECUTOR = addr(0xe5e5);
const EVC = addr(0xec0);
const VAULT = addr(0xee);
const COLL = addr(0xa1);
const ETH_USD = 3_000_000_000n;
const eulerRoute = (chainId) => ({
  chainId, minYieldBps: 9_950, collaterals: [COLL], profitToken: "0x0000000000000000000000000000000000000010", profitTokenDecimals: 6, profitTokenPriceUsd: "1",
  items: [{ kind: "verifyDebtMax", verifier: addr(0x5f), vault: "$LIABILITY_VAULT", account: "$LIQUIDATOR", amountMax: "0" }],
});
const readyEuler = (liquidator, over = {}) => ({
  kind: "EULER_EVC_BATCH_PLAN", wouldExecute: true, opportunityId: "e1", vault: VAULT, violator: addr(0x77), liquidatorSubAccount: liquidator,
  expectedNetUsdMicro: 80_000_000n, steps: [{ op: "Vault.liquidate", collateral: COLL }], ...over,
});
const checkLiquidationOk = ({ to }) => (to === VAULT ? { result: `0x${w64(1_000n)}${w64(10_000n)}` } : null);
const sentCount = (mock) => mock.state.relayLog.length + mock.state.sequencerLog.length;

async function withArmed({ euler, onCall }, run) {
  const dir = tempDir();
  // the route's profit token is a contract that answers balanceOf (checked at session open since W68 round 3)
  const token = (c) => (c.to === "0x0000000000000000000000000000000000000010" && String(c.data).startsWith(SG.functionSelector("balanceOf(address)")) ? { result: `0x${w64(0n)}` } : null);
  const mock = createMockEvm({ chainId: 1, executor: EXECUTOR, baseFeeWei: 5n * GWEI, onCall: (c) => onCall(c) ?? token(c) });
  const fetchWithCode = async (url, init) => {
    const body = JSON.parse(init.body);
    if (body.method === "eth_getCode" && String(body.params?.[0]).toLowerCase() === "0x0000000000000000000000000000000000000010") {
      return { status: 200, ok: true, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result: "0x6080604052" }) };
    }
    return mock.fetchImpl(url, init);
  };
  try {
    const keyFile = writeKeyFile(dir);
    const env = {
      ...armedEnv("HIDDEN_EDGES", { keyFile, chainId: 1, executor: EXECUTOR, extra: { HIDDEN_EDGES_LIVE_RPC_URLS_1: `${RPC_URL},${RPC_URL_B}` } }),
      HIDDEN_EDGES_NATIVE_USD: "3000", MORPHO_CHAIN_ID: "1", EULER_CHAIN_ID: "1", EULER_ENABLED: "1",
      HIDDEN_EDGES_EULER_ROUTES_JSON: JSON.stringify({ [VAULT]: euler }), EULER_EVC: EVC, EULER_LIQUIDATOR_OWNER: mock.signer.address,
    };
    const arming = SG.resolveLiveArming(env, LP.hiddenEdgesLiveSpec(env));
    assert.equal(arming.armed, true);
    assert.equal(arming.config.maxPlansPerCycle, 4);
    const cfg = R.buildConfig({ ...env, HIDDEN_EDGES_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "state") });
    const breaker = S.createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => NOW });
    const live = await R.openHiddenEdgesLive({
      env, cfg, armedConfig: arming.config, breaker, deps: { live: { fetchImpl: fetchWithCode, lockDir: path.join(dir, "locks"), haltFiles: [] } }, now: () => NOW,
    });
    try {
      return await run({ live, mock, liquidator: LP.evcSubAccount(mock.signer.address, 255) });
    } finally {
      live.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

// =================================================================================================================
describe("W68 round 3 P2-a: an Euler plan whose batch simulation reverts cannot starve the healthy plans below it", () => {
  const BAD = [0, 1, 2, 3].map((i) => addr(0xbad0000 + i));
  const GOOD = addr(0x600d0001);
  const hex = (a) => a.slice(2).toLowerCase();

  it("four reverting plans ranked above a healthy one: the healthy plan is signed on the next cycle (before: never)", async () => {
    // the EVC batch of a BAD violator reverts in the signer's simulation; the GOOD one simulates
    const onCall = (c) => {
      const ok = checkLiquidationOk(c);
      if (ok) return ok;
      if (c.to === EVC && BAD.some((b) => String(c.data).toLowerCase().includes(hex(b)))) return { revert: "0x" };
      return null;
    };
    await withArmed({ euler: eulerRoute(1), onCall }, async ({ live, mock, liquidator }) => {
      const plans = [
        ...BAD.map((v, i) => readyEuler(liquidator, { opportunityId: `bad-${i}`, violator: v, expectedNetUsdMicro: 1_000_000_000n })),
        readyEuler(liquidator, { opportunityId: "good", violator: GOOD, expectedNetUsdMicro: 80_000_000n }),
      ];
      const c1 = await live.execute({ morpho: { plans: [] }, euler: { summary: { block: 20_000_000n, blockHash: headHashOf(20_000_000n) }, plans }, nowMs: NOW });
      assert.deepEqual(c1.results.map((r) => [r.id, r.outcome]), BAD.map((_, i) => [`euler_evc:bad-${i}`, "SIMULATION_FAILED"]));
      assert.deepEqual(c1.planSkips.map((s) => [s.id, s.reason.split(":")[0]]), [["euler_evc:good", "MAX_PLANS_PER_CYCLE"]]);
      assert.equal(sentCount(mock), 0);
      // cycle 2: the reverting plans sit out, the healthy one takes a slot and is signed
      const c2 = await live.execute({ morpho: { plans: [] }, euler: { summary: { block: 20_000_000n, blockHash: headHashOf(20_000_000n) }, plans }, nowMs: NOW });
      assert.deepEqual(c2.results.map((r) => [r.id, r.outcome]), [["euler_evc:good", "BROADCAST"]], JSON.stringify(c2.results));
      assert.deepEqual(c2.planSkips.map((s) => [s.id, s.reason.split(":")[0]]), BAD.map((_, i) => [`euler_evc:bad-${i}`, "SIM_REVERT_COOLDOWN"]));
      assert.equal(c2.broadcast, 1);
      assert.equal(mock.bundleTxs().length > 0, true);
      assert.equal(live.eulerCooldown.size, 4);
    });
  });

  it("the cool-down is bounded and deterministic: 2^n cycles after the n-th revert in a row, capped, cleared by a broadcast", () => {
    const cd = LP.createSimRevertCooldown({ maxCycles: 8, maxEntries: 3 });
    const fail = (id, cycle) => cd.record([{ id, source: "euler_evc", outcome: "SIMULATION_FAILED" }], cycle);
    const coolingAt = (id, from, to) => Array.from({ length: to - from + 1 }, (_, k) => from + k).filter((c) => cd.reasonFor(id, c) !== null);
    fail("a", 1);
    assert.deepEqual(coolingAt("a", 2, 10), [2, 3], "1st revert: 2 cycles out, read again at 4");
    fail("a", 4);
    assert.deepEqual(coolingAt("a", 5, 12), [5, 6, 7, 8], "2nd: 4 cycles");
    fail("a", 9);
    fail("a", 18);
    fail("a", 27);
    assert.deepEqual(coolingAt("a", 28, 40), [28, 29, 30, 31, 32, 33, 34, 35], "capped at maxCycles");
    cd.record([{ id: "a", source: "euler_evc", outcome: "BROADCAST" }], 36);
    assert.equal(cd.reasonFor("a", 37), null, "a broadcast clears it");
    // other sources and other outcomes never count
    cd.record([{ id: "m", source: "morpho_preliq", outcome: "SIMULATION_FAILED" }, { id: "x", source: "euler_evc", outcome: "SKIPPED" }], 40);
    assert.equal(cd.size, 0);
    // bounded memory: the entry that cools down first is dropped (ties by id)
    fail("p", 50);
    fail("q", 50);
    fail("r", 51);
    fail("s", 52);
    assert.equal(cd.size, 3);
    assert.equal(cd.reasonFor("p", 51), null, "p (earliest, smallest id) was dropped");
    assert.notEqual(cd.reasonFor("q", 51), null);
    assert.notEqual(cd.reasonFor("s", 53), null);
  });

  it("the builder skips a cooling plan before any read, so it takes no slot of the cut", async () => {
    const signer = SG.createSigner(`0x${"5a".repeat(32)}`);
    const liquidator = LP.evcSubAccount(signer.address, 255);
    const reads = [];
    const { plans, skipped } = await LP.buildEulerEvcPlans({
      scanBlock: 20_000_000n, eulerPlans: [readyEuler(liquidator, { opportunityId: "hot", violator: addr(0x111), expectedNetUsdMicro: 9_000_000_000n }), readyEuler(liquidator, { opportunityId: "ok", violator: addr(0x222) })],
      routes: new Map([[VAULT, eulerRoute(1)]]), evc: EVC, chainId: 1, signerAddress: signer.address, liquidatorSubAccountId: 255, nowMs: NOW, nativeUsdMicro: ETH_USD,
      maxPlans: 1, cooldown: (key) => (key.startsWith("euler_evc:hot|") ? "reverted" : null),
      ethCall: async (_cid, { data }) => {
        reads.push(data);
        return `0x${w64(1_000n)}${w64(10_000n)}`;
      },
    });
    assert.deepEqual(plans.map((p) => p.id), ["euler_evc:ok"]);
    assert.deepEqual(skipped.map((s) => [s.id, s.reason.split(":")[0]]), [["euler_evc:hot", "SIM_REVERT_COOLDOWN"]]);
    assert.equal(reads.length, 1, "the cooling plan was not read");
  });

  // ---- PR #738 round-3 review (P2): the cool-down must key on the exact plan, not a truncated id ----------------------
  it("scanned ids are distinct across all 256 EVC sub-accounts of one owner and pass reqId (before: one id for all 256)", () => {
    const owner = addr(0x12345678);
    const vault = addr(0xeeeeee);
    const ids = EUL.enumerateSubAccounts(owner).map(({ address }) => EUL.eulerOpportunityId("ethereum", vault, address));
    assert.equal(new Set(ids).size, 256);
    for (const id of ids) assert.equal(S.reqId("opportunityId", id), id);
    // the longest chain name still fits
    assert.equal(S.reqId("opportunityId", EUL.eulerOpportunityId("x".repeat(40), vault, owner)).length <= 96, true);
  });

  it("a reverting sub-account does not cool down its healthy sibling, even ranked above it (before: both skipped)", async () => {
    const owner = addr(0x12345678);
    const [sub0, sub1] = [0, 1].map((i) => EUL.deriveEvcSubAccount(owner, i));
    const onCall = (c) => {
      const ok = checkLiquidationOk(c);
      if (ok) return ok;
      if (c.to === EVC && String(c.data).toLowerCase().includes(hex(sub0))) return { revert: "0x" };
      return null;
    };
    await withArmed({ euler: eulerRoute(1), onCall }, async ({ live, mock, liquidator }) => {
      const p0 = readyEuler(liquidator, { opportunityId: EUL.eulerOpportunityId("ethereum", VAULT, sub0), violator: sub0, expectedNetUsdMicro: 1_000_000_000n });
      const p1 = readyEuler(liquidator, { opportunityId: EUL.eulerOpportunityId("ethereum", VAULT, sub1), violator: sub1, expectedNetUsdMicro: 80_000_000n });
      const c1 = await live.execute({ morpho: { plans: [] }, euler: { summary: { block: 20_000_000n, blockHash: headHashOf(20_000_000n) }, plans: [p0] }, nowMs: NOW });
      assert.deepEqual(c1.results.map((r) => r.outcome), ["SIMULATION_FAILED"]);
      const c2 = await live.execute({ morpho: { plans: [] }, euler: { summary: { block: 20_000_000n, blockHash: headHashOf(20_000_000n) }, plans: [p0, p1] }, nowMs: NOW });
      assert.deepEqual(c2.results.map((r) => [r.id, r.outcome]), [[`euler_evc:${p1.opportunityId}`, "BROADCAST"]], JSON.stringify(c2));
      assert.deepEqual(c2.planSkips.map((s) => [s.id, s.reason.split(":")[0]]), [[`euler_evc:${p0.opportunityId}`, "SIM_REVERT_COOLDOWN"]]);
      assert.equal(sentCount(mock) > 0, true);
    });
  });

  it("the cool-down keys on the collateral set: a changed set is a new plan; a transport outage never counts", async () => {
    const signer = SG.createSigner(`0x${"5a".repeat(32)}`);
    const liquidator = LP.evcSubAccount(signer.address, 255);
    const keys = [];
    const opp = readyEuler(liquidator, { opportunityId: "same", violator: addr(0x111) });
    const { cooldownKeys } = await LP.buildEulerEvcPlans({
      scanBlock: 20_000_000n, eulerPlans: [opp], routes: new Map([[VAULT, eulerRoute(1)]]), evc: EVC, chainId: 1, signerAddress: signer.address, liquidatorSubAccountId: 255,
      nowMs: NOW, nativeUsdMicro: ETH_USD, maxPlans: 1, cooldown: (k) => { keys.push(k); return null; },
      ethCall: async () => `0x${w64(1_000n)}${w64(10_000n)}`,
    });
    assert.equal(keys.length, 1);
    assert.match(keys[0], /^euler_evc:same\|0x[0-9a-f]{40}/);
    assert.equal(cooldownKeys.get("euler_evc:same"), keys[0]);
    const cd = LP.createSimRevertCooldown();
    cd.record([{ id: "euler_evc:same", source: "euler_evc", outcome: "SIMULATION_FAILED" }], 1, cooldownKeys);
    assert.notEqual(cd.reasonFor(keys[0], 2), null, "the exact plan cools down");
    assert.equal(cd.reasonFor("euler_evc:same|0xother", 2), null, "the same violator with another collateral set is read");
    cd.record([{ id: "euler_evc:x", source: "euler_evc", outcome: "SIMULATION_FAILED", reason: "REVERTED_TRANSPORT" }], 1);
    assert.equal(cd.reasonFor("euler_evc:x", 2), null, "a transport outage is not the plan's fault");
  });
});

// =================================================================================================================
describe("W68 round 3 P2-b: every armed execution chain is one the shared signer can sign on", () => {
  it("the armable set is the signer's own fee table (rollups included since the signer charges the L1 fee); 17000 and 560048 are refused", () => {
    for (const cid of [1, 999, 43114, 11155111]) {
      assert.equal(SG.l1FeeModelOf(cid), "L1", `the signer signs on ${cid} with no rollup fee`);
      assert.equal(LP.armedChainRefusal(cid), null);
    }
    for (const cid of [17000, 560048]) {
      assert.equal(SG.l1FeeModelOf(cid), null, `the signer refuses ${cid}`);
      assert.match(LP.armedChainRefusal(cid), /^L2_L1_DATA_FEE_UNACCOUNTED: chain \d+ is scan-only/);
    }
  });
});

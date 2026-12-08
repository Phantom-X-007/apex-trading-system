// W68 PR #755 fix round 4 (Lane B) — regression tests for the cross-vendor reviewer's REQUEST_CHANGES at 794124be:
//   P1-1b Morpho plans handed the signer the scanner's net-after-gas profit as expectedProfitWei; the signer deducts the
//         landed gas again, so a plan near the floor was refused (or under-bid). The gate now gets the profit BEFORE
//         gas; the net only orders the plans (rankProfitWei).
//   P2-2  Morpho discovery: (A) a budget cut on a same-head cycle cleared the rolling cursor, so the next cycle restarted
//         at `fin` and the upper overlap was never re-read; (B) the forgotten-ceiling re-probe doubled the span above
//         the provider cap and starved the tip. Latency: the overlap re-read ran before the tip, one eth_getLogs after
//         another. Now the tip is read first (one wave), the overlap and the backfill follow in parallel waves with
//         what is left, the cursor is kept on any cut, the tip never probes, and waves / requests / coverage are
//         published per cycle.
//   P2-3  an Euler route's profitToken balanceOf at session open failed the armed start CONFIG_INVALID when the read RPC
//         answered a provider error (-32005) inside an HTTP 200; the read now fails over / retries, and an endpoint
//         that cannot answer at all is RPC_UNAVAILABLE, never CONFIG_INVALID.
// Offline: in-memory EVM / relay harness and mocked read RPC. No network, no real key, nothing armed outside the test.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, it } from "node:test";

import * as SG from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { GWEI, RPC_URL, RPC_URL_B, armedEnv, createMockEvm as createMockEvmAt, headHashOf, tempDir, word as w64, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import * as LP from "../../hidden_edges_live_plans.mjs";
import * as R from "../../hidden_edges_runner.mjs";
import * as S from "../../rpc_and_safety.mjs";
import * as W from "../../morpho_preliq_watcher.mjs";

const NOW = 1_795_737_600_000;
// W68 round 8 (R7-2b): the mock chain stamps its head from this file's fixed clock, not the wall clock
const createMockEvm = (o = {}) => createMockEvmAt({ now: () => NOW, ...o });
const addr = (i) => `0x${BigInt(i).toString(16).padStart(40, "0")}`;
const EXECUTOR = addr(0xe5e5);
const MARKET = `0x${"ab".repeat(32)}`;
const USDC = addr(0x10);
const EVC = addr(0xec0);
const VAULT = addr(0xee);
const COLL = addr(0xa1);
const SEL_BAL = SG.functionSelector("balanceOf(address)");
const unwindTo = (token) => [{ kind: "uniV3ExactInputSingle", router: addr(0x20), tokenIn: addr(0x30), tokenOut: token, fee: 500, recipient: "$EXECUTOR" }];
const morphoRoute = (chainId) => ({ chainId, loanToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1000", unwind: unwindTo(USDC) });
const eulerRoute = (over = {}) => ({
  chainId: 1, minYieldBps: 9_950, collaterals: [COLL], profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1",
  items: [{ kind: "verifyDebtMax", verifier: addr(0x5f), vault: "$LIABILITY_VAULT", account: "$LIQUIDATOR", amountMax: "0" }], ...over,
});
/** A flash-sized READY Morpho plan as the scanner emits it: the sized net after gas and the same figure before gas. */
const sizedMorpho = (id, { net, gross }) => ({
  kind: "MORPHO_PRELIQ_ALERT", level: "READY", wouldExecute: true, opportunityId: id, marketId: MARKET,
  borrower: addr(0x1), target: addr(0xcc), calldata: W.ABI.preLiquidate.data([addr(0x1), 777n, 0n, "0x"]),
  expectedNetUsdMicro: (net * 3_000n * 10n ** 18n) / 10n ** 30n, expectedNetProfitWei: net, expectedGrossProfitWei: gross, loanToken: USDC, loanDecimals: 6,
  pricedAtBlock: 20_000_000n, pricedAtBlockHash: headHashOf(20_000_000n),
});
const v3Probe = (probed) => ({ to, data }) => {
  if (to !== EXECUTOR) return null;
  const minProfit = E.abiDecode(["address", "bytes", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[4];
  return minProfit > probed ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [probed, minProfit]) } : { result: "0x" };
};
const checkLiquidationOk = ({ to }) => (to === VAULT ? { result: `0x${w64(100_000_000n)}${w64(110_000_000n)}` } : null);

/** One armed session (chain 1) against the in-memory EVM; `wrapFetch` sees every RPC request first. */
async function withArmed({ env: extra = {}, onCall = () => null, baseFeeWei = GWEI, wrapFetch = (f) => f }, run) {
  const dir = tempDir();
  const mock = createMockEvm({ chainId: 1, executor: EXECUTOR, baseFeeWei, onCall });
  const baseFetch = async (url, init) => {
    const body = JSON.parse(init.body);
    if (body.method === "eth_getCode" && String(body.params?.[0]).toLowerCase() === USDC && onCall({ to: USDC, data: `${SEL_BAL}${"0".repeat(64)}` }) !== null) {
      return { status: 200, ok: true, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result: "0x6080604052" }) };
    }
    return mock.fetchImpl(url, init);
  };
  try {
    const keyFile = writeKeyFile(dir);
    const env = {
      ...armedEnv("HIDDEN_EDGES", { keyFile, chainId: 1, executor: EXECUTOR, extra: { HIDDEN_EDGES_LIVE_RPC_URLS_1: `${RPC_URL},${RPC_URL_B}` } }),
      HIDDEN_EDGES_NATIVE_USD_1: "3000", MORPHO_CHAIN_ID: "1", EULER_CHAIN_ID: "1", EULER_ENABLED: "0", FIREPIT_ENABLED: "0", ...extra,
    };
    if (env.EULER_ENABLED === "1") Object.assign(env, { EULER_EVC: EVC, EULER_LIQUIDATOR_OWNER: mock.signer.address });
    const arming = SG.resolveLiveArming(env, LP.hiddenEdgesLiveSpec(env));
    assert.equal(arming.armed, true);
    const cfg = R.buildConfig({ ...env, HIDDEN_EDGES_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "state") });
    const breaker = S.createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => NOW });
    const open = () => R.openHiddenEdgesLive({
      env, cfg, armedConfig: arming.config, breaker, deps: { live: { fetchImpl: wrapFetch(baseFetch), lockDir: path.join(dir, "locks"), haltFiles: [] } }, now: () => NOW,
    });
    return await run({ open, mock, breaker });
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

// =================================================================================================================
describe("P1-1b: a Morpho plan is gated on its profit BEFORE gas (the signer deducts the landed gas itself)", () => {
  it("buildMorphoPreLiqPlans hands the signer the before-gas figure and ranks by the net", () => {
    const { plans, skipped } = LP.buildMorphoPreLiqPlans({
      morphoPlans: [sizedMorpho("a", { net: 4n * 10n ** 15n, gross: 6n * 10n ** 15n }), sizedMorpho("b", { net: 5n * 10n ** 15n, gross: 5_500n * 10n ** 12n })],
      routes: new Map([[MARKET, morphoRoute(1)]]), executorByChain: new Map([[1, EXECUTOR]]), nativeUsdMicro: 3_000_000_000n, chainId: 1,
    });
    assert.deepEqual(skipped, []);
    assert.deepEqual(plans.map((p) => p.expectedProfitWei), [6n * 10n ** 15n, 5_500n * 10n ** 12n], "before gas");
    assert.deepEqual(plans.map((p) => p.rankProfitWei), [4n * 10n ** 15n, 5n * 10n ** 15n], "after gas: ranking only");
  });

  it("a plan without a before-gas figure keeps its net (refuses conservatively, never over-bids)", () => {
    const { expectedGrossProfitWei: _dropped, ...p } = sizedMorpho("c", { net: 4n * 10n ** 15n, gross: 0n });
    const { plans } = LP.buildMorphoPreLiqPlans({ morphoPlans: [p], routes: new Map([[MARKET, morphoRoute(1)]]), executorByChain: new Map([[1, EXECUTOR]]), nativeUsdMicro: 3_000_000_000n, chainId: 1 });
    assert.equal(plans[0].expectedProfitWei, 4n * 10n ** 15n);
  });

  it("the scanner's sized plan carries both figures: before gas = after gas + gasUnits x base fee", async () => {
    const pos = {
      borrowShares: 24_900n * 10n ** 12n, totalBorrowAssets: 9_000_000n * 10n ** 6n, totalBorrowShares: 9_000_000n * 10n ** 12n, collateralAssets: 10n * 10n ** 18n,
      oraclePrice: 3_000n * 10n ** 24n, lltvWad: 860n * 10n ** 15n, preLltvWad: 800n * 10n ** 15n, preLcf1Wad: 500n * 10n ** 15n, preLcf2Wad: 10n ** 18n,
      preLif1Wad: 1_010n * 10n ** 15n, preLif2Wad: 1_050n * 10n ** 15n, loanDecimals: 6, loanPriceUsdWad: 10n ** 18n,
      exitCpmm: { model: "cpmm", reserveIn: 1_000n * 10n ** 18n, reserveOut: 3_000_000n * 10n ** 6n, feeBps: 30n },
    };
    const cfg = W.morphoConfigFromEnv({ MORPHO_RPC_URLS: "https://x.test", MORPHO_BLUE: addr(0xb10), MORPHO_TARGETS_FILE: "t.json", MORPHO_NATIVE_PRICE_USD: "3000" });
    const sizing = { ...cfg.sizing, minNetProfitWei: 1n };
    const gasUnits = 600_000n;
    const baseFeePerGasWei = 7n * GWEI;
    const out = W.sizeMorphoCandidate(pos, { executable: true, action: "PRELIQUIDATE" }, sizing, { nativePriceUsdWad: 3_000n * 10n ** 18n, baseFeePerGasWei, gasUnits });
    assert.equal(out.status, "SIZED", JSON.stringify(out, (k, v) => (typeof v === "bigint" ? String(v) : v)));
    assert.equal(out.executable, true, out.reason);
    assert.equal(out.expectedGrossProfitWei - out.expectedNetProfitWei, gasUnits * baseFeePerGasWei);
  });

  it("armed chain 1: a plan whose before-gas profit clears the $5 floor after the signer's gas is signed (before: NET_BELOW_MIN, gas deducted twice)", async () => {
    // 10 gwei base: the window bound over 2 bundle blocks is 12.66 gwei; the signer's own gas is 300k x that = G.
    // net = floor + 0.9 G (the scanner already took G off) -> before: net - G < floor (refused); now: gross - G >= floor.
    const floor = (5n * 10n ** 18n) / 3_000n;
    let wb = 10n * GWEI;
    for (let i = 0; i < 2; i++) wb = (wb * 1_125n + 999n) / 1_000n;
    const G = 300_000n * wb;
    const net = floor + (9n * G) / 10n;
    const gross = net + G;
    const env = { MORPHO_MIN_NET_PROFIT_USD: "5", HIDDEN_EDGES_MORPHO_ROUTES_JSON: JSON.stringify({ [MARKET]: morphoRoute(1) }) };
    await withArmed({ env, onCall: v3Probe(80_000_000n), baseFeeWei: 10n * GWEI }, async ({ open, mock }) => {
      const live = await open();
      try {
        const res = await live.execute({ morpho: { plans: [sizedMorpho("near-floor", { net, gross })] }, euler: { plans: [] }, nowMs: NOW });
        const r0 = res.results[0];
        assert.equal(r0?.outcome, "BROADCAST", JSON.stringify(res.results));
        assert.ok(mock.state.relayLog.length > 0, "the bundle left for the private relays");
        // the bid kept the floor against the before-gas figure
        assert.ok(gross - BigInt(r0.gasLimit) * (wb + BigInt(r0.maxPriorityFeePerGas)) >= floor);
      } finally {
        live.close();
      }
    });
  });
});

// =================================================================================================================
describe("P2-2: Morpho discovery reads the tip first, keeps its rolling cursor on any cut, and publishes coverage", () => {
  const MKT = `0x${"a1".repeat(32)}`;
  /** Read-only eth_getLogs over `events` with a provider range cap; records every window and its wave. */
  function logsRpc({ cap = null } = {}) {
    const rpc = {
      cap, events: [], windows: [], inflight: 0, wave: 0,
      async call(method, params) {
        assert.equal(method, "eth_getLogs");
        const from = BigInt(params[0].fromBlock);
        const to = BigInt(params[0].toBlock);
        if (rpc.inflight === 0) rpc.wave += 1;
        rpc.inflight += 1;
        await Promise.resolve();
        rpc.inflight -= 1;
        const refused = rpc.cap !== null && to - from + 1n > rpc.cap;
        rpc.windows.push({ from, to, wave: rpc.wave, refused });
        if (refused) throw new S.RpcAnswerError("block range limit exceeded", -32005);
        return rpc.events.filter((e) => e.block >= from && e.block <= to)
          .map((e) => ({ address: addr(0xb10), topics: [params[0].topics[0], MKT, `0x${"0".repeat(24)}${e.borrower.slice(2)}`, `0x${"0".repeat(24)}${addr(9).slice(2)}`], blockNumber: `0x${e.block.toString(16)}`, data: "0x" }));
      },
    };
    return rpc;
  }
  const discover = (rpc, seen, head, { maxBlocks, overlapBlocks }) => {
    rpc.windows.length = 0;
    rpc.wave = 0;
    return W.discoverMarketBorrowersBounded({ rpc, morpho: addr(0xb10), marketId: MKT, headNumber: head, maxBlocks, seen, overlapBlocks });
  };

  it("100 ms, 10-block cap, +30 blocks a cycle, 60 cycles: EVERY cycle reads to its head in its first wave, a tip window is never refused, and a tip Borrow is found the cycle it lands (before: 12 of 60 cycles left 6-12 tip blocks unread)", async () => {
    const rpc = logsRpc({ cap: 10n });
    const seen = {};
    const opts = { maxBlocks: W.defaultMorphoDiscoveryBlocks(100), overlapBlocks: W.morphoDiscoveryOverlapBlocks(100n) };
    let head = 500_000_000n;
    const waves = [];
    for (let c = 1; c <= 60; c++) {
      const hiBefore = seen.hi ?? head;
      if (c > 1) head += 30n;
      const tip = addr(0x7000 + c);
      if (c > 1) rpc.events.push({ borrower: tip, block: head });
      const d = await discover(rpc, seen, head, opts);
      if (c === 1) continue;
      assert.equal(seen.hi, head, `cycle ${c}: the tip is read to the head`);
      assert.ok(d.borrowers.includes(tip), `cycle ${c}: the tip Borrow is found the cycle it lands`);
      const tipWindows = rpc.windows.filter((w) => w.to > hiBefore);
      assert.ok(tipWindows.length > 0 && tipWindows.every((w) => !w.refused), `cycle ${c}: no tip window refused (never a probe above the accepted span)`);
      if (c > 3) {
        assert.ok(tipWindows.every((w) => w.wave === 1), `cycle ${c}: the tip is the first wave`);
        assert.deepEqual(d.coverage.tip.map(String)[1], String(head), "coverage publishes the tip read");
        waves.push(d.waves);
      }
    }
    // before: ~124 sequential eth_getLogs a cycle (one per window, the tip landing at wave ~100); now a handful of waves
    assert.ok(Math.max(...waves) <= 2 + W.MORPHO_DISCOVERY_MAX_WAVES, `waves per cycle ${Math.max(...waves)}`);
  });

  it("same-head cycles behind a cap: a budget cut keeps the cursor, so the upper overlap is re-read within a few cycles (before: restarted at fin every cycle, never seen)", async () => {
    const rpc = logsRpc({ cap: null });
    const seen = {};
    const opts = { maxBlocks: 2_000, overlapBlocks: 1_500n };
    const head = 30_000_000n;
    await discover(rpc, seen, head, opts); // a clean window at this head (cap off)
    assert.equal(seen.fin, head + 1n - 1_500n);
    rpc.cap = 10n; // the provider now caps every window at 10 blocks: the 1,500-block overlap needs 150 reads
    const late = addr(0xbeef);
    rpc.events.push({ borrower: late, block: head - 100n }); // a reorg put a Borrow near the top of the overlap
    let seenAt = null;
    let cursors = 0;
    for (let c = 1; c <= 40 && seenAt === null; c++) {
      const d = await discover(rpc, seen, head, opts); // the head does not move
      if (seen.cursor !== null) cursors += 1;
      if (d.borrowers.includes(late)) seenAt = c;
      else assert.equal(d.error?.code, "DISCOVERY_BEHIND", `cycle ${c}: an unfinished re-read says so`);
    }
    assert.ok(seenAt !== null && seenAt <= 6, `seen at cycle ${seenAt}`);
    assert.ok(cursors > 0, "the cut left a cursor the next cycle resumed from");
  });

  it("a state reset (a head below fin) clears the rolling cursor and the settled gap", async () => {
    const rpc = logsRpc();
    const seen = { byBlock: new Map(), lo: 100n, hi: 200n, fin: 190n, cursor: 195n, gap: [191n, 192n], lagRun: 0, chunk: 100n, okRun: 0 };
    await discover(rpc, seen, 150n, { maxBlocks: 100, overlapBlocks: 10n });
    assert.equal(seen.cursor, null);
    assert.equal(seen.gap, null);
  });

  it("scanMorpho publishes discoveryWaves, discoveryRequests and per-market discoveryCoverage", async () => {
    const q = (n) => `0x${BigInt(n).toString(16)}`;
    const sel = Object.fromEntries(Object.entries(W.ABI).map(([k, f]) => [f.selector, k]));
    const head = 21_000_000n;
    const chain = {
      async call(method, params = []) {
        if (method === "eth_chainId") return q(1n);
        if (method === "eth_getBlockByNumber") return { number: q(head), timestamp: q(BigInt(NOW / 1000)), baseFeePerGas: "0x1" };
        if (method === "eth_gasPrice") return q(1_000_000_000n);
        if (method === "eth_getLogs") return [];
        if (method === "eth_call") {
          const [calls] = S.abiDecode(S.FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
          return S.abiEncode(S.FN_AGGREGATE3.outTypes, [calls.map(([, , cd]) => (sel[cd.slice(0, 10)] ? [false, "0x"] : [false, "0x"]))]);
        }
        throw new Error(`unexpected ${method}`);
      },
    };
    const cfg = W.morphoConfigFromEnv({ MORPHO_RPC_URLS: "https://x.test", MORPHO_BLUE: addr(0xb10), MORPHO_TARGETS_FILE: "t.json", MORPHO_NATIVE_PRICE_USD: "3000" });
    const out = await W.scanMorpho({ cfg, rpc: chain, nowMs: NOW, readFile: () => ({ targets: [{ marketId: MKT, borrower: addr(0x1001), preLiquidation: addr(0xa15), loanPriceUsd: "1" }] }), cycle: 1, morphoState: W.createMorphoScanState() });
    assert.equal(out.summary.discoveryWaves, 1);
    assert.equal(out.summary.discoveryRequests, 1);
    assert.equal(out.summary.discoveryCoverage.length, 1);
    assert.deepEqual(out.summary.discoveryCoverage[0], { marketId: MKT, tip: null, reread: null, fin: String(head + 1n - 64n), cursor: null, lo: String(head - 7_199n), hi: String(head), complete: true });
  });
});

// =================================================================================================================
describe("P2-3: the Euler profitToken check at session open survives a provider error in an HTTP 200", () => {
  const usdcLatest = (body) => body.method === "eth_call" && body.params?.[1] === "latest" && String(body.params?.[0]?.to).toLowerCase() === USDC && String(body.params?.[0]?.data).startsWith(SEL_BAL);
  /** Answers the session-open USDC balanceOf with `error` the first `times` times (HTTP 200), then lets it through. */
  const providerErrorOnUsdc = (error, times) => (inner) => async (url, init) => {
    const body = JSON.parse(init.body);
    if (usdcLatest(body) && times > 0) {
      times -= 1;
      return { status: 200, ok: true, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, error }) };
    }
    return inner(url, init);
  };
  const env = { EULER_ENABLED: "1", MORPHO_ENABLED: "0", HIDDEN_EDGES_EULER_ROUTES_JSON: JSON.stringify({ [VAULT]: eulerRoute() }) };
  const usdcZero = (c) => (c.to === USDC && String(c.data).startsWith(SEL_BAL) ? { result: `0x${w64(0n)}` } : null);

  for (const error of [{ code: -32005, message: "rate limit exceeded" }, { code: -32603, message: "internal error" }, { code: -32002, message: "request timed out" }]) {
    it(`one ${error.code} answer: the read is retried and the armed session opens (before: CONFIG_INVALID)`, async () => {
      await withArmed({ env, onCall: (c) => checkLiquidationOk(c) ?? usdcZero(c), wrapFetch: providerErrorOnUsdc(error, 1) }, async ({ open }) => {
        const live = await open();
        live.close();
      });
    });
  }

  it("an endpoint that keeps answering a provider error fails the start RPC_UNAVAILABLE (retryable), never CONFIG_INVALID", async () => {
    await withArmed({ env, onCall: (c) => checkLiquidationOk(c) ?? usdcZero(c), wrapFetch: providerErrorOnUsdc({ code: -32005, message: "rate limit exceeded" }, 99) }, async ({ open, mock }) => {
      await assert.rejects(open(), (err) => err.code === "RPC_UNAVAILABLE" && /could not be read/.test(err.message));
      assert.equal(mock.state.relayLog.length, 0);
    });
    // a codeless profitToken is still a route problem: CONFIG_INVALID
    await withArmed({ env, onCall: (c) => checkLiquidationOk(c) }, async ({ open }) => {
      await assert.rejects(open(), (err) => err.code === "CONFIG_INVALID" && /profitToken check failed/.test(err.message));
    });
  });
});

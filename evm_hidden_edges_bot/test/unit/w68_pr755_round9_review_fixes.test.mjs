/**
 * W68 round 9 (lane-b, PR #755 cross-vendor review at aa7209ee) — hidden_edges runner cases, ported from the
 * reviewer's adversarial script (verify_round8_adversarial.mjs). Each failed on aa7209ee.
 *   R8-1a  Euler EVC bundle, HIDDEN_EDGES_BUNDLE_BLOCKS=12, default DROP_AFTER_MS (120 s), healthy 12 s Ethereum: at
 *          t+121 s (head 20,000,010, target blocks up to 20,000,012) the live bundle was expired, nonce 0 signed again,
 *          and when the first one mined the breaker tripped ROLLING_REVERT_GAS_EXCEEDED on a winning trade.
 *   R8-1d  the same premature expiry let a net-loss Euler batch (0 USDC realised) heal through the nonce mark with no
 *          SUCCESS_NET_LOSS charge.
 *   R8-2a  an endpoint verified at open and cleanly rerouted to Base 5.5 min later served the head fallback: the
 *          Euler plan was simulated on Base and 4 bundles were sent.
 *   cool-down  SIMULATION_FAILED reasons that are endpoint failures (ESTIMATE_BLOCK_MISMATCH*,
 *          PROBE_REVERT_UNDECODED_TRANSPORT, REVERTED_TRANSPORT) never cool a plan down.
 * Offline: in-memory fetch and the live harness mock chain. No network, no real key, no real send.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, it } from "node:test";

import * as SG from "../../../keepers_evm/evm_live_signer.mjs";
import { GWEI, RPC_URL, RPC_URL_B, armedEnv, createMockEvm, headHashOf, tempDir, word, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import * as LP from "../../hidden_edges_live_plans.mjs";
import * as R from "../../hidden_edges_runner.mjs";
import * as S from "../../rpc_and_safety.mjs";

const T0 = 1_796_600_000_000;
const addr = (i) => `0x${BigInt(i).toString(16).padStart(40, "0")}`;
const EXECUTOR = addr(0xe5e5);
const USDC = addr(0x10);
const EVC = addr(0xec0);
const VAULT = addr(0xee);
const COLL = addr(0xa1);
const EULER_ROUTE = {
  chainId: 1, minYieldBps: 9_950, collaterals: [COLL], profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1",
  items: [{ kind: "verifyDebtMax", verifier: addr(0x5f), vault: "$LIABILITY_VAULT", account: "$LIQUIDATOR", amountMax: "0" }],
};
const reply = (id, payload) => ({ status: 200, ok: true, text: async () => JSON.stringify({ jsonrpc: "2.0", id, ...payload }) });
const eulerPlan = (signer, id, netUsdMicro = 50_000_000n) => ({
  kind: "EULER_EVC_BATCH_PLAN", wouldExecute: true, opportunityId: id, vault: VAULT, violator: addr(0x777),
  liquidatorSubAccount: LP.evcSubAccount(signer, 255),
  steps: [{ op: "Vault.liquidate", vault: VAULT, violator: addr(0x777), collateral: COLL }],
  expectedNetUsdMicro: netUsdMicro,
});
const usdcOnCall = (usdc) => ({ to }) => {
  if (to === USDC) return { result: `0x${word(usdc())}` };
  if (to === VAULT) return { result: `0x${word(1_000_000_000n)}${word(1_100_000_000n)}` };
  if (to === EVC) return { result: "0x" };
  return null;
};

async function withLive({ mock, fetchImpl, clock, extra = {} }, fn) {
  const dir = tempDir("apex-w68-he-r9-");
  try {
    const env = {
      ...armedEnv("HIDDEN_EDGES", { keyFile: writeKeyFile(dir), chainId: 1, executor: EXECUTOR, extra: { HIDDEN_EDGES_LIVE_RPC_URLS_1: `${RPC_URL},${RPC_URL_B}`, ...extra } }),
      HIDDEN_EDGES_NATIVE_USD_1: "3000", MORPHO_ENABLED: "0", EULER_ENABLED: "1", EULER_CHAIN_ID: "1", EULER_EVC: EVC,
      EULER_LIQUIDATOR_OWNER: mock.signer.address, FIREPIT_ENABLED: "0",
      HIDDEN_EDGES_EULER_ROUTES_JSON: JSON.stringify({ [VAULT]: EULER_ROUTE }),
    };
    const arming = SG.resolveLiveArming(env, LP.hiddenEdgesLiveSpec(env));
    const cfg = R.buildConfig({ ...env, HIDDEN_EDGES_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "state") });
    const breaker = S.createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: clock });
    const wrappedFetch = async (url, init) => {
      const b = JSON.parse(init.body);
      if (b.method === "eth_getCode" && String(b.params?.[0]).toLowerCase() === USDC) return reply(b.id, { result: "0x6080604052" });
      return fetchImpl(url, init);
    };
    const live = await R.openHiddenEdgesLive({
      env, cfg, armedConfig: arming.config, breaker,
      deps: { live: { fetchImpl: wrappedFetch, lockDir: path.join(dir, "locks"), haltFiles: [] } },
      now: clock,
    });
    try {
      return await fn(live, breaker);
    } finally {
      live.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

const cycle = (live, mock, head, nowMs, plans) => live.execute({ morpho: { plans: [] }, euler: { summary: { block: head, blockHash: headHashOf(head) }, plans }, nowMs });

describe("W68 round 9: hidden_edges live bundles expire by blocks, not by the clock (R8-1a, R8-1d)", () => {
  it("R8-1a: a 12-block Euler bundle still inside its window at t+121 s stays PENDING (no second nonce-0 signature); it mines as a clean MINED_SUCCESS and the breaker stays clear (before: ROLLING_REVERT_GAS_EXCEEDED on a winning trade)", async () => {
    let t = T0;
    let minedAt = null;
    const mock = createMockEvm({ chainId: 1, executor: EXECUTOR, baseFeeWei: 10n * GWEI, estimateGas: 300_000n, headNumber: 20_000_000n, now: () => t, onCall: usdcOnCall(() => 50_000_000n) });
    const fetchImpl = async (url, init) => {
      const b = JSON.parse(init.body);
      if (b.method === "eth_call" && String(b.params?.[0]?.to).toLowerCase() === USDC && typeof b.params[1] === "string" && b.params[1] !== "latest") {
        return reply(b.id, { result: `0x${word(minedAt !== null && BigInt(b.params[1]) >= minedAt ? 60_000_000n : 0n)}` });
      }
      return mock.fetchImpl(url, init);
    };
    await withLive({ mock, fetchImpl, clock: () => t, extra: { HIDDEN_EDGES_BUNDLE_BLOCKS: "12" } }, async (live, breaker) => {
      const r1 = await cycle(live, mock, 20_000_000n, t, [eulerPlan(mock.signer.address, "opp-1", 80_000_000n)]);
      const tx1 = r1.results[0];
      assert.equal(tx1.outcome, "BROADCAST", S.safeJson(tx1));
      assert.equal(live.session.journal(1).record().maxBlockNumber, "20000012");
      t += 121_000;
      mock.state.headNumber = 20_000_010n;
      const r2 = await cycle(live, mock, 20_000_010n, t, [eulerPlan(mock.signer.address, "opp-2", 70_000_000n)]);
      assert.equal(r2.results[0].outcome, "BLOCKED_PENDING", S.safeJson(r2.results[0]));
      assert.equal(new Set(mock.bundleTxs()).size, 1, "one signed transaction at nonce 0");
      t += 11_000;
      minedAt = 20_000_011n;
      mock.mine(tx1.txHash, 1, 250_000n, 12n * GWEI); // receipt block 20,000,011, inside the window
      const rec = await live.session.reconcile(1);
      assert.equal(rec.state, "MINED_SUCCESS", S.safeJson(rec));
      const st = breaker.status();
      assert.equal(st.tripped, false, S.safeJson(st));
      assert.equal(st.rollingRevertGasUsdMicro, 0n);
      t += 12_000;
      mock.state.headNumber = 20_000_012n;
      const r3 = await cycle(live, mock, 20_000_012n, t, [eulerPlan(mock.signer.address, "opp-3")]);
      assert.equal(r3.results[0].outcome, "BROADCAST", S.safeJson(r3.results[0]));
      assert.equal(r3.results[0].nonce, 1);
    });
  });

  it("R8-1d: the same 12-block window: a net-loss Euler batch (0 USDC realised) that mines inside it is charged SUCCESS_NET_LOSS (before: expired early, then healed uncharged)", async () => {
    let t = T0;
    const mock = createMockEvm({ chainId: 1, executor: EXECUTOR, baseFeeWei: 10n * GWEI, estimateGas: 300_000n, headNumber: 20_000_000n, now: () => t, onCall: usdcOnCall(() => 0n) });
    await withLive({ mock, fetchImpl: mock.fetchImpl, clock: () => t, extra: { HIDDEN_EDGES_BUNDLE_BLOCKS: "12" } }, async (live, breaker) => {
      const r1 = await cycle(live, mock, 20_000_000n, t, [eulerPlan(mock.signer.address, "euler-loss", 80_000_000n)]);
      const tx1 = r1.results[0];
      assert.equal(tx1.outcome, "BROADCAST", S.safeJson(tx1));
      t += 121_000;
      mock.state.headNumber = 20_000_010n;
      await cycle(live, mock, 20_000_010n, t, []);
      assert.equal(live.statusFields().liveSigner.chains["1"].lastReconcile.state, "PENDING");
      t += 11_000;
      mock.mine(tx1.txHash, 1, 400_000n, 21n * GWEI);
      await cycle(live, mock, 20_000_010n, t, [eulerPlan(mock.signer.address, "euler-next", 80_000_000n)]);
      const st = breaker.status();
      assert.equal(st.consecutiveReverts, 1, S.safeJson(st));
      assert.ok(st.rollingRevertGasUsdMicro > 0n);
    });
  });
});

describe("W68 round 9: an expired chain-id proof is re-taken (R8-2a)", () => {
  it("R8-2a: rpc2 verified at open, cleanly rerouted to Base 5.5 min later, with rpc1's head 31 s old: STALE_HEAD, 0 bundles, nothing journalled (before: BROADCAST, 4 bundles, maxBlockNumber 28,000,002)", async () => {
    let t = T0;
    let phase = "open";
    const mock = createMockEvm({ chainId: 1, executor: EXECUTOR, baseFeeWei: 20n * GWEI, estimateGas: 500_000n, headNumber: 20_000_025n, now: () => t, onCall: usdcOnCall(() => 0n) });
    const head = (id, n, tsS, baseFee = 20n * GWEI) => reply(id, { result: { number: SG.toQuantity(n), hash: headHashOf(n), baseFeePerGas: SG.toQuantity(baseFee), timestamp: SG.toQuantity(tsS) } });
    const asked2 = [];
    const fetchImpl = async (url, init) => {
      const b = JSON.parse(init.body);
      const host = new URL(url).host;
      const nowS = BigInt(Math.floor(t / 1000));
      if (host === "rpc1.live.invalid") {
        if (b.method === "eth_getBlockByNumber") return head(b.id, 20_000_025n, phase === "open" ? nowS : nowS - 31n);
        return mock.fetchImpl(RPC_URL, init);
      }
      if (host === "rpc2.live.invalid") {
        asked2.push(b.method === "eth_call" ? `eth_call:${String(b.params?.[0]?.to).toLowerCase()}` : b.method);
        if (phase === "open") return b.method === "eth_getBlockByNumber" ? head(b.id, 20_000_000n, nowS) : mock.fetchImpl(RPC_URL, init);
        if (b.method === "eth_chainId") return reply(b.id, { result: "0x2105" });
        if (b.method === "eth_getBlockByNumber") return head(b.id, 28_000_000n, nowS, 5_000_000n);
        if (b.method === "eth_estimateGas") return reply(b.id, { result: SG.toQuantity(25_000n) });
        if (b.method === "eth_getTransactionCount") return reply(b.id, { result: "0x0" });
        return reply(b.id, { result: "0x" });
      }
      return mock.fetchImpl(url, init);
    };
    await withLive({ mock, fetchImpl, clock: () => t, extra: { HIDDEN_EDGES_LIVE_RPC_URLS_1: "https://rpc1.live.invalid,https://rpc2.live.invalid" } }, async (live) => {
      asked2.length = 0;
      phase = "rerouted";
      t += 331_000;
      const res = await cycle(live, mock, 20_000_025n, t, [eulerPlan(mock.signer.address, "euler-post-reroute")]);
      // W69: checkLiquidation needs >= 2 signer providers at the scan block; rpc2 fails its re-taken chain-id proof, so
      // rpc1 alone confirms nothing and the plan never reaches the signer (before W69: the signer's STALE_HEAD)
      assert.equal(res.results.length, 0, S.safeJson(res.results));
      assert.match(res.planSkips[0].reason, /^SCAN_STATE_UNCONFIRMED/, S.safeJson(res.planSkips));
      assert.equal(mock.state.relayLog.length, 0);
      assert.equal(live.session.journal(1).record(), null);
      assert.ok(asked2.includes("eth_chainId"), "the expired proof was re-taken");
      assert.ok(!asked2.includes(`eth_call:${EVC}`) && !asked2.includes("eth_estimateGas"), "nothing was simulated on Base");
    });
  });
});

describe("W68 round 9: endpoint failures never cool an Euler plan down", () => {
  it("ESTIMATE_BLOCK_MISMATCH*, PROBE_REVERT_UNDECODED_TRANSPORT and REVERTED_TRANSPORT do not count; a real revert does", () => {
    const cd = LP.createSimRevertCooldown();
    const r = (id, reason) => ({ id, source: "euler_evc", outcome: "SIMULATION_FAILED", reason });
    cd.record([
      r("a", "ESTIMATE_BLOCK_MISMATCH: the endpoint that estimated block 5 is not on the accepted head block (nothing was signed)"),
      r("b", "PROBE_REVERT_UNDECODED_TRANSPORT"),
      r("c", "REVERTED_TRANSPORT"),
    ], 1);
    assert.equal(cd.size, 0);
    cd.record([r("d", "REVERTED")], 2);
    assert.equal(cd.size, 1);
    assert.equal(LP.isTransportSimReason("PROBE_REVERT_UNDECODED"), false, "an undecoded revert that an endpoint answered still counts");
  });
});

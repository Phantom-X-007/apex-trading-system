// W68 review round 8 (Lane B) — regression tests for the cross-vendor reviewer's REQUEST_CHANGES on PR #755 at
// f6f99263 (repros R7-1b and R7-2a, the hidden-edges bot end to end over the shared keepers_evm signer).
//   R7-1b  rpc2 was down when the session opened (its chain id never checked), then came back routed to Base. With
//          rpc1's head 31 s old (two missed Ethereum slots) the signer's head fallback took rpc2's 28,000,000 head,
//          simulated and estimated the Ethereum Euler EVC.batch there (empty code, 25k gas), signed it, sent 4 bundles
//          and journalled maxBlockNumber 28,000,002: after a restart onto healthy Ethereum every send was
//          BLOCKED_PENDING for ~3 years. Now an endpoint is used only after its eth_chainId matched (lazily, cached,
//          re-checked after a failure) -> STALE_HEAD, nothing signed; and a record whose maxBlockNumber the head
//          never reaches expires after dropAfterMs.
//   R7-2a  a 2-hour-stale endpoint stamping its head 2 h in the future passed the age check and a Base Morpho plan
//          with no scan-block floor was sent on that state. A head more than 30 s ahead of the clock is now refused
//          (HEAD_AHEAD_OF_CLOCK) and the fresh endpoint answers instead.
// Offline: keepers_evm's in-memory EVM / relay / sequencer harness and mocked read RPC. No network, no real key, no
// real send.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, it } from "node:test";

import * as SG from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import * as LH from "../../../keepers_evm/test/unit/live_harness.mjs";
import * as LP from "../../hidden_edges_live_plans.mjs";
import * as R from "../../hidden_edges_runner.mjs";
import * as W from "../../morpho_preliq_watcher.mjs";
import * as S from "../../rpc_and_safety.mjs";

const NOW = 1_796_600_000_000; // 2026-12-07
const NOW_S = BigInt(NOW / 1000);
const GWEI = 1_000_000_000n;
const addr = (i) => `0x${BigInt(i).toString(16).padStart(40, "0")}`;
const hashOf = (tag, n) => `0x${tag.padStart(2, "0").repeat(16)}${BigInt(n).toString(16).padStart(32, "0")}`;
const EXECUTOR = addr(0xe5e5);
const USDC = addr(0x10);
const EVC = addr(0xec0);
const VAULT = addr(0xee);
const COLL = addr(0xa1);
const MARKET = `0x${"ab".repeat(32)}`;
const EULER_ROUTE = {
  chainId: 1, minYieldBps: 9_950, collaterals: [COLL], profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1",
  items: [{ kind: "verifyDebtMax", verifier: addr(0x5f), vault: "$LIABILITY_VAULT", account: "$LIQUIDATOR", amountMax: "0" }],
};
const MORPHO_ROUTE = {
  chainId: 8453, loanToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1000",
  unwind: [{ kind: "uniV3ExactInputSingle", router: addr(0x20), tokenIn: addr(0x30), tokenOut: USDC, fee: 500, recipient: "$EXECUTOR" }],
};
const reply = (id, payload) => ({ status: 200, ok: true, text: async () => JSON.stringify({ jsonrpc: "2.0", id, ...payload }) });
const head = (id, n, hash, tsS, baseFee = GWEI) => reply(id, { result: { number: SG.toQuantity(n), hash, baseFeePerGas: SG.toQuantity(baseFee), timestamp: SG.toQuantity(tsS) } });

describe("W68 round 8 R7-1b: a backup routed to another chain never signs an Ethereum plan, and nothing wedges the restart", () => {
  it("rpc1 31 s stale + rpc2 (silent at open) on Base: STALE_HEAD, 0 bundles, no journal; after a restart the chain is clear (before: 4 bundles, BLOCKED_PENDING for ~3 years)", async () => {
    const dir = LH.tempDir("apex-w68-r8-1b-");
    let clockMs = NOW;
    const mock = LH.createMockEvm({
      chainId: 1, executor: EXECUTOR, baseFeeWei: 20n * GWEI, estimateGas: 500_000n, headNumber: 20_000_000n, now: () => clockMs,
      onCall: ({ to }) => (to === USDC ? { result: `0x${LH.word(0n)}` } : to === VAULT ? { result: `0x${LH.word(1_000_000_000n)}${LH.word(1_100_000_000n)}` } : to === EVC ? { result: "0x" } : null),
    });
    let phase = "startup";
    const asked2 = [];
    const fetchImpl = async (url, init) => {
      const body = JSON.parse(init.body);
      const host = new URL(url).host;
      const nowS = BigInt(Math.floor(clockMs / 1000));
      if (body.method === "eth_getCode" && String(body.params?.[0]).toLowerCase() === USDC) return reply(body.id, { result: "0x6080604052" });
      if (host === "rpc1.live.invalid" || host === "rpc3.live.invalid") {
        const ts = phase === "two_missed_slots" ? nowS - 31n : nowS;
        const n = phase === "recovered" ? 20_000_005n : 20_000_000n;
        if (body.method === "eth_getBlockByNumber") return head(body.id, n, hashOf("aa", n), ts, 20n * GWEI);
        return mock.fetchImpl(LH.RPC_URL, init);
      }
      if (host === "rpc2.live.invalid") {
        asked2.push(body.method);
        if (phase === "startup" || phase === "recovered") return { ok: false, status: 503, text: async () => "down" };
        if (body.method === "eth_chainId") return reply(body.id, { result: "0x2105" });
        if (body.method === "eth_getBlockByNumber") return head(body.id, 28_000_000n, hashOf("bb", 28_000_000n), nowS, 5_000_000n);
        if (body.method === "eth_call") return reply(body.id, { result: "0x" });
        if (body.method === "eth_estimateGas") return reply(body.id, { result: SG.toQuantity(25_000n) });
        if (body.method === "eth_getTransactionCount") return reply(body.id, { result: "0x0" });
        return reply(body.id, { result: null });
      }
      return mock.fetchImpl(url, init);
    };
    try {
      const env = {
        ...LH.armedEnv("HIDDEN_EDGES", { keyFile: LH.writeKeyFile(dir), chainId: 1, executor: EXECUTOR, extra: { HIDDEN_EDGES_LIVE_RPC_URLS_1: "https://rpc1.live.invalid,https://rpc2.live.invalid,https://rpc3.live.invalid" } }),
        HIDDEN_EDGES_NATIVE_USD_1: "3000", MORPHO_ENABLED: "0", EULER_ENABLED: "1", EULER_CHAIN_ID: "1", EULER_EVC: EVC,
        EULER_LIQUIDATOR_OWNER: mock.signer.address, FIREPIT_ENABLED: "0", HIDDEN_EDGES_EULER_ROUTES_JSON: JSON.stringify({ [VAULT]: EULER_ROUTE }),
      };
      const arming = SG.resolveLiveArming(env, LP.hiddenEdgesLiveSpec(env));
      const cfg = R.buildConfig({ ...env, HIDDEN_EDGES_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "state") });
      const breaker = S.createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => clockMs });
      const open = () => R.openHiddenEdgesLive({ env, cfg, armedConfig: arming.config, breaker, deps: { live: { fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } }, now: () => clockMs });
      const plan = {
        kind: "EULER_EVC_BATCH_PLAN", wouldExecute: true, opportunityId: "euler-eth-1", vault: VAULT, violator: addr(0x777),
        liquidatorSubAccount: LP.evcSubAccount(mock.signer.address, 255),
        steps: [{ op: "Vault.liquidate", vault: VAULT, violator: addr(0x777), collateral: COLL }],
        expectedNetUsdMicro: 50_000_000n,
      };
      const live1 = await open();
      try {
        phase = "two_missed_slots";
        clockMs += 31_000;
        const res = await live1.execute({ morpho: { plans: [] }, euler: { summary: { block: 20_000_000n, blockHash: hashOf("aa", 20_000_000n) }, plans: [plan] }, nowMs: clockMs });
        assert.equal(res.results[0]?.outcome, "STALE_HEAD", JSON.stringify(res, (_, v) => (typeof v === "bigint" ? String(v) : v)));
        assert.equal(mock.state.relayLog.length, 0, "no bundle sent");
        assert.equal(live1.session.journal(1).record(), null, "nothing journalled");
        assert.ok(asked2.includes("eth_chainId"), "rpc2 was asked to prove its chain");
        for (const m of ["eth_getBlockByNumber", "eth_call", "eth_estimateGas", "eth_getTransactionCount"]) assert.equal(asked2.includes(m), false, `rpc2 (Base) was asked ${m}`);
      } finally {
        live1.close();
      }
      phase = "recovered";
      clockMs += 3_600_000;
      const live2 = await open();
      try {
        const res2 = await live2.execute({ morpho: { plans: [] }, euler: { summary: { block: 20_000_005n, blockHash: hashOf("aa", 20_000_005n) }, plans: [plan] }, nowMs: clockMs });
        assert.notEqual(res2.results[0]?.outcome, "BLOCKED_PENDING");
        assert.notEqual(res2.results[0]?.outcome, "STALE_HEAD");
        assert.deepEqual(await live2.session.reconcile(1), { state: "CLEAR" });
      } finally {
        live2.close();
      }
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

describe("W68 round 8 R7-2a: a future-stamped stale head is refused", () => {
  it("Base Morpho plan with no scan-block floor: the 2 h-ahead stamp on rpc2 is refused, rpc1's fresh head prices the probe (UNPROFITABLE), 0 sequencer sends (before: BROADCAST)", async () => {
    const dir = LH.tempDir("apex-w68-r8-2a-");
    const N_LIVE = 20_003_600n;
    const N_STALE = 20_000_000n;
    const v3Probe = (actual) => ({ to, data }) => {
      if (to !== EXECUTOR) return null;
      const mp = E.abiDecode(["address", "bytes", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[4];
      return mp > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, mp]) } : { result: "0x" };
    };
    const mock = LH.createMockEvm({ chainId: 8453, executor: EXECUTOR, baseFeeWei: 10_000_000n, estimateGas: 500_000n, headNumber: N_LIVE, l1FeeUpperBoundWei: 10_000_000_000n, onCall: v3Probe(12_000_000n), now: () => NOW });
    let blip = false;
    const fetchImpl = async (url, init) => {
      const body = JSON.parse(init.body);
      const host = new URL(url).host;
      if (host === "rpc1.live.invalid" || host === "rpc3.live.invalid") {
        if (blip) return { status: 503, ok: false, text: async () => "blip" };
        if (body.method === "eth_getBlockByNumber") return head(body.id, N_LIVE, hashOf("11", N_LIVE), NOW_S, 10_000_000n);
        // on the live state the trade is gone: the profit probe reverts InsufficientProfit(0, ...)
        if (body.method === "eth_call" && String(body.params?.[0]?.to).toLowerCase() === EXECUTOR && body.params?.[0]?.from) {
          return reply(body.id, { error: { code: 3, message: "execution reverted", data: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [0n, 1000n]) } });
        }
        return mock.fetchImpl(LH.RPC_URL, init);
      }
      if (host === "rpc2.live.invalid") {
        if (body.method === "eth_getBlockByNumber") {
          const tag = body.params?.[0];
          if (typeof tag === "string" && /^0x[0-9a-f]+$/i.test(tag) && BigInt(tag) > N_STALE) return reply(body.id, { result: null });
          return head(body.id, N_STALE, hashOf("22", N_STALE), NOW_S + 7_200n, 10_000_000n);
        }
        return mock.fetchImpl(LH.RPC_URL, init);
      }
      return mock.fetchImpl(url, init);
    };
    try {
      const env = {
        ...LH.armedEnv("HIDDEN_EDGES", { keyFile: LH.writeKeyFile(dir), chainId: 8453, executor: EXECUTOR, extra: { HIDDEN_EDGES_LIVE_RPC_URLS_8453: "https://rpc1.live.invalid,https://rpc2.live.invalid,https://rpc3.live.invalid", HIDDEN_EDGES_SUBMIT_MODE_8453: "sequencer", HIDDEN_EDGES_SEQUENCER_URLS_8453: LH.SEQUENCER_URL } }),
        HIDDEN_EDGES_NATIVE_USD_8453: "3000", MORPHO_MIN_NET_PROFIT_USD: "1", MORPHO_CHAIN_ID: "8453", MORPHO_BLOCK_TIME_MS: "2000",
        EULER_ENABLED: "0", FIREPIT_ENABLED: "0", HIDDEN_EDGES_MORPHO_ROUTES_JSON: JSON.stringify({ [MARKET]: MORPHO_ROUTE }),
      };
      delete env.HIDDEN_EDGES_RELAYS_8453;
      const arming = SG.resolveLiveArming(env, LP.hiddenEdgesLiveSpec(env));
      const cfg = R.buildConfig({ ...env, HIDDEN_EDGES_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "state") });
      const breaker = S.createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => NOW });
      const live = await R.openHiddenEdgesLive({ env, cfg, armedConfig: arming.config, breaker, deps: { live: { fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } }, now: () => NOW });
      try {
        blip = true;
        await live.session.refreshTelemetry(); // one 503: rpc2 becomes the endpoint asked first
        blip = false;
        const res = await live.execute({
          morpho: { plans: [{ kind: "MORPHO_PRELIQ_ALERT", level: "READY", wouldExecute: true, opportunityId: "no-floor", marketId: MARKET, borrower: addr(1), target: addr(0xcc), calldata: W.ABI.preLiquidate.data([addr(1), 777n, 0n, "0x"]), expectedNetUsdMicro: 7_500_000n, expectedGrossUsdMicro: 12_000_000n, loanToken: USDC, loanDecimals: 6, pricedAtBlock: N_LIVE, pricedAtBlockHash: hashOf("11", N_LIVE) }] },
          euler: { plans: [] }, nowMs: NOW,
        });
        const r = res.results[0];
        assert.equal(r?.outcome, "UNPROFITABLE", JSON.stringify(res, (_, v) => (typeof v === "bigint" ? String(v) : v)));
        assert.match(r.reason, /^PROBED_PROFIT_BELOW_FLOOR: 0 </);
        assert.equal(mock.state.sequencerLog.length, 0, "nothing sent on the 2-hour-old state");
      } finally {
        live.close();
      }
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

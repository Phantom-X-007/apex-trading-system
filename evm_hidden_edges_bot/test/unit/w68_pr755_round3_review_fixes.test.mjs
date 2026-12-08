// W68 PR #755 fix round 3 (Lane B) — regression tests for the cross-vendor reviewer's REQUEST_CHANGES at 5ed03271:
//   P1-1  the Euler realised-reward probe always read balanceOf(liquidator sub-account) (default sub-id 255: an address
//         with no key). A plain ERC-20 swept to the owner EOA read 0 -> every winning liquidation was charged
//         SUCCESS_NET_LOSS -> CONSECUTIVE_REVERTS HALT after 3 wins. profitToken = 0xeeee... (or any codeless address)
//         answered "0x" -> realised unknown -> no breaker charge at all. Now: route profitAccount ($OWNER default for a
//         plain ERC-20; $LIQUIDATOR with a plain token refused unless sub-id 0), the native sentinel refused, every
//         profitToken checked at session open, and an unreadable reading charged (chargeUnknown).
//   P1-2  (signer) the inclusive-cap bid ignored the lifted minNetProfitWei: a $7.88 pre-tip net vs a $5 floor bid half
//         away and refused itself NET_BELOW_MIN. Covered end to end here; unit tests in keepers_evm.
//   P2-3  Morpho discovery at 100 ms behind a 10-block cap starved the tip (fixed reserve of 2 requests), and a cut
//         overlap re-read restarted at `fin` every cycle, so a 1-block tip reorg went unseen for ~198 cycles.
//   P2-4  (signer) round 3 charged a probe-less success whose landed cost exceeded rec.expectedProfitWei; round 4 reverts
//         that charge (the record carries the clamped gate budget, not realised profit: healthy wins tripped the breaker).
//   F-1   a non-canonical HIDDEN_EDGES_NATIVE_USD_<id> key (e.g. _08453) was silently ignored.
// Offline: in-memory EVM / relay / sequencer harness, mocked read RPC. No network, no real key, nothing armed outside.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, it } from "node:test";

import * as SG from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { GWEI, RPC_URL, RPC_URL_B, SEQUENCER_URL, armedEnv, createMockEvm as createMockEvmAt, headHashOf, tempDir, word as w64, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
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
const BASE = 8453;
const SEL_BAL = SG.functionSelector("balanceOf(address)");
const hex40 = (a) => String(a).slice(2).toLowerCase();

const eulerRoute = (over = {}) => ({
  chainId: 1, minYieldBps: 9_950, collaterals: [COLL], profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1",
  items: [{ kind: "verifyDebtMax", verifier: addr(0x5f), vault: "$LIABILITY_VAULT", account: "$LIQUIDATOR", amountMax: "0" }], ...over,
});
const readyEuler = (liquidator, over = {}) => ({
  kind: "EULER_EVC_BATCH_PLAN", wouldExecute: true, opportunityId: "e1", vault: VAULT, violator: addr(0x77), liquidatorSubAccount: liquidator,
  expectedNetUsdMicro: 50_000_000n, steps: [{ op: "Vault.liquidate", collateral: COLL }], ...over,
});
const checkLiquidationOk = ({ to }) => (to === VAULT ? { result: `0x${w64(100_000_000n)}${w64(110_000_000n)}` } : null);
const unwindTo = (token) => [{ kind: "uniV3ExactInputSingle", router: addr(0x20), tokenIn: addr(0x30), tokenOut: token, fee: 500, recipient: "$EXECUTOR" }];
const morphoRoute = (chainId) => ({ chainId, loanToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1000", unwind: unwindTo(USDC) });
const readyMorpho = (id, block = 20_000_000n) => ({
  kind: "MORPHO_PRELIQ_ALERT", level: "READY", wouldExecute: true, opportunityId: id, marketId: MARKET,
  borrower: addr(0x1), target: addr(0xcc), calldata: W.ABI.preLiquidate.data([addr(0x1), 777n, 0n, "0x"]),
  expectedNetUsdMicro: 50_000_000n, loanToken: USDC, loanDecimals: 6, pricedAtBlock: block, pricedAtBlockHash: headHashOf(block),
});
/** The V3 executor's simulation: InsufficientProfit when the signed minProfit exceeds what the route would deliver. */
const v3Probe = (probed) => ({ to, data }) => {
  if (to !== EXECUTOR) return null;
  const minProfit = E.abiDecode(["address", "bytes", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[4];
  return minProfit > probed ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [probed, minProfit]) } : { result: "0x" };
};
/** USDC answers balanceOf with `balanceAt(account, blockNumber | "latest")`. */
const usdcAt = (balanceAt) => (data, tag) => ({ result: `0x${w64(balanceAt(`0x${data.slice(34).toLowerCase()}`, tag))}` });

/**
 * One armed session against the in-memory EVM. `wrapFetch` sees every RPC body first: historical eth_call reads (the
 * signer's realised-reward probe) carry a block tag the plain harness ignores, so `usdc(data, tag)` answers them.
 */
async function withArmed({ chainId = 1, env: extra = {}, onCall = () => null, usdc = null, histFail = false, mock: mockOver = {} }, run) {
  const dir = tempDir();
  const mock = createMockEvm({
    chainId, executor: EXECUTOR, baseFeeWei: chainId === 1 ? GWEI : 10_000_000n, ...mockOver,
    onCall: (c) => onCall(c) ?? (c.to === USDC && String(c.data).startsWith(SEL_BAL) && usdc ? usdc(c.data, "latest") : null),
  });
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    const p = body.params ?? [];
    if (body.method === "eth_getCode") {
      const target = String(p[0]).toLowerCase();
      if ((usdc && target === USDC) || target === COLL || target === VAULT) {
        return { status: 200, ok: true, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result: "0x6080604052" }) };
      }
    }
    if (body.method === "eth_call" && p[1] !== "latest" && String(p[0]?.to).toLowerCase() === USDC && String(p[0]?.data).startsWith(SEL_BAL)) {
      const reply = histFail ? { error: { code: -32000, message: "header not found" } } : usdc(String(p[0].data), BigInt(p[1]));
      return { status: 200, ok: true, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, ...reply }) };
    }
    return mock.fetchImpl(url, init);
  };
  try {
    const keyFile = writeKeyFile(dir);
    const seq = { [`HIDDEN_EDGES_LIVE_RPC_URLS_${chainId}`]: `${RPC_URL},${RPC_URL_B}`, ...(chainId === 1 ? {} : { [`HIDDEN_EDGES_SUBMIT_MODE_${chainId}`]: "sequencer", [`HIDDEN_EDGES_SEQUENCER_URLS_${chainId}`]: SEQUENCER_URL }) };
    const env = {
      ...armedEnv("HIDDEN_EDGES", { keyFile, chainId, executor: EXECUTOR, extra: seq }),
      [`HIDDEN_EDGES_NATIVE_USD_${chainId}`]: "3000", MORPHO_CHAIN_ID: String(chainId), EULER_CHAIN_ID: String(chainId),
      EULER_ENABLED: "0", FIREPIT_ENABLED: "0", ...(chainId === 1 ? {} : { MORPHO_BLOCK_TIME_MS: "2000" }), ...extra,
    };
    if (env.EULER_ENABLED === "1") Object.assign(env, { EULER_EVC: EVC, EULER_LIQUIDATOR_OWNER: mock.signer.address });
    if (chainId !== 1) delete env[`HIDDEN_EDGES_RELAYS_${chainId}`];
    const arming = SG.resolveLiveArming(env, LP.hiddenEdgesLiveSpec(env));
    assert.equal(arming.armed, true);
    const cfg = R.buildConfig({ ...env, HIDDEN_EDGES_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "state") });
    const breaker = S.createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => NOW });
    const open = () => R.openHiddenEdgesLive({
      env, cfg, armedConfig: arming.config, breaker, deps: { live: { fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } }, now: () => NOW,
    });
    return await run({ open, cfg, breaker, mock, liquidator: LP.evcSubAccount(mock.signer.address, cfg.euler?.liquidatorSubAccountId ?? 255) });
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}
const sentCount = (mock) => mock.state.relayLog.length + mock.state.sequencerLog.length;
const eulerEnv = (route) => ({ EULER_ENABLED: "1", MORPHO_ENABLED: "0", HIDDEN_EDGES_EULER_ROUTES_JSON: JSON.stringify({ [VAULT]: route }) });

// =================================================================================================================
describe("P1-1: the Euler realised-reward probe reads the account the surplus really lands in, and fails toward the breaker", () => {
  const signer = SG.createSigner(`0x${"5a".repeat(32)}`);
  const owner = signer.address.toLowerCase();
  const sub255 = LP.evcSubAccount(owner, 255);
  const probeOf = (route, liquidator = sub255) => LP.eulerRealizedProbe(route, { chainId: 1, liquidator, owner, liabilityVault: VAULT, nativeUsdMicro: 3_000_000_000n });
  const balanceOfData = (a) => `${SEL_BAL}${hex40(a).padStart(64, "0")}`;

  it("a plain ERC-20 surplus is read at the owner EOA by default (sub-account 255 has no key); the probe is chargeUnknown", () => {
    const p = probeOf(eulerRoute());
    assert.equal(p.data, balanceOfData(owner), "balanceOf(owner), never balanceOf(sub-account 255)");
    assert.equal(p.chargeUnknown, true);
    assert.equal(probeOf(eulerRoute({ profitAccount: "$OWNER" })).data, balanceOfData(owner));
  });

  it("$LIQUIDATOR with a plain ERC-20 is refused for a sub-account other than 0, accepted at sub-account 0 (= the owner)", () => {
    assert.throws(() => probeOf(eulerRoute({ profitAccount: "$LIQUIDATOR" })), /PROFIT_ACCOUNT_UNSPENDABLE/);
    assert.equal(probeOf(eulerRoute({ profitAccount: "$LIQUIDATOR" }), LP.evcSubAccount(owner, 0)).data, balanceOfData(owner));
  });

  it("a route vault's shares may stay in the sub-account (default $LIQUIDATOR there); a bad profitAccount is refused", () => {
    const shares = eulerRoute({ profitToken: COLL, profitTokenDecimals: 18 });
    assert.equal(probeOf(shares).data, balanceOfData(sub255), "collateral vault shares: read at the sub-account");
    assert.equal(probeOf({ ...shares, profitAccount: "$OWNER" }).data, balanceOfData(owner));
    assert.equal(probeOf(eulerRoute({ profitToken: VAULT, profitTokenDecimals: 18, profitAccount: "$LIQUIDATOR" })).data, balanceOfData(sub255), "liability vault shares");
    for (const bad of ["$EVC", "owner", 1, ["$OWNER"]]) assert.throws(() => probeOf(eulerRoute({ profitAccount: bad })), /ROUTES_INVALID: route profitAccount/, String(bad));
  });

  it("the native-currency sentinel 0xeeee... is refused (it has no balanceOf; it used to pass as wrapped native 1:1)", () => {
    assert.throws(() => probeOf(eulerRoute({ profitToken: E.NATIVE })), /native-currency sentinel/);
    assert.throws(() => probeOf(eulerRoute({ profitToken: E.NATIVE.toUpperCase().replace("0X", "0x") })), /native-currency sentinel/);
  });

  for (const [label, route, onCall] of [
    ["a codeless profitToken (eth_call answers 0x)", eulerRoute(), () => null],
    ["profitToken = 0xeeee... (native sentinel)", eulerRoute({ profitToken: E.NATIVE }), () => null],
    ["$LIQUIDATOR with a plain ERC-20 at sub-account 255", eulerRoute({ profitAccount: "$LIQUIDATOR" }), null],
  ]) {
    it(`the armed start is refused for ${label}: nothing is signed and the session's locks are released`, async () => {
      await withArmed({ env: eulerEnv(route), onCall: (c) => checkLiquidationOk(c) ?? (onCall ? onCall(c) : null), usdc: onCall ? null : usdcAt(() => 0n) }, async ({ open, mock }) => {
        await assert.rejects(open(), (err) => err.code === "CONFIG_INVALID" && /profitToken check failed/.test(err.message));
        assert.equal(sentCount(mock), 0);
      });
    });
  }

  it("the session opens again once the route is fixed (the refused start released its signer locks)", async () => {
    await withArmed({ env: eulerEnv(eulerRoute()), onCall: checkLiquidationOk, usdc: usdcAt(() => 0n) }, async ({ open }) => {
      const live = await open();
      live.close();
      const again = await open();
      again.close();
    });
  });

  it("reviewer 3b: three winning liquidations whose USDC surplus lands in the owner EOA never trip the breaker (before: HALT)", async () => {
    let ownerAddr = null;
    const credits = []; // block numbers at which +50 USDC reached the owner
    const balanceAt = (who, tag) => (who === ownerAddr && tag !== "latest" ? BigInt(credits.filter((b) => b <= tag).length) * 50_000_000n : 0n);
    await withArmed({ env: eulerEnv(eulerRoute()), onCall: checkLiquidationOk, usdc: usdcAt(balanceAt) }, async ({ open, mock, breaker, cfg, liquidator }) => {
      ownerAddr = mock.signer.address.toLowerCase();
      const live = await open();
      try {
        for (let i = 1; i <= 3; i++) {
          const res = await live.execute({ morpho: { plans: [] }, euler: { summary: { block: mock.state.headNumber, blockHash: headHashOf(mock.state.headNumber) }, plans: [readyEuler(liquidator, { opportunityId: `win-${i}`, violator: addr(0x70 + i) })] }, nowMs: NOW });
          assert.equal(res.broadcast, 1, JSON.stringify(res.results));
          credits.push(mock.state.headNumber + 1n);
          mock.mine(res.results[0].txHash, 1, 300_000n, 2n * GWEI);
          const rec = await live.session.reconcile(1);
          assert.equal(rec.state, "MINED_SUCCESS", JSON.stringify(rec));
          assert.equal(BigInt(rec.realizedProfitWei), (50_000_000n * 10n ** 18n) / 3_000_000_000n, "50 USDC at $3000/ETH");
          mock.state.headNumber += 1n;
        }
        assert.equal(breaker.status().tripped, false, JSON.stringify(breaker.status().reasons));
        assert.equal(breaker.status().consecutiveReverts, 0);
        assert.equal(fs.existsSync(path.join(cfg.stateDir, "HALT")), false);
      } finally {
        live.close();
      }
    });
  });

  it("a reward reading that cannot be taken (every endpoint fails the historical read) is charged to the breaker", async () => {
    await withArmed({ env: eulerEnv(eulerRoute()), onCall: checkLiquidationOk, usdc: usdcAt(() => 0n), histFail: true }, async ({ open, mock, breaker, liquidator }) => {
      const live = await open();
      try {
        const res = await live.execute({ morpho: { plans: [] }, euler: { summary: { block: 20_000_000n, blockHash: headHashOf(20_000_000n) }, plans: [readyEuler(liquidator)] }, nowMs: NOW });
        assert.equal(res.broadcast, 1, JSON.stringify(res.results));
        mock.mine(res.results[0].txHash, 1, 300_000n, 2n * GWEI);
        const rec = await live.session.reconcile(1);
        assert.equal(rec.state, "MINED_SUCCESS_NET_LOSS", JSON.stringify(rec));
        assert.equal(rec.realizedProfitWei, null);
        assert.equal(breaker.status().consecutiveReverts, 1, "fails toward the breaker (before: no charge)");
      } finally {
        live.close();
      }
    });
  });
});

// =================================================================================================================
describe("P1-2 / P2-4 (reverted) at the bot seam (shared signer)", () => {
  it("P1-2: chain 1, $9.90 minProfit vs $2.03 base gas ($7.88 pre-tip net) clears a $5 floor and is signed (before: NET_BELOW_MIN)", async () => {
    await withArmed({ env: { MORPHO_MIN_NET_PROFIT_USD: "5", HIDDEN_EDGES_MORPHO_ROUTES_JSON: JSON.stringify({ [MARKET]: morphoRoute(1) }) }, onCall: v3Probe(11_000_000n), mock: { gasEstimate: 500_000n } }, async ({ open, mock }) => {
      const live = await open();
      try {
        const res = await live.execute({ morpho: { plans: [readyMorpho("m-a1")] }, euler: { plans: [] }, nowMs: NOW });
        assert.equal(res.results[0]?.outcome, "BROADCAST", JSON.stringify(res.results));
        assert.equal(res.broadcast, 1);
        assert.ok(sentCount(mock) > 0, "the bundle left for the private relays");
      } finally {
        live.close();
      }
    });
  });

  it("round 4 (P2-4 reverted): three healthy probe-less Base V3 wins landing above the clamped expected profit never trip the breaker (round 3: CONSECUTIVE_REVERTS HALT)", async () => {
    // the record's expectedProfitWei is min(plan profit, live minProfit): a gate budget, not realised profit. A win
    // that lands at the signed maxFee with an l1Fee spike costs more than that budget and is still a win.
    const env = { MORPHO_MIN_NET_PROFIT_USD: "5", HIDDEN_EDGES_MORPHO_ROUTES_JSON: JSON.stringify({ [MARKET]: morphoRoute(BASE) }) };
    await withArmed({ chainId: BASE, env, onCall: v3Probe(22_700_000n), mock: { baseFeeWei: 950_000_000n, estimateGas: 2_500_000n, l1FeeUpperBoundWei: 10n ** 14n } }, async ({ open, mock, breaker }) => {
      const live = await open();
      try {
        for (let i = 1; i <= 3; i++) {
          const res = await live.execute({ morpho: { plans: [readyMorpho(`m-w${i}`)] }, euler: { plans: [] }, nowMs: NOW });
          const r0 = res.results[0];
          assert.equal(r0.outcome, "BROADCAST", JSON.stringify(res.results));
          mock.mine(r0.txHash, 1, 2_900_000n, BigInt(r0.maxFeePerGas));
          mock.state.receipts.get(r0.txHash.toLowerCase()).l1Fee = SG.toQuantity(2n * 10n ** 15n);
          const rec = await live.session.reconcile(BASE);
          assert.equal(rec.state, "MINED_SUCCESS", JSON.stringify(rec));
          const st = breaker.status();
          assert.equal(st.consecutiveReverts, 0, `win ${i}`);
          assert.equal(st.tripped, false, `win ${i}: ${JSON.stringify(st.reasons)}`);
        }
        // the bot keeps trading: a fourth plan is still signed
        const res = await live.execute({ morpho: { plans: [readyMorpho("m-w4")] }, euler: { plans: [] }, nowMs: NOW });
        assert.equal(res.results[0]?.outcome, "BROADCAST", JSON.stringify(res.results));
      } finally {
        live.close();
      }
    });
  });
});

// =================================================================================================================
describe("P2-3: Morpho discovery keeps the tip and re-reads the whole reorg overlap behind a small provider cap", () => {
  const HEAD = 500_000_000n;
  const MKT = `0x${"a1".repeat(32)}`;
  const MORPHO = addr(0xb10);
  const WAD = 10n ** 18n;
  const E6 = 10n ** 6n;
  const q = (n) => `0x${BigInt(n).toString(16)}`;
  const topicOf = (a) => `0x${"0".repeat(24)}${a.slice(2)}`;
  const sel = Object.fromEntries(Object.entries(W.ABI).map(([k, f]) => [f.selector, k]));

  function makeChain(blockTimeMs, cap) {
    const chain = {
      head: HEAD, cap, events: [],
      cfg: W.morphoConfigFromEnv({
        MORPHO_RPC_URLS: "https://x.test", MORPHO_CHAIN_ID: "42161", MORPHO_BLUE: MORPHO,
        MORPHO_TARGETS_FILE: "t.json", MORPHO_NATIVE_PRICE_USD: "3000", MORPHO_BLOCK_TIME_MS: String(blockTimeMs),
      }),
      async call(method, params = []) {
        if (method === "eth_chainId") return q(42161n);
        if (method === "eth_getBlockByNumber") return { number: q(chain.head), timestamp: q(BigInt(NOW / 1000)), baseFeePerGas: "0x1" };
        if (method === "eth_gasPrice") return q(100_000_000n);
        if (method === "eth_getLogs") {
          const f = params[0];
          const from = BigInt(f.fromBlock);
          const to = BigInt(f.toBlock);
          if (chain.cap !== null && to - from + 1n > chain.cap) throw new S.RpcAnswerError("block range limit exceeded", -32005);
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
              case "idToMarketParams": return out([addr(0x05dc), addr(0xe7), addr(0x0c1), addr(0x1e1), 860n * 10n ** 15n]);
              case "preLiquidationParams": return out([800n * 10n ** 15n, 500n * 10n ** 15n, WAD, 1_010n * 10n ** 15n, 1_050n * 10n ** 15n, addr(0x0c1)]);
              case "position": return out([0n, 24_900n * E6 * E6, 10n * WAD]);
              case "isAuthorized": return out([true]);
              case "rateAtTarget": return out([(40n * 10n ** 15n) / W.SECONDS_PER_YEAR]);
              case "oraclePrice": return out([3_000n * 10n ** 24n]);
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
  const scan = (chain, state) => W.scanMorpho({
    cfg: chain.cfg, rpc: chain, nowMs: NOW,
    readFile: () => ({ targets: [{ marketId: MKT, borrower: addr(0x1001), preLiquidation: addr(0xa15), loanPriceUsd: "1" }] }),
    cycle: 8, morphoState: state,
  });

  it("morphoDiscoveryTipReserve covers every new block at the span (a fixed 2 did not)", () => {
    assert.equal(W.morphoDiscoveryTipReserve(0n, 9n), 0);
    assert.equal(W.morphoDiscoveryTipReserve(30n, 9n), 4);
    assert.equal(W.morphoDiscoveryTipReserve(30n, 10n), 3);
    assert.equal(W.morphoDiscoveryTipReserve(10_000n, 1n), W.MORPHO_DISCOVERY_MAX_REQUESTS_BOUND);
  });

  it("100 ms, 10-block cap, +30 blocks a cycle: a tip Borrow is found the cycle it lands and the scan never falls behind the head (before: 783 blocks behind after 60 cycles)", async () => {
    const chain = makeChain(100, 10n);
    const state = W.createMorphoScanState();
    const tip = addr(0xbeef);
    for (let c = 1; c <= 60; c++) {
      if (c > 1) chain.head += 30n;
      if (c === 10) chain.events.push({ borrower: tip, block: chain.head });
      const out = await scan(chain, state);
      if (c >= 10) assert.ok(out.results.some((r) => r.borrower === tip), `cycle ${c}: the tip Borrow is known`);
    }
    assert.equal(state.discovery.get(MKT).hi, chain.head, "every cycle read up to its head");
  });

  it("250 ms, 10-block cap: a 1-block reorg at the previous tip is seen within a few cycles (rolling re-read; before: 198 cycles)", async () => {
    const chain = makeChain(250, null);
    const state = W.createMorphoScanState();
    await scan(chain, state); // one clean cycle at HEAD
    chain.cap = 10n;
    const early = addr(0xaaaa);
    let seenAt = null;
    for (let c = 2; c <= 30 && seenAt === null; c++) {
      const prev = chain.head;
      chain.head += 12n;
      if (c === 5) chain.events.push({ borrower: early, block: prev }); // the reorged block now holds a Borrow
      const out = await scan(chain, state);
      if (c >= 5 && out.results.some((r) => r.borrower === early)) seenAt = c;
    }
    assert.ok(seenAt !== null && seenAt - 5 <= 4, `seen ${seenAt === null ? "never" : `${seenAt - 5} cycles late`}`);
  });

  it("an uncapped provider still completes every cycle (the rolling cursor never starts a pass it can afford from fin)", async () => {
    const chain = makeChain(250, null);
    const state = W.createMorphoScanState();
    for (let c = 1; c <= 5; c++) {
      chain.head += 12n;
      const out = await scan(chain, state);
      assert.deepEqual(out.summary.discoveryErrors, [], `cycle ${c}`);
      assert.equal(out.summary.discoveryBacklogBlocks, 0n);
    }
  });
});

// =================================================================================================================
describe("F-1: a non-canonical HIDDEN_EDGES_NATIVE_USD_<id> key refuses the start", () => {
  it("_08453, _0x2105 and other suffixes throw; canonical keys and empty values pass", () => {
    for (const k of ["HIDDEN_EDGES_NATIVE_USD_08453", "HIDDEN_EDGES_NATIVE_USD_0x2105", "HIDDEN_EDGES_NATIVE_USD_8453 ", "HIDDEN_EDGES_NATIVE_USD_BASE"]) {
      assert.throws(() => LP.nativeUsdResolver({ HIDDEN_EDGES_NATIVE_USD: "25", [k]: "3000" }, [BASE]), /CONFIG_INVALID/, k);
    }
    assert.equal(LP.nativeUsdResolver({ HIDDEN_EDGES_NATIVE_USD_8453: "3000", HIDDEN_EDGES_NATIVE_USD_08453: "" }, [BASE])(BASE), 3_000_000_000n);
  });
});

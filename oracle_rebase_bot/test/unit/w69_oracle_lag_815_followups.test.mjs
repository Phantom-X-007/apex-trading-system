// W69 (Lane B): follow-ups from the cross-vendor review of PR #815 (oracle-lag coalesced evidence):
//   N2 (liveness): a provider's own RPC fault (rate limit -32005, internal -32603, bare -32000 without call wording,
//      timeouts) is "no answer" from that provider, never a veto. Only a call-shaped answer (revert data, code 3,
//      revert / call-failure wording) vetoes. The >= 2 distinct attesting providers rule still has to be met.
//   N1 (staleness layer): the coalesced source re-pins evidence to a fresher attested head; a scan priced on a block
//      older than maxHeadAgeS must still refuse ONCHAIN_HEAD_STALE even when the attested head is fresh.
import { describe, it } from "node:test";
import assert from "node:assert/strict";

import * as S from "../../oracle_lag_sim_evidence.mjs";
import * as L from "../../oracle_lag_live_inputs.mjs";
import * as R from "../../oracle_rebase_runner.mjs";
import * as RS from "../../rpc_safety.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import * as Signer from "../../../keepers_evm/evm_live_signer.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const q = (n) => `0x${BigInt(n).toString(16)}`;
const word = (addr) => `0x${addr.slice(2).padStart(64, "0")}`;
const hashOf = (n) => `0x${BigInt(n).toString(16).padStart(64, "a")}`;

const EXECUTOR = A(0xe7e7);
const OPERATOR = A(0x0b0b);
const FEED = A(0x1111);
const USDC = A(0x41);
const BLOCK = 100n;
const TS = 1_800_000_000n;
const NOW_S = TS + 2n;
const NOW_MS = Number(NOW_S * 1_000n);
const GWEI = 1_000_000_000n;
const PROFIT = 50_000_000n;
const ID = "eth-lag";
const SEL_OPERATOR = Signer.functionSelector("operator()");
const BATCH_IN = [`${E.STEP_TUPLE}[]`, "address", "uint256"];

const ENV = {
  ORACLE_REBASE_EXECUTOR_V3_ADDRESS_1: EXECUTOR,
  ORACLE_REBASE_NATIVE_USD: "3000",
  ORACLE_REBASE_EXECUTION_ROUTES_JSON: JSON.stringify({
    [ID]: {
      chainId: 1, path: "BATCH_STEPS", profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "250000",
      steps: [
        { kind: "psmSellGem", psm: A(0x43), gem: USDC, outToken: A(0x42), usr: "$EXECUTOR", amountIn: "100000000000" },
        { kind: "curveExchange", pool: A(0x44), i: 1, j: 0, tokenIn: A(0x42), tokenOut: USDC },
      ],
    },
  }),
};
const revertErr = (sig, args = []) => new RS.RpcAnswerError("execution reverted", 3, E.encodeV3Error(sig, args));
const builtPlan = () => R.oracleLagSimPlanBuilder(ENV)({
  scanner: "oracle_lag", chainId: 1,
  plan: { kind: "ORACLE_LAG_PRESTAGE_PLAN", opportunityId: ID, chain: "ethereum", chainId: 1, netProfitUsdMicro: 60_000_000n },
}).plan;

function probe(provider, { fault = null, faultOn = "exact" } = {}) {
  const maybeFault = (what) => { if (fault && faultOn === what) throw fault(); };
  return {
    provider,
    async call(method, params) {
      if (method === "eth_blockNumber") return q(BLOCK);
      if (method === "eth_getBlockByNumber") return { number: q(BLOCK), hash: hashOf(BLOCK), timestamp: q(TS), baseFeePerGas: q(GWEI) };
      const [tx] = params;
      // #816 round 8: the pin check (Multicall3.getBlockNumber at the pinned hash) answers the pinned block
      if (method === "eth_call" && String(tx?.to).toLowerCase() === RS.MULTICALL3_ADDRESS) { maybeFault("pin"); return `0x${BLOCK.toString(16).padStart(64, "0")}`; }
      if (method === "eth_estimateGas") { maybeFault("gas"); return q(300_000n); }
      if (tx.data === SEL_OPERATOR) { maybeFault("operator"); return word(OPERATOR); }
      const [, , minProfit] = E.abiDecode(BATCH_IN, `0x${tx.data.slice(10)}`);
      if (minProfit === Signer.MAX_UINT256) { maybeFault("probe"); throw revertErr("InsufficientProfit(uint256,uint256)", [PROFIT, Signer.MAX_UINT256]); }
      maybeFault("exact");
      return "0x";
    },
  };
}
const simulate = (probes, { fromHint = null } = {}) => S.simulatePlanAtBlock({ probes, built: builtPlan(), block: { number: BLOCK, hash: hashOf(BLOCK) }, fromHint, now: () => NOW_MS });

// #816 round 6 (redesign): a provider ATTESTS only with a fully well-formed success on every call at the pinned hash;
// any other answer, of any shape, means it does not attest (it can neither veto nor pass a plan). >= 2 distinct
// attesting providers must AGREE. Every response shape the cross-vendor reviews used in rounds 1-5 is swept below.
const RATE = () => new RS.RpcAnswerError("too many requests", -32005);
const TIMEOUT = () => new RS.RpcAnswerError("request timed out", -32000);
const code3 = (data) => () => new RS.RpcAnswerError("execution reverted", 3, data);
let deep = { code: 3, data: "0x" };
for (let i = 0; i < 40; i += 1) deep = { data: deep };
const IP_MAX = E.encodeV3Error("InsufficientProfit(uint256,uint256)", [PROFIT, Signer.MAX_UINT256]);
const SHAPES = {
  // errors
  "rate limit -32005": () => { throw RATE(); },
  "timeout -32000": () => { throw TIMEOUT(); },
  "internal -32603": () => { throw new RS.RpcAnswerError("internal error", -32603); },
  "transport down": () => { throw new RS.RpcTransportError("down", { network: true }); },
  "revert code 3, no data": () => { throw code3()(); },
  "revert code 3, 0x": () => { throw code3("0x")(); },
  "revert StepFailed": () => { throw code3(E.encodeV3Error("StepFailed(uint256)", [1n]))(); },
  "revert Unauthorized": () => { throw code3(E.encodeV3Error("Unauthorized()"))(); },
  "-32000 execution reverted": () => { throw new RS.RpcAnswerError("execution reverted: x", -32000); },
  "-32000 invalid jump": () => { throw new RS.RpcAnswerError("invalid jump destination", -32000); },
  "-32603 wrapping code 3": () => { throw new RS.RpcAnswerError("internal error", -32603, { originalError: { code: 3, data: "0x" } }); },
  "-32603 cause reverted": () => { throw new RS.RpcAnswerError("internal error", -32603, { cause: { reverted: true } }); },
  "-32603 body echo with code 3": () => { throw new RS.RpcAnswerError("internal error", -32603, { body: { error: { code: 3 } } }); },
  "40-deep nested code 3": () => { throw new RS.RpcAnswerError("internal error", -32603, deep); },
  "unknown block with request echo": () => { throw new RS.RpcAnswerError("resource not found", -32001, { request: { params: [{ data: "0xdeadbeef" }] } }); },
  "gas required exceeds": () => { throw new RS.RpcAnswerError("gas required exceeds allowance", -32000); },
  // results
  null: () => null,
  "empty string": () => "",
  "odd hex": () => "0x1",
  "unexpected bytes": () => "0xdeadbeef",
  "structured reverted 0x": () => ({ reverted: true, returnData: "0x" }),
  "structured success with error": () => ({ success: true, returnData: "0x", error: { code: 3, message: "execution reverted" } }),
  "structured status 0": () => ({ status: "0x0", returnData: "0x" }),
};
// a forged success: a well-formed answer with a different probed profit (must make attesting providers disagree)
const FORGED_PROBE = () => { throw new RS.RpcAnswerError("execution reverted", 3, E.encodeV3Error("InsufficientProfit(uint256,uint256)", [PROFIT * 10n, Signer.MAX_UINT256])); };

function shaped(provider, call, fn) {
  const base = probe(provider);
  return {
    provider,
    async call(method, params) {
      const tx = params?.[0];
      if (method === "eth_blockNumber" && call === "head") return fn();
      if (method === "eth_getBlockByNumber" && call === "block") return fn();
      if (method === "eth_estimateGas" && call === "gas") return fn();
      if (method === "eth_call" && String(tx?.to).toLowerCase() === RS.MULTICALL3_ADDRESS && call === "pin") return fn();
      if (method === "eth_call" && tx?.data === SEL_OPERATOR && call === "operator") return fn();
      if (method === "eth_call" && tx?.data !== SEL_OPERATOR && String(tx?.to).toLowerCase() !== RS.MULTICALL3_ADDRESS) {
        const [, , minProfit] = E.abiDecode(BATCH_IN, `0x${tx.data.slice(10)}`);
        if (minProfit === Signer.MAX_UINT256 && call === "probe") return fn();
        if (minProfit !== Signer.MAX_UINT256 && call === "exact") return fn();
      }
      return base.call(method, params);
    },
  };
}

describe("#816 round 6: one provider can neither veto nor pass; >= 2 agreeing well-formed successes decide", () => {
  const CALLS = ["operator", "probe", "exact", "gas", "pin", "head", "block"];
  for (const warm of [false, true]) {
    it(`sweep (${warm ? "warm" : "cold"}): ${Object.keys(SHAPES).length} shapes x ${CALLS.length} calls, 3 and 2 providers`, async () => {
      const bad = [];
      for (const call of CALLS) {
        for (const [name, fn] of Object.entries(SHAPES)) {
          // a head ABOVE the block is a well-formed (if inflated) head: covered by the dedicated staleness test below
          if (call === "head" && name === "unexpected bytes") continue;
          const opts = { fromHint: warm ? OPERATOR : null };
          // 3 providers: the two honest decide; c never attests with a non-success
          const r3 = await simulate([probe("a.example"), probe("b.example"), shaped("c.example", call, fn)], opts);
          if (r3.refusedReason || JSON.stringify(r3.simulation?.providers) !== JSON.stringify(["a.example", "b.example"])) bad.push(`3:${call}:${name}:${r3.refusedReason ?? r3.simulation.providers}`);
          // 2 providers: one honest is never enough
          const r2 = await simulate([probe("a.example"), shaped("c.example", call, fn)], opts);
          if (!r2.refusedReason || r2.simulation) bad.push(`2:${call}:${name}:passed`);
        }
      }
      assert.deepEqual(bad, []);
    });
  }

  it("staleness: the highest attesting head refuses a stale simulation (accepted trade-off: one inflated head forces a refusal, never a pass)", async () => {
    const ahead = await simulate([probe("a.example"), probe("b.example"), shaped("c.example", "head", () => q(BLOCK + 1n))]);
    assert.equal(ahead.refusedReason, "SIM_BLOCK_STALE", RS.safeJson(ahead));
    const inflated = await simulate([probe("a.example"), probe("b.example"), shaped("c.example", "head", () => "0xdeadbeef")]);
    assert.equal(inflated.refusedReason, "SIM_BLOCK_STALE", "documented liveness cost");
    assert.equal(inflated.simulation, undefined);
    const below = await simulate([probe("a.example"), shaped("c.example", "head", () => q(BLOCK - 1n))]);
    assert.notEqual(below.refusedReason, undefined, "a provider whose head is below the block it served does not attest");
  });

  // Codex review of e3bd828d (round 6)
  it("R6-1: a malformed error object on one provider excludes only that provider (no SIM_FAILED for everyone)", async () => {
    const weird = () => { const e = new Error("invalid"); e.code = { toString: null, valueOf: null }; throw e; };
    for (const call of ["exact", "probe", "gas", "operator"]) {
      const r = await simulate([probe("a.example"), probe("b.example"), shaped("c.example", call, weird)]);
      assert.equal(r.refusedReason, undefined, `${call}: ${RS.safeJson(r)}`);
      assert.deepEqual(r.simulation.providers, ["a.example", "b.example"]);
    }
  });

  it("R6-2: contradictory answers never attest (conflicting flags, conflicting payloads, result+error envelope)", async () => {
    const both = () => ({ success: true, reverted: true, returnData: IP_MAX });
    const twoPayloads = () => ({ success: true, returnData: "0x", output: E.encodeV3Error("StepFailed(uint256)", [1n]) });
    for (const [call, fn] of [["probe", both], ["exact", twoPayloads]]) {
      const r = await simulate([probe("a.example"), shaped("c.example", call, fn)]);
      assert.notEqual(r.refusedReason, undefined, `${call}: a contradictory answer must not supply the second vote`);
    }
    const envelope = RS.makeRpc("https://c.example/rpc", { retries: 0, fetchImpl: async (_u, init) => ({
      ok: true, status: 200, headers: { get: () => null },
      text: async () => JSON.stringify({ jsonrpc: "2.0", id: JSON.parse(init.body).id, result: "0x", error: { code: 3, message: "execution reverted", data: IP_MAX } }),
    }) });
    await assert.rejects(envelope.call("eth_call", [{ to: EXECUTOR, data: "0x" }, "latest"]), (e) => e instanceof RS.RpcTransportError);
  });

  it("R6-3: an implausible gas estimate (< 21,000 or > 60M) never supplies a vote", async () => {
    for (const g of ["0x1", "0x5207", "0xdeadbeef"]) {
      const r = await simulate([probe("a.example"), shaped("c.example", "gas", () => g)]);
      assert.notEqual(r.refusedReason, undefined, `gas ${g} attested`);
    }
    const ok = await simulate([shaped("a.example", "gas", () => "0x5208"), shaped("c.example", "gas", () => "0x5208")]); // exactly 21,000
    assert.equal(ok.refusedReason, undefined, RS.safeJson(ok));
  });

  it("R6-4: eth_estimateGas is pinned to the evidence block HASH (EIP-1898), like every eth_call", async () => {
    const seen = [];
    const spy = { provider: "a.example", async call(method, params) { if (method === "eth_estimateGas") seen.push(params[1]); return probe("a.example").call(method, params); } };
    await simulate([spy, probe("b.example")]);
    assert.ok(seen.length > 0);
    for (const tagArg of seen) assert.deepEqual(tagArg, { blockHash: hashOf(BLOCK), requireCanonical: true });
  });

  it("a forged well-formed success (different probed profit) refuses SIM_PROVIDER_DISAGREE with 3 or 2 providers", async () => {
    for (const probes of [
      [probe("a.example"), probe("b.example"), shaped("c.example", "probe", FORGED_PROBE)],
      [probe("a.example"), shaped("c.example", "probe", FORGED_PROBE)],
    ]) {
      const r = await simulate(probes);
      assert.equal(r.refusedReason, "SIM_PROVIDER_DISAGREE", RS.safeJson(r));
    }
  });

  it("every provider reverting the plan the same way is labelled SIM_REVERTED; all faulting is SIM_UNATTESTED", async () => {
    const step = SHAPES["revert StepFailed"];
    const rev = await simulate([shaped("a.example", "exact", step), shaped("b.example", "exact", step)]);
    assert.equal(rev.refusedReason, "SIM_REVERTED", RS.safeJson(rev));
    const down = await simulate([shaped("a.example", "exact", SHAPES["rate limit -32005"]), shaped("b.example", "exact", SHAPES["rate limit -32005"])]);
    assert.equal(down.refusedReason, "SIM_UNATTESTED", RS.safeJson(down));
  });

  it("warm path: a stale cached operator's early answers never count; the fresh operator's do", async () => {
    const STALE = A(0x0a0a);
    const res = await simulate([probe("a.example"), probe("b.example"), shaped("c.example", "operator", () => { throw RATE(); })], { fromHint: STALE });
    assert.equal(res.refusedReason, undefined, RS.safeJson(res));
    assert.deepEqual(res.simulation.providers, ["a.example", "b.example"]);
  });

  // Codex review of c4c19602 (round 8)
  it("R8-1: a provider that ignores the block-hash pin (answers at its own head) never attests, whatever its gas says", async () => {
    const atHead = () => `0x${(BLOCK + 7n).toString(16).padStart(64, "0")}`;
    const lowGas = (p) => ({ provider: p.provider, async call(m, params) { return m === "eth_estimateGas" ? q(21_000n) : p.call(m, params); } });
    const three = await simulate([probe("a.example"), probe("b.example"), lowGas(shaped("c.example", "pin", atHead))]);
    assert.equal(three.refusedReason, undefined, RS.safeJson(three));
    assert.deepEqual(three.simulation.providers, ["a.example", "b.example"]);
    assert.equal(three.simulation.gasUsed, 300_000n, "an unpinned estimate never lowers the combined gas");
    const two = await simulate([probe("a.example"), lowGas(shaped("c.example", "pin", atHead))]);
    assert.equal(two.refusedReason, "SIM_UNATTESTED", RS.safeJson(two));
    assert.match(two.detail, /c\.example:PIN_NOT_HONOURED/);
  });

  it("R8-2: on Arbitrum-family chains the pin is proven by the block timestamp (Multicall3 block.number is the L1 number there)", async () => {
    const seen = [];
    const arb = (name) => {
      const base = probe(name);
      return { provider: name, async call(m, params) {
        const tx = params?.[0];
        if (m === "eth_call" && String(tx?.to).toLowerCase() === RS.MULTICALL3_ADDRESS) {
          seen.push(tx.data);
          return tx.data === RS.FN_MC_GET_BLOCK_TIMESTAMP.selector ? `0x${TS.toString(16).padStart(64, "0")}` : `0x${(19_000_000n).toString(16).padStart(64, "0")}`;
        }
        return base.call(m, params);
      } };
    };
    const ok = await S.simulatePlanAtBlock({ probes: [arb("a.example"), arb("b.example")], built: builtPlan(), block: { number: BLOCK, hash: hashOf(BLOCK) }, now: () => NOW_MS, chainId: 42161 });
    assert.equal(ok.refusedReason, undefined, RS.safeJson(ok));
    assert.ok(seen.length > 0 && seen.every((d) => d === RS.FN_MC_GET_BLOCK_TIMESTAMP.selector));
    // the same answers on a chain WITHOUT the exception are checked by block number and refused (L1 number != pinned block)
    const eth = await S.simulatePlanAtBlock({ probes: [arb("a.example"), arb("b.example")], built: builtPlan(), block: { number: BLOCK, hash: hashOf(BLOCK) }, now: () => NOW_MS, chainId: 1 });
    assert.notEqual(eth.refusedReason, undefined);
  });

  it("R8-3: a JSON-RPC envelope carrying both result and error (even error:null) is a transport fault, never an answer", async () => {
    for (const error of [null, false, 0, "", { code: 3 }]) {
      const rpc = RS.makeRpc("https://c.example/rpc", { retries: 0, fetchImpl: async (_u, init) => ({
        ok: true, status: 200, headers: { get: () => null },
        text: async () => JSON.stringify({ jsonrpc: "2.0", id: JSON.parse(init.body).id, result: "0x1", error }),
      }) });
      await assert.rejects(rpc.call("eth_blockNumber", []), (e) => e instanceof RS.RpcTransportError, `error=${JSON.stringify(error)}`);
    }
    const plain = RS.makeRpc("https://c.example/rpc", { retries: 0, fetchImpl: async (_u, init) => ({
      ok: true, status: 200, headers: { get: () => null }, text: async () => JSON.stringify({ jsonrpc: "2.0", id: JSON.parse(init.body).id, result: "0x1" }),
    }) });
    assert.equal(await plain.call("eth_blockNumber", []), "0x1");
  });

  // Codex review of c41bfbf0 (round 9): eth_estimateGas cannot prove its block, so attesting estimates must AGREE
  it("R9-1: a provider honouring the eth_call pin but estimating gas elsewhere cannot supply the deciding vote with a different estimate", async () => {
    const at = (g) => () => q(g);
    for (const g of [250_000n, 22_000n, 60_000_000n]) {
      const two = await simulate([probe("a.example"), shaped("c.example", "gas", at(g))]);
      assert.equal(two.refusedReason, "SIM_PROVIDER_DISAGREE", `${g}: ${RS.safeJson(two)}`);
      const three = await simulate([probe("a.example"), probe("b.example"), shaped("c.example", "gas", at(g))]);
      assert.equal(three.refusedReason, "SIM_PROVIDER_DISAGREE", `${g} (3 providers): never recorded as the gas`);
    }
  });

  it("R9-2: estimates within 2 % agree (honest clients' search ratio) and the highest is recorded; just past 2 % refuses", async () => {
    const within = await simulate([probe("a.example"), shaped("c.example", "gas", () => q(306_000n))]); // +2.0 %
    assert.equal(within.refusedReason, undefined, RS.safeJson(within));
    assert.equal(within.simulation.gasUsed, 306_000n);
    const past = await simulate([probe("a.example"), shaped("c.example", "gas", () => q(306_001n))]);
    assert.equal(past.refusedReason, "SIM_PROVIDER_DISAGREE");
    assert.equal(S.GAS_ESTIMATE_TOLERANCE_BPS, 200n);
  });

  it("scan path: makeRpc keeps retry/failover for provider-fault HTTP answers (round-5 regression)", async () => {
    let n = 0;
    const fetchImpl = async (url, init) => {
      const body = JSON.parse(init.body);
      n += 1;
      if (String(url).includes("primary")) return { ok: false, status: 429, headers: { get: () => null }, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, error: { code: -32005, message: "rate", data: null } }) };
      return { ok: true, status: 200, headers: { get: () => null }, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result: body.method === "eth_chainId" ? "0x1" : { number: "0x64", timestamp: q(TS), hash: hashOf(100n), baseFeePerGas: q(GWEI) } }) };
    };
    const rpc = RS.makeFailoverRpc(["https://primary.example.invalid", "https://secondary.example.invalid"], { expectChainId: 1, fetchImpl, retries: 0, retryDelayMs: 0 });
    const head = await RS.getHead(rpc);
    assert.equal(head.number, 100n);
    assert.ok(n >= 2);
  });
});

describe("N1: the scan block's own age still bounds coalesced evidence", () => {
  const feedRow = { opportunityId: ID, asset: "ETH", oracleKind: "chainlink", feedAddress: FEED, decimals: 8, deviationThresholdBp: 50, heartbeatS: 3600 };
  const quote = (atS) => ({ price: 322_000_000_000n, conf: 100_000_000n, expo: -8, publishTimeS: atS - 1n, priceId: "ff".repeat(32) });
  const run = async ({ scanBlockS }) => {
    const attested = { number: BLOCK, hash: hashOf(BLOCK), timestampS: NOW_S - 1n };
    const src = L.createLiveOracleLagEvidenceSource({
      cfg: { chainId: 1, feedsFile: "feeds.json" },
      readFeeds: () => [feedRow],
      refStream: () => ({ protocol: "pyth_hermes", getFreshPythQuotes: ({ atOrBeforeS }) => ({ ETH: quote(atOrBeforeS ?? attested.timestampS) }) }),
      now: () => NOW_MS,
    });
    const scanBlock = BLOCK - (NOW_S - 1n - scanBlockS) / 12n;
    return src({
      scans: [{
        scanner: "oracle_lag", chainId: 1,
        summary: { blockNumber: scanBlock, blockTimestampS: scanBlockS },
        plans: [{ kind: "ORACLE_LAG_PRESTAGE_PLAN", opportunityId: ID, asset: "ETH" }],
      }],
      // what the coalesced source hands back: the round read at a fresh attested head, newer than the scan block
      onWanted: async () => ({
        ok: true, block: attested, providers: ["a.example", "b.example"],
        rounds: new Map([[ID, { ok: true, decimals: 8, round: { roundId: 5n, answer: 320_000_000_000n, updatedAt: attested.timestampS - 30n, answeredInRound: 5n } }]]),
      }),
    });
  };

  it("a scan block 5 minutes old is refused ONCHAIN_HEAD_STALE even though the attested head is fresh", async () => {
    const out = await run({ scanBlockS: NOW_S - 300n });
    assert.equal(out.byOpportunity[ID].refusedReason, "ONCHAIN_HEAD_STALE", RS.safeJson(out));
    assert.equal(out.byOpportunity[ID].oracle, undefined);
  });

  it("a fresh scan block re-pinned to a fresher attested head still produces evidence (no over-refusal)", async () => {
    const out = await run({ scanBlockS: NOW_S - 13n });
    assert.equal(out.byOpportunity[ID].refusedReason, undefined, RS.safeJson(out));
    assert.equal(out.byOpportunity[ID].provenance.chainlink.blockNumber, BLOCK);
  });

  it("the bound is maxHeadAgeS exactly: at the bound passes, 1 s past refuses", async () => {
    const atBound = await run({ scanBlockS: NOW_S - L.DEFAULT_LIVE_BOUNDS.maxHeadAgeS });
    assert.equal(atBound.byOpportunity[ID].refusedReason, undefined, RS.safeJson(atBound));
    const past = await run({ scanBlockS: NOW_S - L.DEFAULT_LIVE_BOUNDS.maxHeadAgeS - 1n });
    assert.equal(past.byOpportunity[ID].refusedReason, "ONCHAIN_HEAD_STALE");
  });
});

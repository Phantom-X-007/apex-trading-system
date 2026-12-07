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

const PROVIDER_FAULTS = {
  "rate limit -32005": () => new RS.RpcAnswerError("too many requests", -32005),
  "internal error -32603": () => new RS.RpcAnswerError("internal error", -32603),
  "-32000 request timed out": () => new RS.RpcAnswerError("request timed out", -32000),
};
// fail closed: anything not positively a provider fault vetoes (Codex review of #816 at a8e32147)
const CALL_ANSWERS = {
  "data-less revert, code 3": () => new RS.RpcAnswerError("execution reverted", 3),
  "-32000 with revert wording": () => new RS.RpcAnswerError("execution reverted: StepFailed", -32000),
  "-32603 wrapping revert data": () => new RS.RpcAnswerError("internal error", -32603, E.encodeV3Error("StepFailed(uint256)", [0n])),
  "out of gas": () => new RS.RpcAnswerError("out of gas", -32000),
  "Geth -32000 invalid jump destination (no revert data)": () => new RS.RpcAnswerError("invalid jump destination", -32000),
  "Geth -32000 stack underflow": () => new RS.RpcAnswerError("stack underflow (0 <=> 1)", -32000),
  "unrecognised -32000 server error": () => new RS.RpcAnswerError("server error", -32000),
};

describe("N2: a provider's own RPC fault is no answer, never a veto", () => {
  for (const [name, fault] of Object.entries(PROVIDER_FAULTS)) {
    for (const faultOn of ["operator", "probe", "exact", "gas"]) {
      it(`${name} on ${faultOn} from 1 of 3 providers: the other 2 attest`, async () => {
        const res = await simulate([probe("a.example"), probe("b.example"), probe("c.example", { fault, faultOn })]);
        assert.equal(res.refusedReason, undefined, RS.safeJson(res));
        assert.deepEqual(res.simulation.providers, ["a.example", "b.example"]);
        assert.equal(res.simulation.profitRaw, PROFIT);
      });
    }
    it(`${name} from 1 of 2 providers: refused SIM_UNATTESTED (cannot reach 2 attesting providers), not SIM_REVERTED`, async () => {
      const res = await simulate([probe("a.example"), probe("b.example", { fault, faultOn: "exact" })]);
      assert.equal(res.refusedReason, "SIM_UNATTESTED", RS.safeJson(res));
      assert.equal(res.simulation, undefined);
    });
  }

  for (const [name, answer] of Object.entries(CALL_ANSWERS)) {
    it(`${name} on the plan call from 1 of 3 providers still vetoes`, async () => {
      const res = await simulate([probe("a.example"), probe("b.example"), probe("c.example", { fault: answer, faultOn: "exact" })]);
      assert.equal(res.refusedReason, "SIM_REVERTED", RS.safeJson(res));
      assert.equal(res.simulation, undefined);
    });
  }

  it("a sibling call's provider fault never hides the same provider's revert (code 3 0x on plan + -32005 on gas)", async () => {
    const mixed = {
      provider: "c.example",
      async call(method, params) {
        const p = probe("c.example");
        if (method === "eth_estimateGas") throw new RS.RpcAnswerError("too many requests", -32005);
        if (method === "eth_call" && params[0].data !== SEL_OPERATOR) {
          const [, , minProfit] = E.abiDecode(BATCH_IN, `0x${params[0].data.slice(10)}`);
          if (minProfit !== Signer.MAX_UINT256) throw new RS.RpcAnswerError("execution reverted", 3, "0x");
        }
        return p.call(method, params);
      },
    };
    const res = await simulate([probe("a.example"), probe("b.example"), mixed]);
    assert.equal(res.refusedReason, "SIM_REVERTED", RS.safeJson(res));
    assert.equal(res.simulation, undefined);
  });

  it("a probe that reverts with anything but InsufficientProfit still vetoes when a sibling call has a provider fault", async () => {
    const wrongProbe = {
      provider: "c.example",
      async call(method, params) {
        if (method === "eth_estimateGas") throw new RS.RpcAnswerError("too many requests", -32005);
        if (method === "eth_call" && params[0].data !== SEL_OPERATOR) {
          const [, , minProfit] = E.abiDecode(BATCH_IN, `0x${params[0].data.slice(10)}`);
          if (minProfit === Signer.MAX_UINT256) throw revertErr("StepFailed(uint256)", [1n]);
        }
        return probe("c.example").call(method, params);
      },
    };
    const res = await simulate([probe("a.example"), probe("b.example"), wrongProbe]);
    assert.equal(res.refusedReason, "SIM_REVERTED", RS.safeJson(res));
  });

  // Codex review of 855ab739 (round 2): every call a provider answered is judged before any sibling fault counts
  const RATE = () => new RS.RpcAnswerError("too many requests", -32005);
  const TIMEOUT = () => new RS.RpcAnswerError("request timed out", -32000);
  const ipErr = (minProfitArg) => new RS.RpcAnswerError("execution reverted", 3, E.encodeV3Error("InsufficientProfit(uint256,uint256)", [PROFIT, minProfitArg]));
  /** provider c with per-call overrides: each is () => value or throws */
  function custom(provider, { probeFn, exactFn, gasFn, opFn, headFn } = {}) {
    const base = probe(provider);
    return {
      provider,
      async call(method, params) {
        if (method === "eth_blockNumber" && headFn) return headFn();
        if (method === "eth_estimateGas" && gasFn) return gasFn();
        if (method === "eth_call" && params[0].data === SEL_OPERATOR && opFn) return opFn();
        if (method === "eth_call" && params[0].data !== SEL_OPERATOR) {
          const [, , minProfit] = E.abiDecode(BATCH_IN, `0x${params[0].data.slice(10)}`);
          if (minProfit === Signer.MAX_UINT256 && probeFn) return probeFn();
          if (minProfit !== Signer.MAX_UINT256 && exactFn) return exactFn();
        }
        return base.call(method, params);
      },
    };
  }
  const throws = (mk) => () => { throw mk(); };
  const three = (c, opts) => simulate([probe("a.example"), probe("b.example"), c], opts);

  it("R2-1: a structured {reverted:true} exact result vetoes even with a sibling gas fault or probe timeout", async () => {
    const reverted = () => ({ reverted: true, returnData: "0x" });
    for (const c of [custom("c.example", { exactFn: reverted, gasFn: throws(RATE) }), custom("c.example", { exactFn: reverted, probeFn: throws(TIMEOUT) })]) {
      const res = await three(c);
      assert.equal(res.refusedReason, "SIM_REVERTED", RS.safeJson(res));
    }
  });

  it("R2-2a: a probe InsufficientProfit with the wrong minProfit arg is malformed even when gas is rate-limited", async () => {
    const res = await three(custom("c.example", { probeFn: throws(() => ipErr(10n)), gasFn: throws(RATE) }));
    assert.equal(res.refusedReason, "SIM_RETURN_MALFORMED", RS.safeJson(res));
  });

  it("R2-2b: a valid structured InsufficientProfit probe + rate-limited gas is no answer (3 providers attest, 2 -> SIM_UNATTESTED)", async () => {
    const structuredProbe = () => ({ reverted: true, returnData: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [PROFIT, Signer.MAX_UINT256]) });
    const c = () => custom("c.example", { probeFn: structuredProbe, gasFn: throws(RATE) });
    const ok = await three(c());
    assert.equal(ok.refusedReason, undefined, RS.safeJson(ok));
    assert.deepEqual(ok.simulation.providers, ["a.example", "b.example"]);
    const two = await simulate([probe("a.example"), c()]);
    assert.equal(two.refusedReason, "SIM_UNATTESTED", RS.safeJson(two));
  });

  it("R2-3: revert evidence nested inside a -32603 envelope vetoes (string data, code 3 under data.data)", async () => {
    for (const mk of [
      () => new RS.RpcAnswerError("internal error", -32603, "execution reverted"),
      () => new RS.RpcAnswerError("internal error", -32603, { data: { code: 3, message: "execution reverted", data: "0x" } }),
      () => new RS.RpcAnswerError("internal error", -32603, { data: { code: 3, data: "0x" } }),
    ]) {
      const res = await three(custom("c.example", { exactFn: throws(mk) }));
      assert.equal(res.refusedReason, "SIM_REVERTED", RS.safeJson(res));
    }
  });

  it("R2-4: an operator() revert vetoes even when the same provider's eth_blockNumber timed out", async () => {
    const res = await three(custom("c.example", { headFn: throws(TIMEOUT), opFn: throws(() => new RS.RpcAnswerError("execution reverted", 3)) }));
    assert.equal(res.refusedReason, "SIM_EXECUTOR_UNREADABLE", RS.safeJson(res));
  });

  for (const warm of [false, true]) it(`exhaustive (${warm ? "warm: operator cached, plan calls sent early" : "cold"}): over every (operator, probe, exact, gas) outcome mix of provider c, any veto refuses, faults alone never veto`, async () => {
    const IP_MAX = E.encodeV3Error("InsufficientProfit(uint256,uint256)", [PROFIT, Signer.MAX_UINT256]);
    const code3 = () => new RS.RpcAnswerError("execution reverted", 3);
    const OP = { normal: null, fault: throws(RATE), veto: throws(code3) };
    const PROBE = {
      normal: null, normalStructured: () => ({ reverted: true, returnData: IP_MAX }), fault: throws(TIMEOUT),
      vetoErr: throws(code3), vetoWrongArg: throws(() => ipErr(10n)), vetoNoRevert: () => "0x",
    };
    const EXACT = { normal: null, fault: throws(RATE), vetoErr: throws(code3), vetoStructured: () => ({ reverted: true, returnData: "0x" }), vetoBytes: () => "0xdeadbeef" };
    const GAS = { normal: null, fault: throws(() => new RS.RpcAnswerError("internal error", -32603)), vetoErr: throws(code3), vetoZero: () => "0x0" };
    const bad = [];
    for (const [on, of] of Object.entries(OP)) for (const [pn, pf] of Object.entries(PROBE)) for (const [en, ef] of Object.entries(EXACT)) for (const [gn, gf] of Object.entries(GAS)) {
      const names = [on, pn, en, gn];
      const anyVeto = names.some((n) => n.startsWith("veto"));
      const anyFault = names.includes("fault");
      const res = await three(custom("c.example", { opFn: of ?? undefined, probeFn: pf ?? undefined, exactFn: ef ?? undefined, gasFn: gf ?? undefined }), { fromHint: warm ? OPERATOR : null });
      const label = names.join("/");
      // an operator() fault stops that provider before the plan calls run, so its later vetoes are never asked for
      // (on the warm path the plan calls are sent with the cached operator in parallel, so their vetoes ARE asked)
      const vetoAsked = on === "veto" || (anyVeto && (on !== "fault" || warm));
      if (vetoAsked) { if (!res.refusedReason) bad.push(`${label}: passed`); continue; }
      const want = anyFault ? ["a.example", "b.example"] : ["a.example", "b.example", "c.example"];
      if (res.refusedReason || JSON.stringify(res.simulation.providers) !== JSON.stringify(want)) bad.push(`${label}: ${res.refusedReason ?? res.simulation.providers}`);
    }
    assert.deepEqual(bad, []);
  });

  // Codex review of 29ce6d87 (round 3)
  it("R3-1: warm path, operator() rate-limited and the exact call reverted: SIM_REVERTED (the early answer is judged)", async () => {
    const res = await three(custom("c.example", { opFn: throws(RATE), exactFn: throws(() => new RS.RpcAnswerError("execution reverted", 3, "0x")) }), { fromHint: OPERATOR });
    assert.equal(res.refusedReason, "SIM_REVERTED", RS.safeJson(res));
  });

  it("R3-2: a structured reverted operator() result vetoes even when the header read timed out", async () => {
    const res = await three(custom("c.example", { headFn: throws(TIMEOUT), opFn: () => ({ reverted: true, returnData: "0x" }) }));
    assert.equal(res.refusedReason, "SIM_EXECUTOR_UNREADABLE", RS.safeJson(res));
  });

  it("R3-3: nested revert evidence vetoes inside an unknown-block-shaped error and at any depth", async () => {
    let deep = { code: 3, data: "0x" };
    for (let i = 0; i < 10; i++) deep = { data: deep };
    for (const mk of [
      () => new RS.RpcAnswerError("resource not found", -32001, { data: { code: 3, data: "0x" } }),
      () => new RS.RpcAnswerError("internal error", -32603, deep),
    ]) {
      const res = await three(custom("c.example", { exactFn: throws(mk) }));
      assert.equal(res.refusedReason, "SIM_REVERTED", RS.safeJson(res));
    }
  });

  it("R3-over-refusal: hex metadata (a request id) in a provider fault is not revert evidence", async () => {
    const res = await three(custom("c.example", { exactFn: throws(() => new RS.RpcAnswerError("too many requests", -32005, { requestId: "0xabcdef01" })) }));
    assert.equal(res.refusedReason, undefined, RS.safeJson(res));
    assert.deepEqual(res.simulation.providers, ["a.example", "b.example"]);
  });

  // Codex review of 03327eaf (round 4)
  it("R4-1: a JSON-RPC revert answer sent with HTTP 400 is the node's answer; a 429 rate-limit body stays a transport fault", async () => {
    const httpRpc = (status, error) => RS.makeRpc("https://c.example/rpc", {
      retries: 0,
      fetchImpl: async (_u, init) => ({ ok: status < 300, status, headers: { get: () => null }, text: async () => JSON.stringify({ jsonrpc: "2.0", id: JSON.parse(init.body).id, error }) }),
    });
    await assert.rejects(httpRpc(400, { code: 3, message: "execution reverted", data: "0x" }).call("eth_call", [{ to: EXECUTOR, data: "0x" }, "latest"]),
      (e) => e instanceof RS.RpcAnswerError && e.code === 3);
    await assert.rejects(httpRpc(429, { code: -32005, message: "too many requests" }).call("eth_call", [{ to: EXECUTOR, data: "0x" }, "latest"]),
      (e) => e instanceof RS.RpcTransportError);
    // end to end: provider c's 400 revert vetoes
    const c400 = { provider: "c.example", call: (m, p) => (m === "eth_call" && p[0].data !== SEL_OPERATOR && E.abiDecode(BATCH_IN, `0x${p[0].data.slice(10)}`)[2] !== Signer.MAX_UINT256
      ? httpRpc(400, { code: 3, message: "execution reverted", data: "0x" }).call(m, p) : probe("c.example").call(m, p)) };
    const res = await three(c400);
    assert.equal(res.refusedReason, "SIM_REVERTED", RS.safeJson(res));
  });

  it("R4-2: an execution failure wrapped in a provider-fault envelope vetoes (nested originalError / cause)", async () => {
    for (const mk of [
      () => new RS.RpcAnswerError("internal error", -32603, { originalError: { code: -32000, message: "max code size exceeded" } }),
      () => new RS.RpcAnswerError("internal error", -32603, { cause: { reverted: true } }),
      () => new RS.RpcAnswerError("too many requests", -32005, { originalError: { code: -32015, message: "something odd" } }),
    ]) {
      const res = await three(custom("c.example", { exactFn: throws(mk) }));
      assert.equal(res.refusedReason, "SIM_REVERTED", RS.safeJson(res));
    }
  });

  it("R4-3: an unknown-block answer that echoes the request calldata is no answer (not a veto)", async () => {
    const echo = () => new RS.RpcAnswerError("resource not found", -32001, { request: { method: "eth_call", params: [{ to: EXECUTOR, data: "0xdeadbeef" }] } });
    const res = await three(custom("c.example", { exactFn: throws(echo) }));
    assert.equal(res.refusedReason, undefined, RS.safeJson(res));
    assert.deepEqual(res.simulation.providers, ["a.example", "b.example"]);
  });

  it("R4-4: warm path, operator changed and the header timed out: the stale operator's early revert does not veto", async () => {
    const STALE = A(0x0a0a);
    // every provider rejects plan calls sent from the stale operator (Unauthorized), like the real executor
    const opAware = (provider, { headTimeout = false } = {}) => ({
      provider,
      async call(method, params) {
        if (method === "eth_blockNumber" && headTimeout) throw TIMEOUT();
        const tx = params[0];
        if ((method === "eth_call" || method === "eth_estimateGas") && tx?.data !== SEL_OPERATOR && tx?.from && tx.from.toLowerCase() !== OPERATOR.toLowerCase()) {
          throw revertErr("Unauthorized()");
        }
        return probe(provider).call(method, params);
      },
    });
    const res = await simulate([opAware("a.example"), opAware("b.example"), opAware("c.example", { headTimeout: true })], { fromHint: STALE });
    // a and b answer operator() = OPERATOR (!= STALE), re-simulate from OPERATOR and attest; c timed out on its header
    assert.equal(res.refusedReason, undefined, RS.safeJson(res));
    assert.deepEqual(res.simulation.providers, ["a.example", "b.example"]);
  });

  it("a call-shaped revert from operator() still refuses SIM_EXECUTOR_UNREADABLE", async () => {
    const res = await simulate([probe("a.example"), probe("b.example"), probe("c.example", { fault: CALL_ANSWERS["data-less revert, code 3"], faultOn: "operator" })]);
    assert.equal(res.refusedReason, "SIM_EXECUTOR_UNREADABLE", RS.safeJson(res));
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

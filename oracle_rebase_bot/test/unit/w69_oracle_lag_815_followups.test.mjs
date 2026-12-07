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
const simulate = (probes) => S.simulatePlanAtBlock({ probes, built: builtPlan(), block: { number: BLOCK, hash: hashOf(BLOCK) }, now: () => NOW_MS });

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

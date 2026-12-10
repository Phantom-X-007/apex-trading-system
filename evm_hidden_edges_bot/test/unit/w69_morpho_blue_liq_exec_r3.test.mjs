// W69 (lane-b) #842 round 3 (Codex REQUEST_CHANGES at 9130782d). Offline mocks only; nothing signs or sends.
//   The repo's quorum rule (PR #828, openScanQuorum.callMany): EVERY provider that gives a confirmed answer must agree,
//   and at least two must answer; never a majority, never a dropped outlier. Only a provider with NO confirmed answer
//   (transport error, refusal of the pin's hash, failed confirmPin) is left out.
//   A  Codex's case: a third provider's confirmed 25,000,001 estimate refuses the plan; the armed gate forwards nothing
//   B  property: for random 2-4 provider answer sets, the agreement gate passes iff >= 2 confirmed answers AND all agree
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { after, describe, it } from "node:test";

import * as X from "../../morpho_blue_liq_exec.mjs";
import * as R from "../../hidden_edges_runner.mjs";
import { RpcAnswerError, RpcTransportError, abiDecode, abiEncode, createCircuitBreaker, toQuantity } from "../../rpc_and_safety.mjs";
import { encodeV3Error } from "../../../keepers_evm/executor_v3_encoder.mjs";
import {
  A, BW, CID, COLA, COLB, E18, HEAD, HOSTS, NOW_MS, SENDS, SEL, cand, cfgFor, cleanupTmp, node as baseNode, rpcOver, tmpDir, twoCycles,
} from "./morpho_blue_multi_market_fixture.mjs";

after(cleanupTmp);
const MAXU = (1n << 256n) - 1n;
const V = X.UNIV3_VENUES[CID];
const EXEC = A(0xe0e0);
const OP = A(0x0b0b);
const HASH_A = `0x${HEAD.toString(16).padStart(62, "0")}00`; // the fixture's pinned hash at HEAD
const QUOTE = (tokenIn, amountIn) => (tokenIn === COLA ? (amountIn * 999n) / 1000n : tokenIn === COLB ? (amountIn * 1_000n * 10n ** 6n * 999n) / (E18 * 1000n) : 0n);
const PROFIT = { [COLA]: 42_000_000_000_000_000n, [COLB]: 85_000_000n };
const pinnedAt = (tag) => tag && typeof tag === "object" && String(tag.blockHash).toLowerCase() === HASH_A && tag.requireCanonical === true;
const insufficient = (actual) => encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, MAXU]);

/** A provider on the pin's hash; `gas` is its eth_estimateGas reply (a bigint quantity, or a function throwing / returning raw). */
function node({ gas = 800_000n } = {}) {
  return baseNode({
    row: (t, sel, args) => {
      if ((t === V.router || t === V.quoter) && sel === SEL(X.FN.factory)) return [true, abiEncode(["address"], [V.factory])];
      if (t === EXEC && sel === SEL(X.FN.operator)) return [true, abiEncode(["address"], [OP])];
      if (t === V.quoter && sel === SEL(X.FN.quote)) {
        const [tin, , amt, fee] = abiDecode(X.FN.quote.inTypes, args);
        return fee === 500n ? [true, abiEncode(X.FN.quote.outTypes, [QUOTE(String(tin).toLowerCase(), amt), 0n, 1n, 90_000n])] : [false, "0x"];
      }
      return null;
    },
    raw: (method, params, n) => {
      const col = String(params[0]?.data ?? "").toLowerCase().includes(COLA.slice(2)) ? COLA : COLB;
      if (method === "eth_estimateGas") {
        if (!pinnedAt(params[1])) throw new RpcAnswerError("header not found", -32000);
        return typeof gas === "function" ? gas() : toQuantity(gas);
      }
      if (method !== "eth_call" || String(params[0].to).toLowerCase() !== EXEC) return undefined;
      n.simCalls++;
      if (!pinnedAt(params[1])) throw new RpcAnswerError("header not found", -32000);
      throw new RpcAnswerError("execution reverted", 3, insufficient(PROFIT[col]));
    },
  });
}
const exCfg = () => cfgFor({ blueLiqExec: { executor: EXEC, maxExec: 8 } });
const execOf = async (nodes) => cand((await twoCycles(nodes, exCfg())).second, BW).execution;

describe("#842 r3 A: a confirmed answer is never dropped (Codex's case)", () => {
  it("Codex: 800,000 / 800,000 / 25,000,001 on three pinned providers -> GAS_ESTIMATE_MISMATCH, no signer plan", async () => {
    const e = await execOf([node(), node(), node({ gas: 25_000_001n })]);
    assert.equal(e.status, "GAS_ESTIMATE_MISMATCH", String(e.error ?? ""));
    assert.equal(e.livePlan, undefined);
    // the 25,000,000 control (in range, out of band) refuses the same way
    assert.equal((await execOf([node(), node(), node({ gas: 25_000_000n })])).status, "GAS_ESTIMATE_MISMATCH");
  });
  it("a confirmed zero, malformed or reverting estimate from a third provider refuses too (never a 2-of-3 vote)", async () => {
    for (const gas of [0n, () => "not-hex", () => { throw new RpcAnswerError("execution reverted", 3, "0x"); }]) {
      const e = await execOf([node(), node(), node({ gas })]);
      assert.equal(e.status, "GAS_ESTIMATE_MISMATCH", `${String(gas)}: ${String(e.error ?? "")}`);
      assert.equal(e.livePlan, undefined);
    }
  });
  it("a third provider with NO answer (transport error) is left out: the other two make the plan", async () => {
    const e = await execOf([node(), node(), node({ gas: () => { throw new RpcTransportError("RPC request failed: ECONNRESET", { network: true }); } })]);
    assert.equal(e.status, "SIMULATED_READY", String(e.error ?? ""));
    assert.equal(e.gasEstimate, 800_000n);
  });
  it("every confirmed estimate agreeing but above MAX_GAS_ESTIMATE -> GAS_ESTIMATE_OUT_OF_RANGE (was: dropped, UNAVAILABLE)", async () => {
    const big = X.MAX_GAS_ESTIMATE + 1n;
    const e = await execOf([node({ gas: big }), node({ gas: big })]);
    assert.equal(e.status, "GAS_ESTIMATE_OUT_OF_RANGE");
    assert.equal(e.livePlan, undefined);
  });
  // the armed runner (stub session in place of the signer): the forwarded signer plans and the status on disk
  const runArmed = async (nodes) => {
    SENDS.length = 0;
    const stateDir = tmpDir();
    const env = {
      HIDDEN_EDGES_STATE_DIR: stateDir, HIDDEN_EDGES_LIVE_ARMED: "0", FIREPIT_ENABLED: "0", EULER_ENABLED: "0", MORPHO_CHAIN_ID: String(CID), MORPHO_BLOCK_TIME_MS: "2000",
      MORPHO_RPC_URLS: HOSTS.join(","), HIDDEN_EDGES_MORPHO_INDEX_PATH: path.join(stateDir, "morpho_index.json"), HIDDEN_EDGES_EXECUTOR_V3_ADDRESS_8453: EXEC,
    };
    const cfg = R.buildConfig(env, { stateDir });
    const breaker = createCircuitBreaker({ stateDir, ...cfg.breaker, now: () => NOW_MS });
    const rpc = rpcOver(nodes);
    const seen = [];
    const live = { chains: [], execute: async (x) => (seen.push(x), { planned: 0, broadcast: 0, results: [] }), statusFields: () => ({}) };
    const ctx = { cfg, now: () => NOW_MS, sample: false, breaker, rpcFor: () => rpc, lastAlerts: new Map(), say: () => {}, morphoState: {}, blueLiqWaitMs: 5000, live };
    await R.runCycle({ ...ctx, cycle: 1 });
    await R.runCycle({ ...ctx, cycle: 2 });
    const forwarded = seen.filter((x) => x.blueLiqOnly).flatMap((x) => X.morphoBlueLiqLivePlans(x.blueLiq, new Map([[CID, EXEC]])).plans);
    const onDisk = JSON.parse(fs.readFileSync(path.join(stateDir, "keeper_status.json"), "utf8"));
    return { forwarded, statuses: onDisk.scanners.morpho_blue_liq.candidates.map((c) => c.execution?.status) };
  };
  it("armed runner gate (stub session): Codex's three-provider case forwards no plan (an honest third forwards); nothing is sent", async () => {
    const honest = await runArmed([node(), node(), node()]);
    assert.ok(honest.forwarded.length >= 1, "control: three agreeing providers do reach the armed gate");
    const codex = await runArmed([node(), node(), node({ gas: 25_000_001n })]);
    assert.equal(codex.forwarded.length, 0);
    assert.ok(codex.statuses.includes("GAS_ESTIMATE_MISMATCH"));
    assert.equal(codex.statuses.filter((s) => s === "SIMULATED_READY").length, 0);
    assert.deepEqual(SENDS, []);
  });
});

describe("#842 r3 B: property — the agreement gate passes iff >= 2 confirmed answers and ALL confirmed ones agree", () => {
  const P = 7_000_000n;
  const SIM = {
    A: () => { throw new RpcAnswerError("execution reverted", 3, insufficient(P)); },
    B: () => { throw new RpcAnswerError("execution reverted", 3, insufficient(P + 1n)); },
    UPPER: () => { throw new RpcAnswerError("execution reverted", 3, insufficient(P).toUpperCase().replace(/^0X/, "0x")); }, // same bytes, other case
    SUCCESS: () => "0x",
    MALFORMED: () => 42,
    ERROR: () => { throw new RpcAnswerError("header not found", -32000); },
  };
  const simKey = { A: "A", UPPER: "A", B: "B", SUCCESS: "SUCCESS", MALFORMED: "MALFORMED" };
  const rnd = (() => {
    let x = 0x2545f4914f6cdd1dn;
    return (n) => {
      x ^= (x << 13n) & 0xffffffffffffffffn; x ^= x >> 7n; x ^= (x << 17n) & 0xffffffffffffffffn;
      return Number(x % BigInt(n));
    };
  })();
  const pick = (arr) => arr[rnd(arr.length)];
  const LO = 1_000_000n;
  const gasAnswer = () => {
    const k = pick(["EQUAL", "EQUAL", "IN_BAND", "IN_BAND", "BAND_EDGE", "OUT_OF_BAND", "OVER_CAP", "CAP", "ZERO", "REVERT", "MALFORMED", "ERROR", "ERROR"]);
    const g = { EQUAL: LO, IN_BAND: LO + BigInt(rnd(20_001)), BAND_EDGE: LO + 20_000n, OUT_OF_BAND: LO + 20_001n + BigInt(rnd(5_000_000)), OVER_CAP: X.MAX_GAS_ESTIMATE + 1n, CAP: X.MAX_GAS_ESTIMATE, ZERO: 0n }[k];
    return { k, g };
  };
  const binding = { encode: () => "0x12345678" };

  it("4,000 random 2-4 provider sets (confirmed / unconfirmed / error x equal / in-band / out-of-band / out-of-range)", async () => {
    let ready = 0;
    let refused = 0;
    const codes = new Map();
    for (let i = 0; i < 4_000; i++) {
      const n = 2 + rnd(3);
      const provs = Array.from({ length: n }, () => ({
        sim: pick(["A", "A", "A", "A", "UPPER", "B", "SUCCESS", "MALFORMED", "ERROR", "ERROR"]),
        gas: gasAnswer(),
        confirmed: rnd(5) !== 0,
      }));
      const ps = provs.map((s) => ({
        async call(method) {
          if (method === "eth_call") return SIM[s.sim]();
          if (method !== "eth_estimateGas") throw new Error(`unexpected ${method}`);
          switch (s.gas.k) {
            case "REVERT": throw new RpcAnswerError("execution reverted", 3, "0x");
            case "MALFORMED": return "0xzz";
            case "ERROR": throw new RpcTransportError("RPC request failed: ETIMEDOUT", { network: true }); // r4: a typed network failure (a bare Error is an answer)
            default: return toQuantity(s.gas.g);
          }
        },
      }));
      const q = { head: { hash: HASH_A }, scanProviders: ps, confirmPin: (p) => (provs[ps.indexOf(p)].confirmed ? Promise.resolve() : Promise.reject(new Error("pin lost"))) };

      // reference: only providers that gave a confirmed answer count, and every one of them must agree
      const sims = provs.filter((s) => s.confirmed && s.sim !== "ERROR").map((s) => simKey[s.sim]);
      const gases = provs.filter((s) => s.confirmed && s.gas.k !== "ERROR").map((s) => s.gas);
      const simOk = sims.length >= 2 && sims.every((k) => k === sims[0]) && (sims[0] === "A" || sims[0] === "B");
      const gasNums = gases.every((g) => g.g !== undefined) ? gases.map((g) => g.g) : null;
      const lo = gasNums?.length ? gasNums.reduce((x, y) => (y < x ? y : x)) : null;
      const hi = gasNums?.length ? gasNums.reduce((x, y) => (y > x ? y : x)) : null;
      const gasOk = gases.length >= 2 && gasNums !== null && hi * 10_000n <= lo * 10_200n && lo > 0n && hi <= X.MAX_GAS_ESTIMATE;
      const expectReady = simOk && gasOk;

      let got = null;
      let err = null;
      try {
        got = await X.simulateOnQuorum(q, { executor: EXEC, operator: OP, binding });
      } catch (e) {
        err = e;
      }
      const label = `case ${i}: ${JSON.stringify(provs, (_, v) => (typeof v === "bigint" ? String(v) : v))}`;
      assert.equal(got !== null, expectReady, `${label} -> ${err?.code ?? "READY"} ${err?.message ?? ""}`);
      if (expectReady) {
        ready++;
        assert.equal(got.actual, sims[0] === "A" ? P : P + 1n);
        assert.equal(got.gasEstimate, hi, "costed at the highest confirmed estimate");
        assert.equal(got.gasEstimates, gases.length, "every confirmed estimate was counted");
      } else {
        refused++;
        assert.ok(err?.code, `${label}: refusal carries a code`);
        codes.set(err.code, (codes.get(err.code) ?? 0) + 1);
      }
    }
    assert.ok(ready > 60 && refused > 1_000,`coverage: ${ready} ready, ${refused} refused`);
    for (const c of ["SIM_QUORUM_UNMET", "SIM_PROVIDER_DISAGREEMENT", "SIM_UNEXPECTED_SUCCESS", "GAS_ESTIMATE_UNAVAILABLE", "GAS_ESTIMATE_MISMATCH", "GAS_ESTIMATE_OUT_OF_RANGE"]) {
      assert.ok((codes.get(c) ?? 0) > 0, `coverage: no case refused ${c} (${JSON.stringify([...codes])})`);
    }
  });
});

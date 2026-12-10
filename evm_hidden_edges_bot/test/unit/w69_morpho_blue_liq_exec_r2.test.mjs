// W69 (lane-b) #842 round 2 (Codex REQUEST_CHANGES at 1f4b01e3). Offline mocks only; nothing signs or sends.
//   A  every read behind a plan is pinned BY HASH on >= 2 providers (a reply for another block is no answer)
//   B  agreement rules: identical simulation bytes; gas estimates within GAS_ESTIMATE_AGREE_BPS (max used), else a named decline
//   C  rounding: costs up, proceeds down, exact BigInt; READY only if net after bid >= min > 0 (property test vs rationals)
//   D  keeper_status.json holds a calldata hash + size, never calldata, armed or not
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { after, describe, it } from "node:test";

import * as X from "../../morpho_blue_liq_exec.mjs";
import * as R from "../../hidden_edges_runner.mjs";
import * as S from "../../morpho_blue_liq_scanner.mjs";
import { MULTICALL3_ADDRESS, RpcAnswerError, abiDecode, abiEncode, createCircuitBreaker, keccak256, toQuantity } from "../../rpc_and_safety.mjs";
import { encodeV3Error } from "../../../keepers_evm/executor_v3_encoder.mjs";
import {
  A, BU, BW, CID, COLA, COLB, E18, E24, HEAD, HOSTS, MORPHO, NOW_MS, SCALE, SENDS, SEL, WETH, cand, cfgFor, cleanupTmp, node as baseNode, rpcOver, tmpDir, twoCycles,
} from "./morpho_blue_multi_market_fixture.mjs";

after(cleanupTmp);
const MAXU = (1n << 256n) - 1n;
const V = X.UNIV3_VENUES[CID];
const EXEC = A(0xe0e0);
const OP = A(0x0b0b);
const HASH_A = `0x${HEAD.toString(16).padStart(62, "0")}00`; // the fixture's pinned hash at HEAD
const HASH_B = `0x${HEAD.toString(16).padStart(62, "0")}bb`; // another block at the same height
const QUOTE = (tokenIn, amountIn) => (tokenIn === COLA ? (amountIn * 999n) / 1000n : tokenIn === COLB ? (amountIn * 1_000n * 10n ** 6n * 999n) / (E18 * 1000n) : 0n);
const PROFIT = { [COLA]: 42_000_000_000_000_000n, [COLB]: 85_000_000n };
const pinnedAt = (tag, hash) => tag && typeof tag === "object" && String(tag.blockHash).toLowerCase() === hash && tag.requireCanonical === true;
const notFound = () => new RpcAnswerError("header not found", -32000);
const insufficient = (actual) => encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, MAXU]);

/**
 * A provider on the pin's branch (hash A). It answers the simulation and eth_estimateGas ONLY for the EIP-1898
 * { blockHash: A, requireCanonical: true } tag, as a node holding A does; `branchB` models a backend on another block
 * at the same height (answers a number or hash B, refuses hash A); `reorgAfterReply` drops hash A right after it
 * answered its first simulation (its later pinned batches find no such block).
 */
function node({ sim = (col) => PROFIT[col], simData = null, gas = 800_000n, baseFee = 1n, branchB = false, reorgAfterReply = false, tags = null } = {}) {
  let reorged = false;
  return baseNode({
    baseFee,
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
      if (reorged && method === "eth_call" && String(params[0].to).toLowerCase() === MULTICALL3_ADDRESS) throw notFound();
      const col = String(params[0]?.data ?? "").toLowerCase().includes(COLA.slice(2)) ? COLA : COLB;
      if (method === "eth_estimateGas") {
        tags?.push(params[1]);
        const ok = branchB ? !pinnedAt(params[1], HASH_A) : pinnedAt(params[1], HASH_A);
        if (!ok) throw notFound();
        return toQuantity(typeof gas === "function" ? gas(col) : gas);
      }
      if (method !== "eth_call" || String(params[0].to).toLowerCase() !== EXEC) return undefined;
      tags?.push(params[1]);
      n.simCalls++;
      if (!(branchB ? !pinnedAt(params[1], HASH_A) : pinnedAt(params[1], HASH_A))) throw notFound();
      if (reorgAfterReply) reorged = true;
      const data = simData ? simData(col) : insufficient(sim(col));
      throw new RpcAnswerError("execution reverted", 3, data);
    },
  });
}
const exCfg = (extra = {}) => cfgFor({ blueLiqExec: { executor: EXEC, maxExec: 8 }, ...extra });
const execOf = async (nodes, cfg = exCfg()) => cand((await twoCycles(nodes, cfg)).second, BW).execution;

describe("#842 r2 A: every read behind a plan is pinned by the scan pin's HASH on >= 2 providers", () => {
  it("the simulation and eth_estimateGas carry { blockHash: pin, requireCanonical: true }, never a block number", async () => {
    const tags = [];
    const e = await execOf([node({ tags }), node({ tags })]);
    assert.equal(e.status, "SIMULATED_READY", String(e.error ?? ""));
    assert.ok(tags.length >= 4);
    for (const t of tags) assert.ok(pinnedAt(t, HASH_A), `unpinned read tag ${JSON.stringify(t)}`);
    assert.equal(e.livePlan.pricedAtBlockHash, HASH_A);
  });
  it("Codex #2: estimates from a backend on hash B at the same height are no answer (GAS_ESTIMATE_UNAVAILABLE, no signer plan)", async () => {
    // the simulation answers at hash A on both providers; each provider's estimate comes from a hash-B backend
    const split = () => {
      const a = node();
      const b = node({ branchB: true });
      return { ...a, simCalls: 0, async call(method, params) { return (method === "eth_estimateGas" ? b : a).call(method, params); } };
    };
    const e = await execOf([split(), split()]);
    assert.equal(e.status, "GAS_ESTIMATE_UNAVAILABLE");
    assert.equal(e.livePlan, undefined);
  });
  it("a provider that answered and then no longer holds the pin's hash (confirmPin fails after the reply) is not counted", async () => {
    const e = await execOf([node(), node({ reorgAfterReply: true })]);
    assert.equal(e.status, "SIM_QUORUM_UNMET");
    assert.equal(e.livePlan, undefined);
    // with a third honest provider the two that still hold hash A make the quorum
    const e3 = await execOf([node(), node({ reorgAfterReply: true }), node()]);
    assert.equal(e3.status, "SIMULATED_READY", String(e3.error ?? ""));
  });
  it("the base fee is the pinned header's (attested by every pinned batch), never eth_gasPrice", async () => {
    const e = await execOf([node({ baseFee: 7n }), node({ baseFee: 7n })]);
    assert.equal(e.baseFeeWei, 7n);
    assert.equal(e.gasCostWei, e.gasUnits * 7n);
  });
});

describe("#842 r2 B: agreement rules (PLAN_AGREEMENT_RULES)", () => {
  it("Codex #1: estimates 800,000 vs 1,000,000 decline GAS_ESTIMATE_MISMATCH (no signer plan)", async () => {
    const e = await execOf([node({ gas: 800_000n }), node({ gas: 1_000_000n })]);
    assert.equal(e.status, "GAS_ESTIMATE_MISMATCH");
    assert.equal(e.livePlan, undefined);
  });
  it("the 2 % band is exact: 1,000,000 / 1,020,000 plans at the MAX; 1,000,000 / 1,020,001 declines; one outlier of three declines", async () => {
    const ok = await execOf([node({ gas: 1_000_000n }), node({ gas: 1_020_000n })]);
    assert.equal(ok.status, "SIMULATED_READY", String(ok.error ?? ""));
    assert.equal(ok.gasEstimate, 1_020_000n);
    assert.equal(ok.gasUnits, 1_224_000n);
    assert.equal((await execOf([node({ gas: 1_000_000n }), node({ gas: 1_020_001n })])).status, "GAS_ESTIMATE_MISMATCH");
    assert.equal((await execOf([node(), node(), node({ gas: 900_000n })])).status, "GAS_ESTIMATE_MISMATCH");
    // Codex's 800,000 / 800,005 pair is inside the documented band: the plan is costed at the higher one
    const near = await execOf([node({ gas: 800_000n }), node({ gas: 800_005n })]);
    assert.equal(near.gasEstimate, 800_005n);
    assert.equal(near.gasUnits, 960_006n);
  });
  it("simulation answers must be byte-identical: the same decoded profit with different trailing bytes is SIM_PROVIDER_DISAGREEMENT", async () => {
    const e = await execOf([node(), node({ simData: (col) => `${insufficient(PROFIT[col])}00000000` })]);
    assert.equal(e.status, "SIM_PROVIDER_DISAGREEMENT");
    assert.doesNotMatch(e.error, /0x[0-9a-f]{65,}/i, "the refusal names the errors, never raw bytes");
  });
});

describe("#842 r2 C: costs round up, proceeds round down, READY only at net after bid >= min > 0", () => {
  const zeroBid = { bidShareBps: 0n, maxPriorityCapWei: 0n, minNetProfitWei: 1n };
  it("Codex #3: base fee 1, estimate 800,001, proceeds 960,002, min 1, no bid -> GAS_EXCEEDS_PROFIT (gas units 960,002)", async () => {
    const e = await execOf([node({ gas: 800_001n, sim: () => 960_002n }), node({ gas: 800_001n, sim: () => 960_002n })], exCfg({ sizing: zeroBid }));
    assert.equal(e.status, "GAS_EXCEEDS_PROFIT");
    assert.equal(e.gasUnits, 960_002n);
    assert.equal(e.netProfitWei, 0n);
    assert.equal(e.livePlan, undefined);
    const up = await execOf([node({ gas: 800_001n, sim: () => 960_003n }), node({ gas: 800_001n, sim: () => 960_003n })], exCfg({ sizing: zeroBid }));
    assert.equal(up.status, "SIMULATED_READY", String(up.error ?? ""));
    assert.equal(up.netAfterBidWei, 1n);
  });
  it("a configured minimum <= 0 is refused (INVALID_INPUT, no signer plan); net after bid below the minimum is NET_BELOW_MIN", async () => {
    const zero = await execOf([node(), node()], exCfg({ sizing: { ...zeroBid, minNetProfitWei: 0n } }));
    assert.equal(zero.status, "INVALID_INPUT");
    assert.equal(zero.livePlan, undefined);
    const high = await execOf([node(), node()], exCfg({ sizing: { ...zeroBid, minNetProfitWei: PROFIT[COLA] } }));
    assert.equal(high.status, "NET_BELOW_MIN");
    assert.equal(high.livePlan, undefined);
  });
  it("#874 round 2: no configured native-USD fallback: without a pinned native price the loan token never converts", () => {
    const st = S.createMorphoBlueLiqState();
    const px = SCALE / 3n + 7n; // an oracle price whose USD value of `raw` is fractional
    st.usdPx = new Map([[COLB, px]]);
    const nat = 3_000n * E18 + 1n;
    const raw = 1_000_001n;
    // (the old 4th argument, a configured native USD price, is ignored: it can never stand in for a refused feed)
    assert.equal(S.toWeiOf(st, CID, COLB, nat)(raw), null);
    st.usdPx.set(WETH, 3_000n * 10n ** 24n);
    assert.equal(S.toWeiOf(st, CID, COLB, nat)(raw), (raw * px) / (3_000n * 10n ** 24n)); // one floor of the exact ratio
  });

  // a straightforward rational reference: q = [num, den] with den > 0
  const fl = ([n, d]) => (n >= 0n ? n / d : -((-n + d - 1n) / d));
  const ce = ([n, d]) => -fl([-n, d]);
  const rnd = (() => {
    let x = 0x9e3779b97f4a7c15n;
    return (bits) => {
      x ^= (x << 13n) & 0xffffffffffffffffn; x ^= x >> 7n; x ^= (x << 17n) & 0xffffffffffffffffn;
      let out = 0n;
      for (let k = 0n; k < BigInt(bits); k += 64n) {
        x ^= (x << 13n) & 0xffffffffffffffffn; x ^= x >> 7n; x ^= (x << 17n) & 0xffffffffffffffffn;
        out = (out << 64n) | x;
      }
      return out & ((1n << BigInt(bits)) - 1n);
    };
  })();
  const pick = (arr) => arr[Number(rnd(16) % BigInt(arr.length))];
  it("property (4,000 random cases): toWeiOf + planEconomics equal the rational reference and never flatter the exact net", () => {
    const st = S.createMorphoBlueLiqState();
    let ready = 0;
    let boundary = 0;
    for (let i = 0; i < 4_000; i++) {
      const path = i % 3; // 0: WETH loan 1:1, 1: priced against the pinned WETH oracle, 2: no WETH price (#874 r2: null, no fallback)
      const px = 1n + rnd(pick([8, 40, 90, 120]));
      const pxN = 1n + rnd(pick([40, 90, 120]));
      const nat = 1n + rnd(pick([30, 64, 72]));
      st.usdPx = new Map(path === 1 ? [[COLB, px], [WETH, pxN]] : [[COLB, px]]);
      const raw = rnd(pick([8, 40, 70, 100]));
      const profitWei = S.toWeiOf(st, CID, path === 0 ? WETH : COLB, path === 2 ? nat : null)(raw);
      if (path === 2) {
        assert.equal(profitWei, null, `toWeiOf case ${i}: a configured native price never converts`);
        continue;
      }
      const proceedsQ = path === 0 ? [raw, 1n] : [raw * px, pxN];
      assert.equal(profitWei, fl(proceedsQ), `toWeiOf case ${i}`);

      const gasEstimate = 1n + (rnd(32) % X.MAX_GAS_ESTIMATE);
      const baseFeeWei = rnd(pick([1, 8, 34, 40]));
      const gasExactQ = [gasEstimate * 12n * baseFeeWei, 10n]; // estimate x 1.2 x base fee, exact
      // half the cases sit within a few wei of the zero-net boundary, where rounding decides
      const proceeds = i % 2 ? profitWei : ce([gasEstimate * 12n, 10n]) * baseFeeWei + (rnd(3) % 5n) - 2n;
      if (proceeds < 0n) continue;
      const sizing = { bidShareBps: rnd(14) % 10_001n, maxPriorityCapWei: rnd(pick([0, 20, 60])), minNetProfitWei: 1n + rnd(pick([1, 20, 50])) };
      const got = X.planEconomics({ profitWei: proceeds, gasEstimate, baseFeeWei, sizing });

      // reference, step by step in rationals
      const gasUnits = ce([gasEstimate * X.GAS_HEADROOM_BPS, 10_000n]);
      const net = proceeds - gasUnits * baseFeeWei;
      assert.equal(got.gasUnits, gasUnits);
      assert.equal(got.gasCostWei, gasUnits * baseFeeWei);
      assert.equal(got.netProfitWei, net);
      // never flatters: the net is <= the exact rational net, and short of it by less than one gas unit's fee
      assert.ok(net * 10n <= proceeds * 10n - gasExactQ[0]);
      assert.ok(proceeds * 10n - gasExactQ[0] - net * 10n < 10n * (baseFeeWei + 1n));
      if (net <= 0n) {
        assert.equal(got.status, "GAS_EXCEEDS_PROFIT");
        boundary++;
        continue;
      }
      const share = fl([net * sizing.bidShareBps, 10_000n]);
      const prio = share < sizing.maxPriorityCapWei ? share : sizing.maxPriorityCapWei;
      const tip = fl([prio, gasUnits]) * gasUnits;
      assert.equal(got.priorityBidWei, tip);
      assert.ok(tip <= prio);
      const exactAfterBidX10 = proceeds * 10n - gasExactQ[0] - tip * 10n;
      const expect = net - tip >= sizing.minNetProfitWei ? "SIMULATED_READY" : "NET_BELOW_MIN";
      assert.equal(got.status, expect, `case ${i}`);
      if (expect === "SIMULATED_READY") {
        ready++;
        assert.ok(got.netAfterBidWei >= sizing.minNetProfitWei && sizing.minNetProfitWei > 0n);
        assert.ok(exactAfterBidX10 >= sizing.minNetProfitWei * 10n, "READY only if the exact economics clear the minimum");
      }
    }
    assert.ok(ready > 100 && boundary > 100, `coverage: ${ready} ready, ${boundary} at or below zero net`);
  });
  it("planEconomics refuses a minimum <= 0 and an estimate outside (0, MAX_GAS_ESTIMATE]", () => {
    for (const minNetProfitWei of [0n, -1n, undefined]) {
      assert.throws(() => X.planEconomics({ profitWei: 10n ** 18n, gasEstimate: 1n, baseFeeWei: 1n, sizing: { bidShareBps: 0n, maxPriorityCapWei: 0n, minNetProfitWei } }), /must be > 0/);
    }
    for (const gasEstimate of [0n, X.MAX_GAS_ESTIMATE + 1n]) {
      assert.throws(() => X.planEconomics({ profitWei: 1n, gasEstimate, baseFeeWei: 1n, sizing: { bidShareBps: 0n, maxPriorityCapWei: 0n, minNetProfitWei: 1n } }), /gasEstimate/);
    }
    assert.equal(X.planEconomics({ profitWei: 10n ** 18n, gasEstimate: X.MAX_GAS_ESTIMATE, baseFeeWei: 1n, sizing: { bidShareBps: 5_000n, maxPriorityCapWei: 10n ** 16n, minNetProfitWei: 1n } }).gasUnits, 30_000_000n);
  });
});

describe("#842 r2 D: keeper_status.json holds a calldata hash and size, never calldata", () => {
  const LONG_HEX = /0x[0-9a-f]{65,}/i;
  const envFor = (stateDir) => ({
    HIDDEN_EDGES_STATE_DIR: stateDir, HIDDEN_EDGES_LIVE_ARMED: "0", FIREPIT_ENABLED: "0", EULER_ENABLED: "0", MORPHO_CHAIN_ID: String(CID), MORPHO_BLOCK_TIME_MS: "2000",
    MORPHO_RPC_URLS: HOSTS.join(","), HIDDEN_EDGES_MORPHO_INDEX_PATH: path.join(stateDir, "morpho_index.json"), HIDDEN_EDGES_EXECUTOR_V3_ADDRESS_8453: EXEC,
  });
  const runTwo = async (live) => {
    SENDS.length = 0;
    const stateDir = tmpDir();
    const cfg = R.buildConfig(envFor(stateDir), { stateDir });
    const breaker = createCircuitBreaker({ stateDir, ...cfg.breaker, now: () => NOW_MS });
    const rpc = rpcOver([node(), node()]);
    const ctx = { cfg, now: () => NOW_MS, sample: false, breaker, rpcFor: () => rpc, lastAlerts: new Map(), say: () => {}, morphoState: {}, blueLiqWaitMs: 5000, ...(live ? { live } : {}) };
    await R.runCycle({ ...ctx, cycle: 1 });
    const doc = await R.runCycle({ ...ctx, cycle: 2 });
    return { doc, text: fs.readFileSync(path.join(stateDir, "keeper_status.json"), "utf8") };
  };
  const checkStatus = (text) => {
    assert.doesNotMatch(text, LONG_HEX, "a hex string longer than a hash reached keeper_status.json");
    const onDisk = JSON.parse(text);
    const ready = onDisk.scanners.morpho_blue_liq.candidates.filter((c) => c.execution?.status === "SIMULATED_READY");
    assert.ok(ready.length >= 1);
    for (const c of ready) {
      assert.equal("calldata" in c.execution.plan, false);
      assert.match(c.execution.plan.calldataKeccak, /^0x[0-9a-f]{64}$/);
      assert.ok(Number.isSafeInteger(Number(c.execution.plan.calldataBytes)) && Number(c.execution.plan.calldataBytes) > 4);
      assert.equal(c.execution.livePlan, undefined);
    }
    return ready;
  };
  it("disarmed (HIDDEN_EDGES_LIVE_ARMED=0): no calldata on disk, nothing reaches a send / sign method", async () => {
    const { doc, text } = await runTwo(null);
    assert.equal(doc.armed, false);
    checkStatus(text);
    assert.deepEqual(SENDS, []);
  });
  it("armed session (stub signer): no calldata on disk; the hash on disk is the forwarded plan's calldata hash", async () => {
    const seen = [];
    const live = { chains: [], execute: async (x) => (seen.push(x), { planned: 0, broadcast: 0, results: [] }), statusFields: () => ({}) };
    const { doc, text } = await runTwo(live);
    assert.equal(doc.armed, true);
    const ready = checkStatus(text);
    const forwarded = seen.find((x) => x.blueLiqOnly).blueLiq.candidates.map((c) => c.execution?.livePlan).filter(Boolean);
    assert.equal(forwarded.length, ready.length);
    for (const p of forwarded) {
      const d = X.calldataDigest(p.data);
      assert.equal(d.calldataKeccak, keccak256(Buffer.from(p.data.slice(2), "hex")));
      assert.ok(ready.some((c) => c.execution.plan.calldataKeccak === d.calldataKeccak && Number(c.execution.plan.calldataBytes) === d.calldataBytes));
    }
    assert.deepEqual(SENDS, []);
  });
});

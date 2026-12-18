// OEV P3 (lane-b): bid optimizer B (pure), result reconciler R (read-only, mocked receipts / logs / traces) and the
// offline shade-table proposal. Offline only: nothing is signed or sent; caps are owner-only and default 0.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, it } from "node:test";

import * as B from "../../oev_bid_optimizer.mjs";
import * as R from "../../oev_result_reconciler.mjs";
import * as C from "../../oev_shade_calibration.mjs";
import * as O from "../../oev_opportunity_eval.mjs";
import { keeperCascadeSettings } from "../../keeper_runner.mjs";
import { RpcAnswerError, RpcNoAnswerError } from "../../../evm_hidden_edges_bot/rpc_and_safety.mjs";
import { D1, E6, E8, EXEC, USDC, WAD, WETH, addr, forwardOf, oevChain, oevNode, quorumOf, trigger } from "./oev_eval_fixture.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ETH = WAD;
const GWEI = 10n ** 9n;
const H = (n) => `0x${BigInt(n).toString(16).padStart(64, "0")}`;
const TABLE = Object.freeze([{ upToNetWei: ETH / 10n, bidShareBps: 9_000n }, { upToNetWei: ETH, bidShareBps: 8_000n }, { upToNetWei: 10n * ETH, bidShareBps: 6_000n }, { upToNetWei: null, bidShareBps: 3_000n }].map(Object.freeze));
const CFG = Object.freeze({ perTxCapWei: 100n * ETH, dailyCapWei: 1_000n * ETH, spentTodayWei: 0n, minNetWei: ETH / 1_000n, shadeTable: TABLE });
const opt = (net, over = {}) => ({ kind: "SINGLE", borrowers: [addr(0xb1)], expectedNetBeforeBidWei: net, gasUnits: 400_000n, gasCostWei: 400_000n * 7n, calldataKeccak: H(0xc0de), calldataBytes: 900, ...over });
const HB = 1_000n; // the caller's head: inside the evaluated window (pin 999, maxBlock 1003)
/** A P2 evaluation record (oevStatusRecord shape) holding `options`: confirmed report digest + pin, window open. */
const evalOf = (options, over = {}) => ({ status: "OK", report: { calldataKeccak: H(0x4e9), calldataBytes: 420 }, pin: { number: 999n, hash: H(0x919) }, trigger: { maxBlock: 1_003n }, options, ...over });
/** planOevBid input for option `o`; over.evalStatus sets the evaluation's status, other keys override the input. */
const input = (o, over = {}) => {
  const { evalStatus, ...rest } = over;
  return { evaluation: evalOf([o], "evalStatus" in over ? { status: evalStatus } : {}), option: o, flags: [], headBlock: HB, ...rest };
};
const plan = (net, cfg = CFG, over = {}) => B.planOevBid(input(opt(net), over), cfg);
let seed = 0x5eed;
const rnd = (max) => { // deterministic LCG for the property sweeps
  seed = (seed * 1_103_515_245 + 12_345) & 0x7fffffff;
  return (BigInt(seed) * max) / 0x7fffffffn;
};

describe("OEV P3 bid optimizer: owner caps bind first, named refusals", () => {
  it("caps default 0: the default config and any zero cap always refuse BID_CAP_ZERO, even for a huge certain net", () => {
    assert.equal(B.planOevBid(input(opt(1_000n * ETH))).reason, "BID_CAP_ZERO");
    assert.deepEqual([B.DEFAULT_OEV_BID_CONFIG.perTxCapWei, B.DEFAULT_OEV_BID_CONFIG.dailyCapWei], [0n, 0n]);
    for (const cfg of [{ ...CFG, perTxCapWei: 0n }, { ...CFG, dailyCapWei: 0n }, { ...CFG, perTxCapWei: 0n, dailyCapWei: 0n }]) {
      const r = plan(50n * ETH, cfg);
      assert.deepEqual([r.status, r.reason, r.bidWei], ["NO_BID", "BID_CAP_ZERO", 0n]);
    }
    assert.equal(plan(50n * ETH, { ...CFG, dailyCapWei: 0n }, { flags: ["X"] }).reason, "BID_CAP_ZERO", "caps are checked before the model");
    assert.equal(B.LIVE_BROADCAST_CAPABLE, false);
  });
  it("daily cap: the bid is clamped to what is left; spent >= cap refuses DAILY_CAP_EXHAUSTED; a day of bids never exceeds the cap", () => {
    const cfg = { ...CFG, dailyCapWei: 5n * ETH };
    const r = plan(20n * ETH, { ...cfg, spentTodayWei: 4n * ETH });
    assert.deepEqual([r.status, r.bidWei, r.bound, r.expectedNetAfterBidWei], ["BID", ETH, "DAILY_CAP", 19n * ETH]);
    for (const spent of [5n * ETH, 6n * ETH]) assert.equal(plan(20n * ETH, { ...cfg, spentTodayWei: spent }).reason, "DAILY_CAP_EXHAUSTED");
    let spent = 0n;
    const bids = [];
    for (let i = 0; i < 20; i++) {
      const p = plan(ETH + rnd(9n * ETH), { ...cfg, spentTodayWei: spent });
      if (p.status !== "BID") {
        assert.equal(p.reason, "DAILY_CAP_EXHAUSTED");
        break;
      }
      bids.push(p.bidWei);
      spent += p.bidWei;
    }
    assert.equal(spent, 5n * ETH, "spent exactly the daily cap, never more");
    assert.ok(bids.length >= 1 && bids.length < 20);
  });
  it("per-tx cap binds; minNet boundary: net == minNet refuses NET_BELOW_MIN, net == minNet + 1 bids 1 wei; net - bid >= minNet always", () => {
    assert.deepEqual([plan(500n * ETH).bidWei, plan(500n * ETH).bound], [100n * ETH, "PER_TX_CAP"]);
    const m = CFG.minNetWei;
    assert.equal(plan(m).reason, "NET_BELOW_MIN");
    assert.equal(plan(m - 1n).reason, "NET_BELOW_MIN");
    assert.equal(plan(-5n).reason, "NET_BELOW_MIN");
    const edge = plan(m + 1n);
    assert.deepEqual([edge.status, edge.bidWei, edge.expectedNetAfterBidWei, edge.bound], ["BID", 1n, m, "MIN_NET"]);
    const tight = { ...CFG, minNetWei: (ETH * 95n) / 100n }; // shade 80% of 1 ETH would leave < minNet
    assert.deepEqual([plan(ETH / 2n + 1n, tight).reason, plan(ETH, tight).bidWei, plan(ETH, tight).bound], ["NET_BELOW_MIN", ETH / 20n, "MIN_NET"]);
    for (let i = 0; i < 300; i++) {
      const net = rnd(200n * ETH);
      const p = plan(net);
      if (p.status === "BID") assert.ok(p.expectedNetAfterBidWei >= m && p.bidWei <= CFG.perTxCapWei && p.bidWei > 0n && p.bidWei + p.expectedNetAfterBidWei === net);
      else assert.equal(p.reason, "NET_BELOW_MIN");
    }
  });
  it("bucket edges are exclusive upper bounds; the open last bucket takes the rest; bad tables refuse CONFIG_INVALID", () => {
    for (const [net, k] of [[1n, 0], [ETH / 10n - 1n, 0], [ETH / 10n, 1], [ETH - 1n, 1], [ETH, 2], [10n * ETH - 1n, 2], [10n * ETH, 3], [10n ** 30n, 3]]) {
      assert.equal(B.shadeBucketOf(TABLE, net), k, String(net));
    }
    assert.deepEqual([plan(ETH / 2n).bucket, plan(ETH / 2n).bidWei, plan(ETH / 2n).bidShareBps], [1, ETH * 2n / 5n, 8_000n]);
    const bad = [[], [{ upToNetWei: ETH, bidShareBps: 1n }], [{ upToNetWei: null, bidShareBps: 9_601n }], [{ upToNetWei: null, bidShareBps: 5 }],
      [{ upToNetWei: ETH, bidShareBps: 1n }, { upToNetWei: ETH, bidShareBps: 1n }, { upToNetWei: null, bidShareBps: 1n }], [{ upToNetWei: 0n, bidShareBps: 1n }, { upToNetWei: null, bidShareBps: 1n }],
      Array.from({ length: 9 }, (_, i) => ({ upToNetWei: i === 8 ? null : BigInt(i + 1), bidShareBps: 1n }))];
    for (const t of bad) assert.equal(plan(ETH, { ...CFG, shadeTable: t }).reason, "CONFIG_INVALID", JSON.stringify(t, (_k, v) => (typeof v === "bigint" ? `${v}` : v)));
    for (const c of [{ ...CFG, minNetWei: 0n }, { ...CFG, spentTodayWei: -1n }, { ...CFG, perTxCapWei: 10 }, null]) assert.equal(plan(ETH, c).reason, "CONFIG_INVALID");
  });
  it("shade is monotonic: across bucket edges (envelope) and with caps, a larger net never bids less; share is the ceiling-clamped bucket share", () => {
    // without the envelope 10 ETH - 1 wei (bucket 2, 60%) bids ~6 ETH but 10 ETH (bucket 3, 30%) only 3 ETH
    assert.equal(B.shadeWei(TABLE, 10n * ETH).shadeWei, ((10n * ETH - 1n) * 6_000n) / 10_000n, "bucket 3 keeps bucket 2's top bid");
    assert.equal(B.shadeWei(TABLE, 30n * ETH).shadeWei, 9n * ETH, "30% of 30 ETH exceeds bucket 2's top");
    const nets = [...Array.from({ length: 400 }, () => rnd(60n * ETH)), ...TABLE.slice(0, -1).flatMap((b) => [b.upToNetWei - 1n, b.upToNetWei, b.upToNetWei + 1n])].sort((a, b) => (a < b ? -1 : 1));
    for (const cfg of [{ ...CFG, perTxCapWei: 10n ** 30n, dailyCapWei: 10n ** 30n }, CFG, { ...CFG, perTxCapWei: 4n * ETH, spentTodayWei: 997n * ETH }]) {
      let prev = 0n;
      for (const n of nets) {
        const p = plan(n, cfg);
        const bid = p.status === "BID" ? p.bidWei : 0n;
        assert.ok(bid >= prev, `bid fell at net ${n}: ${bid} < ${prev}`);
        if (p.status === "BID") assert.ok(p.bidWei < n && p.bidWei * 10_000n <= n * B.BID_SHARE_CEILING_BPS, "below the net and the 96% ceiling");
        prev = bid;
      }
    }
    const lo = plan(5n * ETH, { ...CFG, shadeTable: [{ upToNetWei: null, bidShareBps: 2_000n }] });
    const hi = plan(5n * ETH, { ...CFG, shadeTable: [{ upToNetWei: null, bidShareBps: 9_600n }] });
    assert.deepEqual([lo.bidWei, hi.bidWei], [ETH, 4n * ETH + ETH * 8n / 10n], "a higher share bids more, at most 96%");
    assert.equal(plan(5n * ETH, { ...CFG, shadeTable: [{ upToNetWei: null, bidShareBps: 0n }] }).reason, "BID_ZERO");
  });
  it("never bids on an uncertain net: evaluator not OK, any confidence flag, or a malformed option", () => {
    assert.equal(plan(ETH, CFG, { evalStatus: "SIM_MODEL_MISMATCH" }).reason, "NET_UNCERTAIN");
    assert.equal(plan(ETH, CFG, { evalStatus: undefined }).reason, "NET_UNCERTAIN");
    assert.equal(plan(ETH, CFG, { flags: ["PREFILTER_TRUNCATED"] }).reason, "NET_UNCERTAIN");
    assert.equal(plan(ETH, CFG, { flags: "x" }).reason, "NET_UNCERTAIN");
    for (const o of [opt(1e18), opt(ETH, { gasUnits: 0n }), opt(ETH, { gasCostWei: -1n }), opt(ETH, { calldataKeccak: "0x12" }), opt(ETH, { kind: "OTHER" }), opt(ETH, { calldataBytes: 3 }), null]) {
      assert.equal(B.planOevBid(input(o), CFG).reason, "OPTION_INVALID");
    }
  });
  it("restack OEV rule: a bid only from a confirmed, current report and one of that evaluation's own options", () => {
    const o = opt(ETH);
    // a DEGRADED evaluation (an unreadable borrower) is not a certain net
    assert.equal(B.planOevBid(input(o, { evalStatus: "DEGRADED" }), CFG).reason, "NET_UNCERTAIN");
    // no report digest / no pin / pin at or past the window: unconfirmed
    for (const over of [{ report: null }, { report: { calldataKeccak: "0x12" } }, { pin: { number: 999n } }, { trigger: null }]) {
      assert.equal(B.planOevBid({ ...input(o), evaluation: evalOf([o], over) }, CFG).reason, "REPORT_UNCONFIRMED", Object.keys(over)[0]);
    }
    // a pin at or past the window's last block (with a head that has reached it): unconfirmed; a pin above the head: an invalid height
    const latePin = evalOf([o], { pin: { number: 1_003n, hash: H(0x919) } });
    assert.equal(B.planOevBid({ ...input(o, { headBlock: 1_003n }), evaluation: latePin }, CFG).reason, "REPORT_UNCONFIRMED");
    assert.equal(B.planOevBid({ ...input(o), evaluation: latePin }, CFG).reason, "BLOCK_HEIGHT_INVALID");
    // the caller's head at or past the bundle window: stale
    for (const headBlock of [1_003n, 1_010n]) assert.equal(B.planOevBid(input(o, { headBlock }), CFG).reason, "REPORT_STALE", String(headBlock));
    // round 3 (Codex): a height of the wrong TYPE is BLOCK_HEIGHT_INVALID wherever it is — the head, the pin's number or the
    // window's last block (a number, a string, missing); before, those read as REPORT_STALE / REPORT_UNCONFIRMED
    for (const headBlock of [undefined, null, 1_000, 122, "1000", 1_000.5, {}]) assert.equal(B.planOevBid(input(o, { headBlock }), CFG).reason, "BLOCK_HEIGHT_INVALID", `head ${String(headBlock)}`);
    for (const number of ["120", 999, undefined, null, -1n, [999n]]) {
      assert.equal(B.planOevBid({ ...input(o), evaluation: evalOf([o], { pin: { number, hash: H(0x919) } }) }, CFG).reason, "BLOCK_HEIGHT_INVALID", `pin ${String(number)}`);
    }
    for (const maxBlock of [undefined, 1_003, "1003", -1n]) {
      assert.equal(B.planOevBid({ ...input(o), evaluation: evalOf([o], { trigger: { maxBlock } }) }, CFG).reason, "BLOCK_HEIGHT_INVALID", `maxBlock ${String(maxBlock)}`);
    }
    // an option not taken from this evaluation (a copy, or another evaluation's) is refused
    assert.equal(B.planOevBid({ ...input(o), option: { ...o } }, CFG).reason, "OPTION_NOT_IN_EVALUATION");
    const p = B.planOevBid(input(o), CFG);
    assert.deepEqual([p.status, p.reportKeccak, p.pinHash, p.pinNumber, p.windowMaxBlock, p.calldataKeccak, p.calldataBytes], ["BID", H(0x4e9), H(0x919), 999n, 1_003n, H(0xc0de), 900]);
  });
  it("restack R4 / R8: no free-text field; types before patterns; never throws", () => {
    // R8: an array / object that String()s into a valid hash is not a hash
    assert.equal(B.planOevBid(input(opt(ETH, { calldataKeccak: [H(0xc0de)] })), CFG).reason, "OPTION_INVALID");
    const arrEval = evalOf([], { report: { calldataKeccak: [H(0x4e9)] } });
    assert.equal(B.planOevBid({ ...input(opt(ETH)), evaluation: arrEval }, CFG).reason, "REPORT_UNCONFIRMED");
    // R4: a status string or flags from the caller never reach the record
    for (const r of [B.planOevBid(input(opt(ETH), { evalStatus: "provider said SECRET" }), CFG), B.planOevBid(input(opt(ETH), { flags: ["SECRET-FLAG"] }), CFG)]) {
      assert.equal(r.reason, "NET_UNCERTAIN");
      assert.doesNotMatch(JSON.stringify(r, (_k, v) => (typeof v === "bigint" ? `${v}` : v)), /SECRET|detail/);
      assert.ok(!("detail" in r));
    }
    for (const r of [plan(ETH), plan(ETH / 1_000n), plan(ETH, { ...CFG, perTxCapWei: 0n })]) assert.ok(r.status === "BID" || B.OEV_BID_REASONS.has(r.reason));
    // never throws: hostile getters and garbage
    const hostile = { get status() { throw new Error("x"); } };
    assert.equal(B.planOevBid({ ...input(opt(ETH)), evaluation: hostile }, CFG).reason, "OPTIMIZER_ERROR");
    for (const x of [undefined, null, 5, "x"]) assert.equal(B.planOevBid(x, CFG).status, "NO_BID");
  });
  it("deterministic, exact BigInt, input untouched; the module is pure (no imports, no I/O, no env)", () => {
    const o = Object.freeze(opt(3n * ETH + 7n));
    const frozen = Object.freeze({ evaluation: Object.freeze(evalOf(Object.freeze([o]))), option: o, flags: Object.freeze([]), headBlock: HB });
    const a = B.planOevBid(frozen, CFG);
    assert.deepEqual(a, B.planOevBid(frozen, CFG));
    assert.deepEqual([a.bidWei, a.expectedNetAfterBidWei, a.calldataKeccak], [((3n * ETH + 7n) * 6_000n) / 10_000n, 3n * ETH + 7n - ((3n * ETH + 7n) * 6_000n) / 10_000n, H(0xc0de)]);
    const src = fs.readFileSync(path.join(HERE, "../../oev_bid_optimizer.mjs"), "utf8");
    assert.doesNotMatch(src, /^\s*import\s/m);
    assert.doesNotMatch(src, /process\.env|fetch\(|evm_live_signer|sendRaw|eth_send/);
  });
  it("composes with the P2 evaluator: every ranked option of a real evaluation gets a capped bid or a named refusal", async () => {
    const [B1, B2] = [addr(0xb1), addr(0xb2)];
    const st = oevChain({ users: { [B1]: { coll: { [WETH]: 10n * WAD }, debt: { [USDC]: 24_000n * E6 } }, [B2]: { coll: { [WETH]: 8n * WAD }, debt: { [USDC]: 19_500n * E6 } } } });
    st.profit = { [B1]: 300n * E6, [B2]: 250n * E6 };
    const nodes = [oevNode(st), oevNode(st)];
    const ev = O.createOevOpportunityEvaluator({ executors: new Map([[1, EXEC]]), settings: keeperCascadeSettings({}) });
    const trig = trigger(2_850n * E8);
    const out = await ev({ trigger: trig, forwardData: forwardOf(trig), quorum: await quorumOf(nodes), deployment: D1, borrowers: [B1, B2] });
    assert.equal(out.status, "OK");
    assert.ok(out.options.length >= 2);
    const cfg = { ...CFG, minNetWei: 1n, perTxCapWei: out.options[0].expectedNetBeforeBidWei / 4n };
    const headBlock = out.pin.number + 1n;
    for (const o of out.options) {
      const p = B.planOevBid({ evaluation: out, option: o, flags: [], headBlock }, cfg);
      assert.equal(p.status, "BID");
      assert.ok(p.bidWei <= cfg.perTxCapWei && p.expectedNetAfterBidWei >= 1n && p.calldataKeccak === o.calldataKeccak);
      assert.deepEqual([p.reportKeccak, p.pinHash], [out.report.calldataKeccak, out.pin.hash], "the bid names the report and the pin it was derived from");
    }
    assert.equal(B.planOevBid({ evaluation: out, option: out.options[0], headBlock }).reason, "BID_CAP_ZERO", "default config");
    assert.equal(B.planOevBid({ evaluation: out, option: out.options[0], headBlock: out.trigger.maxBlock }, cfg).reason, "REPORT_STALE", "the bundle window closed");
  });
});

// ---------------------------------------------------------------------------------------------------------------------
const POOL = D1.pool.toLowerCase();
const [BR1, BR2] = [addr(0xb1), addr(0xb2)];
const OWN = H(0xaaa1);
const RIVAL = H(0xbbb1);
const MINER = addr(0xfee);
const REC = Object.freeze({ chainId: 1, pool: D1.pool, borrowers: [BR1, BR2], ownTxHash: OWN, bidWei: ETH / 2n, netBeforeBidWei: 2n * ETH, block: 100n, maxBlock: 102n });
const q = (n) => `0x${BigInt(n).toString(16)}`;
const log = (tx, block, idx, user = BR1, over = {}) => ({ address: D1.pool, transactionHash: tx, blockNumber: q(block), logIndex: q(idx), removed: false, topics: [R.LIQUIDATION_CALL_TOPIC, H(1), H(2), `0x${user.slice(2).padStart(64, "0")}`], ...over });
const frame = (to, value, calls = [], over = {}) => ({ type: "CALL", from: addr(1), to, value: q(value), calls, ...over });

function chain(over = {}) {
  return {
    head: 110n, own: null, logs: [],
    receipts: { [RIVAL]: { transactionHash: RIVAL, from: addr(0xbad), to: addr(0xbee), status: "0x1", blockNumber: q(101), gasUsed: q(300_000), effectiveGasPrice: q(12n * GWEI) } },
    blocks: { 101: { number: q(101), miner: MINER, baseFeePerGas: q(10n * GWEI) } },
    trace: frame(addr(0xbee), 0, [frame(MINER, ETH / 2n), frame(addr(0x77), 3, [frame(MINER, 9n * ETH)], { error: "execution reverted" })]),
    ...over,
  };
}
function node(c, { name = "n", failOn = null } = {}) {
  const calls = [];
  return {
    provider: name, calls,
    call: async (m, params) => {
      calls.push(m);
      // "provider down" as the real transport reports it: a typed network no-answer (an untyped error is an ANSWER)
      if (failOn === m || failOn === "*") throw new RpcNoAnswerError(`${name} down`, "NETWORK");
      if (m === "eth_blockNumber") return q(c.head);
      if (m === "eth_getTransactionReceipt") return params[0] === OWN ? c.own : (c.receipts[params[0]] ?? null);
      if (m === "eth_getLogs") {
        const f = params[0];
        assert.deepEqual([f.address, f.fromBlock, f.toBlock, f.topics[0], f.topics[3].length], [POOL, q(REC.block), q(REC.maxBlock), R.LIQUIDATION_CALL_TOPIC, 2]);
        return c.logs;
      }
      if (m === "eth_getBlockByNumber") return c.blocks[Number(BigInt(params[0]))] ?? null;
      if (m === "debug_traceTransaction") {
        if (c.trace === "unsupported") throw new Error("method not found");
        return c.trace;
      }
      throw new Error(`unexpected ${m}`);
    },
  };
}
const recon = (cs, opts = {}) => R.reconcileOevResult({ record: REC, providers: cs.map((c, i) => (c.call ? c : node(c, { name: `p${i}` }))), ...opts });
const ownRc = (block = 101, status = "0x1") => ({ transactionHash: OWN, status, blockNumber: q(block) });

describe("OEV P3 result reconciler: >= 2 providers, WON / LOST / NOT_LANDED / UNKNOWN", () => {
  it("WON: our tx landed in the window, succeeded and liquidated a record borrower", async () => {
    const c = chain({ own: ownRc(), logs: [log(OWN, 101, 4)] });
    const r = await recon([c, c]);
    assert.deepEqual([r.status, r.bidPaidWei, r.blockNumber, r.liveBroadcastCapable], ["WON", ETH / 2n, 101n, false]);
  });
  it("LOST: the first rival liquidation wins; bid = priority fee x gasUsed + coinbase transfer (reverted frames excluded)", async () => {
    const c = chain({ logs: [log(RIVAL, 101, 7, BR2), log(H(0xccc), 102, 1)] });
    const nodes = [node(c, { name: "a" }), node(c, { name: "b" })];
    const r = await recon(nodes);
    assert.equal(r.status, "LOST");
    assert.deepEqual(r.winner, { txHash: RIVAL, from: addr(0xbad), to: addr(0xbee), blockNumber: 101n });
    assert.deepEqual([r.priorityFeeWei, r.coinbaseTransferWei, r.winningBidWei], [2n * GWEI * 300_000n, ETH / 2n, ETH / 2n + 600_000n * GWEI]);
    for (const n of nodes) assert.ok(n.calls.every((m) => R.RECON_METHODS.has(m)), "only allowlisted reads reach a provider");
  });
  it("LOST without a usable trace: winningBidWei is null (unsupported everywhere, or traces disagree); one tracer suffices", async () => {
    const c = chain({ logs: [log(RIVAL, 101, 7)] });
    const none = await recon([{ ...c, trace: "unsupported" }, { ...c, trace: "unsupported" }]);
    assert.deepEqual([none.status, none.coinbaseTransferWei, none.winningBidWei, none.priorityFeeWei], ["LOST", null, null, 600_000n * GWEI]);
    const one = await recon([c, { ...c, trace: "unsupported" }]);
    assert.equal(one.winningBidWei, ETH / 2n + 600_000n * GWEI);
    const split = await recon([c, { ...c, trace: frame(MINER, ETH) }]);
    assert.deepEqual([split.status, split.winningBidWei], ["LOST", null]);
  });
  it("NOT_LANDED: window closed with neither our tx nor any liquidation of the record borrowers (removed logs ignored)", async () => {
    const c = chain({ logs: [log(RIVAL, 101, 7, BR1, { removed: true })] });
    assert.equal((await recon([c, c])).status, "NOT_LANDED");
    assert.equal((await recon([chain(), chain()])).status, "NOT_LANDED");
  });
  it("UNKNOWN: provider disagreement on logs, receipts or the rival's fee; too few providers; window open", async () => {
    const c = chain({ logs: [log(RIVAL, 101, 7)] });
    assert.deepEqual([(await recon([c, { ...c, logs: [] }])).reason], ["PROVIDER_DISAGREEMENT"]);
    assert.equal((await recon([chain({ own: ownRc(), logs: [log(OWN, 101, 4)] }), chain({ logs: [log(OWN, 101, 4)] })])).reason, "PROVIDER_DISAGREEMENT");
    const fee = { ...c, receipts: { [RIVAL]: { ...c.receipts[RIVAL], effectiveGasPrice: q(13n * GWEI) } } };
    assert.equal((await recon([c, fee])).reason, "PROVIDER_DISAGREEMENT");
    const r3 = await recon([c, c, fee]);
    assert.equal(r3.reason, "PROVIDER_DISAGREEMENT", "any dissent among the answering providers");
    assert.deepEqual([(await recon([c])).reason, (await recon([c])).providersAnswered], ["RECON_QUORUM_UNMET", 1]);
    assert.equal((await recon([node(c, { name: "a" }), node(c, { name: "b", failOn: "eth_getLogs" })])).reason, "RECON_QUORUM_UNMET");
    assert.equal((await recon([node(c, { name: "a" }), node(c, { name: "b", failOn: "eth_getLogs" }), node(c, { name: "c" })])).status, "LOST", "2 of 3 agreeing suffice when the third gives no answer");
    assert.equal((await recon([c, { ...c, head: 104n }])).reason, "WINDOW_OPEN", "maxBlock 102 + 3 confirmations");
    assert.equal((await recon([{ ...c, head: 105n }, { ...c, head: 105n }])).status, "LOST");
    assert.equal((await recon([{ ...c, head: 105n }, { ...c, head: 105n }], { confirmations: 4n })).reason, "WINDOW_OPEN");
    assert.equal((await recon([chain({ head: "zz" }), chain()])).reason, "PROVIDER_DISAGREEMENT", "a malformed answer is an answer");
  });
  it("one answer rule: an error ANSWER from any provider is a disagreement; only a transport no-answer is absent; one identity counts once", async () => {
    const c = chain({ logs: [log(RIVAL, 101, 7)] });
    const answering = (name, error, on = "eth_getLogs") => ({ ...node(c, { name }), call: async (m, p) => { if (m === on) throw error; return node(c, { name }).call(m, p); } });
    // two providers agree (LOST); a third returns a well-formed JSON-RPC error on one of the reads: before, it was dropped
    for (const httpStatus of [200, 400, 429, 503]) {
      const err = new RpcAnswerError("internal error", -32603, undefined, { rpcError: { code: -32603, message: "internal error" }, httpStatus });
      for (const on of ["eth_blockNumber", "eth_getLogs", "eth_getTransactionReceipt"]) {
        const r = await recon([node(c, { name: "a" }), node(c, { name: "b" }), answering("c", err, on)]);
        assert.deepEqual([r.status, r.reason, r.errorAnswers], ["UNKNOWN", "PROVIDER_DISAGREEMENT", 1], `HTTP ${httpStatus} on ${on}`);
      }
    }
    // the same third provider giving NO answer (network / timeout / rate limited) is simply absent
    for (const reason of ["NETWORK", "TIMEOUT", "RATE_LIMITED", "HTTP_503"]) {
      const r = await recon([node(c, { name: "a" }), node(c, { name: "b" }), answering("c", new RpcNoAnswerError("x", reason))]);
      assert.equal(r.status, "LOST", reason);
    }
    // an untyped error is an answer too (nothing is assumed to be a transport fault)
    assert.equal((await recon([node(c, { name: "a" }), node(c, { name: "b" }), answering("c", new Error("boom"))])).reason, "PROVIDER_DISAGREEMENT");
    // identity: two clients of ONE provider are one view; a blank identity never counts
    const same = await recon([node(c, { name: "rpc.alpha-provider.com" }), node(c, { name: "https://eu.alpha-provider.com/v2/key" })]);
    assert.deepEqual([same.reason, same.providersAnswered], ["RECON_QUORUM_UNMET", 1]);
    const blank = await recon([node(c, { name: "a" }), node(c, { name: "  " })]);
    assert.deepEqual([blank.reason, blank.providersAnswered, blank.unidentified], ["RECON_QUORUM_UNMET", 1, 1]);
    assert.equal((await recon([node(c, { name: "rpc.alpha-provider.com" }), node(c, { name: "rpc.beta-provider.net" })])).status, "LOST");
    // model: random outcomes for 2-3 providers against an independent statement of the rule
    let seed = 0x851;
    const rnd = (n) => { seed = (Math.imul(seed, 1103515245) + 12345) >>> 0; return seed % n; };
    const other = { ...c, logs: [] };
    for (let i = 0; i < 300; i++) {
      const kinds = Array.from({ length: 2 + rnd(2) }, () => ["A", "A", "B", "ERR", "NONE"][rnd(5)]);
      const nodes = kinds.map((k, j) => (k === "A" ? node(c, { name: `p${j}` }) : k === "B" ? node(other, { name: `p${j}` })
        : answering(`p${j}`, k === "ERR" ? new RpcAnswerError("e", -32000, undefined, { rpcError: { code: -32000, message: "e" }, httpStatus: 500 }) : new RpcNoAnswerError("x", "NETWORK"))));
      const r = await recon(nodes);
      const views = kinds.filter((k) => k === "A" || k === "B");
      const want = kinds.includes("ERR") ? "PROVIDER_DISAGREEMENT" : views.length < 2 ? "RECON_QUORUM_UNMET" : new Set(views).size > 1 ? "PROVIDER_DISAGREEMENT" : null;
      assert.equal(r.reason ?? null, want, `case ${i}: ${kinds.join(",")}`);
      if (want === null) assert.equal(r.status, views[0] === "A" ? "LOST" : "NOT_LANDED", `case ${i}`);
    }
  });
  it("UNKNOWN: our tx reverted, outside the window, or landed without liquidating; record invalid", async () => {
    assert.equal((await recon([chain({ own: ownRc(101, "0x0") }), chain({ own: ownRc(101, "0x0") })])).reason, "OWN_TX_REVERTED");
    assert.equal((await recon([chain({ own: ownRc(103) }), chain({ own: ownRc(103) })])).reason, "OWN_TX_OUTSIDE_WINDOW");
    const noLiq = chain({ own: ownRc(), logs: [log(RIVAL, 101, 2)] });
    assert.equal((await recon([noLiq, noLiq])).reason, "OWN_TX_NO_LIQUIDATION");
    for (const bad of [{ borrowers: [] }, { block: 103n }, { ownTxHash: "0x12" }, { bidWei: 1 }, { pool: "nope" }]) {
      const r = await R.reconcileOevResult({ record: { ...REC, ...bad }, providers: [node(chain()), node(chain())] });
      assert.deepEqual([r.status, r.reason], ["UNKNOWN", "RECORD_INVALID"]);
    }
  });
  it("refuses any method outside the read allowlist before a request", async () => {
    assert.ok(!R.RECON_METHODS.has("eth_sendRawTransaction") && !R.RECON_METHODS.has("eth_sendBundle"));
    const src = fs.readFileSync(path.join(HERE, "../../oev_result_reconciler.mjs"), "utf8");
    assert.doesNotMatch(src, /evm_live_signer|keeper_runner|process\.env|eth_send/);
  });
  it("restack R8: provider values are type-checked before any pattern (an array that String()s into the pool / a hash is malformed)", async () => {
    // a log whose address is [pool]: String([pool]) === pool, but it is not an address -> a malformed ANSWER, never a view
    const arr = chain({ logs: [log(RIVAL, 101, 7, BR2, { address: [D1.pool] })] });
    const r1 = await recon([arr, arr]);
    assert.deepEqual([r1.status, r1.reason, r1.errorAnswers], ["UNKNOWN", "PROVIDER_DISAGREEMENT", 2]);
    const txArr = chain({ logs: [log([RIVAL], 101, 7, BR2)] });
    assert.equal((await recon([txArr, txArr])).reason, "PROVIDER_DISAGREEMENT");
    const qty = chain({ head: 110, logs: [] }); // eth_blockNumber as a JSON number, not a hex quantity
    const numHead = { ...node(qty), call: async (m, p) => (m === "eth_blockNumber" ? 110 : node(qty).call(m, p)) };
    assert.equal((await recon([numHead, numHead])).reason, "PROVIDER_DISAGREEMENT");
    // a winner whose `from` is an object, or a block whose miner is not an address: malformed, never String()-ed
    const badFrom = chain({ logs: [log(RIVAL, 101, 7, BR2)] });
    badFrom.receipts[RIVAL] = { ...badFrom.receipts[RIVAL], from: { toString: () => addr(0xbad) } };
    assert.equal((await recon([badFrom, badFrom])).reason, "PROVIDER_DISAGREEMENT");
    const badMiner = chain({ logs: [log(RIVAL, 101, 7, BR2)], blocks: { 101: { number: q(101), miner: 5, baseFeePerGas: q(10n * GWEI) } } });
    assert.equal((await recon([badMiner, badMiner])).reason, "PROVIDER_DISAGREEMENT");
  });
  it("restack R4: the result holds validated hashes / addresses and closed codes only; nothing throws out", async () => {
    const r = await recon([chain({ logs: [log(RIVAL, 101, 7, BR2)] }), chain({ logs: [log(RIVAL, 101, 7, BR2)] })]);
    assert.equal(r.status, "LOST");
    assert.match(r.winner.txHash, /^0x[0-9a-f]{64}$/);
    assert.match(r.winner.from, /^0x[0-9a-f]{40}$/);
    // an invalid record never echoes its own (unvalidated) fields
    const bad = await R.reconcileOevResult({ record: { ...REC, ownTxHash: "provider said SECRET" }, providers: [node(chain()), node(chain())] });
    assert.deepEqual([bad.status, bad.reason, bad.record], ["UNKNOWN", "RECORD_INVALID", null]);
    // hostile input resolves to UNKNOWN
    const hostile = { get record() { throw new Error("x"); } };
    assert.deepEqual([(await R.reconcileOevResult(hostile)).reason, (await R.reconcileOevResult(null)).reason, (await R.reconcileOevResult({ record: REC, providers: "x" })).reason], ["RECON_ERROR", "RECORD_INVALID", "RECORD_INVALID"]);
    assert.throws(() => C.parseCensusCsv(["venue,gross_usd,paid_usd"]), /CSV_INVALID/);
  });
});

describe("OEV P3 rolling winning-bid table + offline shade proposal (never applied)", () => {
  it("observations: WON -> our bid, LOST with a derived bid -> the winner's, else none; the table is bounded per bucket and immutable", () => {
    assert.deepEqual(R.observationFromResult(REC, { status: "WON" }), { netBeforeBidWei: 2n * ETH, winningBidWei: ETH / 2n, won: true });
    assert.deepEqual(R.observationFromResult(REC, { status: "LOST", winningBidWei: 3n * ETH }), { netBeforeBidWei: 2n * ETH, winningBidWei: 3n * ETH, won: false });
    for (const r of [{ status: "LOST", winningBidWei: null }, { status: "UNKNOWN" }, { status: "NOT_LANDED" }, null]) assert.equal(R.observationFromResult(REC, r), null);
    let t = null;
    for (let i = 1; i <= 50; i++) t = R.updateWinningBidTable(t, { netBeforeBidWei: 2n * ETH, winningBidWei: (BigInt(i) * ETH) / 50n, won: false }, { shadeTable: TABLE, maxPerBucket: 8 });
    const before = t;
    t = R.updateWinningBidTable(t, { netBeforeBidWei: ETH / 20n, winningBidWei: ETH / 40n, won: true }, { shadeTable: TABLE, maxPerBucket: 8 });
    assert.deepEqual(t.rows.map((r) => r.length), [1, 0, 8, 0]);
    assert.deepEqual(t.rows[2].map((x) => x.shareBps), [43n, 44n, 45n, 46n, 47n, 48n, 49n, 50n].map((i) => i * 100n), "newest 8 kept, oldest dropped");
    assert.deepEqual(t.rows[0], [{ shareBps: 5_000n, won: true }]);
    assert.deepEqual(before.rows.map((r) => r.length), [0, 0, 8, 0], "the previous table is not mutated");
    assert.ok(Object.isFrozen(t) && Object.isFrozen(t.rows) && Object.isFrozen(t.rows[2]));
    assert.throws(() => t.rows[2].push({}));
    assert.deepEqual(R.updateWinningBidTable(t, { netBeforeBidWei: 0n, winningBidWei: 1n }, { shadeTable: TABLE }).rows, t.rows, "unusable observation ignored");
    for (const o of [{ shadeTable: [] }, { shadeTable: TABLE, maxPerBucket: 0 }, { shadeTable: TABLE, maxPerBucket: 5_000 }]) assert.throws(() => R.updateWinningBidTable(t, null, o), { code: "TABLE_CONFIG_INVALID" });
  });
  it("calibration: census anchors -> a valid, ceiling-clamped proposal; empty buckets propose 0; output never carries caps", () => {
    const svr = C.proposeShadeTable({ samples: C.samplesFromUsdRows(C.CENSUS_ANCHORS, "svr-eth"), ethUsd: 3_000 }).shadeTable;
    assert.deepEqual(svr.map((b) => [b.bidShareBps, b.observations]), [[0n, 0], [0n, 0], [0n, 0], [4_832n, 3]], "median of 9% / 48% / 68% Ethereum coinbase shares");
    assert.equal(svr[1].upToNetWei, 5n * ETH, "$15k at $3,000 = 5 ETH");
    assert.equal(B.validateShadeTable(svr), null);
    const atom = C.proposeShadeTable({ samples: C.samplesFromUsdRows(C.CENSUS_ANCHORS, "atom"), ethUsd: 3_000, quantile: 0 }).shadeTable;
    assert.deepEqual(atom.map((b) => b.bidShareBps), [9_400n, 8_500n, 0n, 5_800n]);
    const clamp = C.proposeShadeTable({ samples: [{ bucket: 0, shareBps: 12_000n }], ethUsd: 3_000 }).shadeTable;
    assert.equal(clamp[0].bidShareBps, B.BID_SHARE_CEILING_BPS);
    assert.deepEqual([C.proposeShadeTable({ samples: [], ethUsd: Number.NaN }).status, C.proposeShadeTable({ samples: [], ethUsd: Number.NaN }).reason], ["REFUSED", "CALIBRATION_ARGS_INVALID"]);
    // the reconciler's rolling rows are samples too
    const t = R.updateWinningBidTable(null, { netBeforeBidWei: 2n * ETH, winningBidWei: ETH, won: false }, { shadeTable: svr });
    const fromRows = C.proposeShadeTable({ samples: t.rows.flatMap((r, k) => r.map((x) => ({ bucket: k, shareBps: x.shareBps }))), ethUsd: 3_000 }).shadeTable;
    assert.deepEqual(fromRows.map((b) => b.bidShareBps), [0n, 5_000n, 0n, 0n], "2 ETH at $3,000 sits in the $1-15k bucket");
    const p = B.planOevBid(input(opt(50n * ETH)), { ...CFG, shadeTable: svr });
    assert.deepEqual([p.status, p.bidWei], ["BID", (50n * ETH * 4_832n) / 10_000n]);
  });
  it("CLI: offline, prints PROPOSAL_ONLY_NOT_APPLIED (no caps), reads an optional CSV by basename only; refuses without --eth-usd", () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "oev-p3-"));
    const csv = path.join(dir, "census.csv");
    fs.writeFileSync(csv, "venue,gross_usd,paid_usd\nsvr-eth,500,450\nsvr-eth,12000,9000\nbad,row\n");
    assert.equal(C.parseCensusCsv(fs.readFileSync(csv, "utf8")).length, 2);
    const cli = path.join(HERE, "../../oev_shade_calibration.mjs");
    const r = spawnSync(process.execPath, [cli, "--eth-usd", "3000", "--csv", csv], { encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);
    const j = JSON.parse(r.stdout);
    assert.deepEqual([j.status, j.csv, j.shadeTable.map((b) => b.bidShareBps)], ["PROPOSAL_ONLY_NOT_APPLIED", "census.csv", ["9000", "7500", "0", "4832"]]);
    assert.doesNotMatch(r.stdout, /perTxCap|dailyCap|spentToday|[A-Za-z]:\\\\|oev-p3-/);
    assert.notEqual(spawnSync(process.execPath, [cli], { encoding: "utf8" }).status, 0);
    fs.rmSync(dir, { recursive: true, force: true });
  });
});

// ---------------------------------------------------------------------------------------------------------------------
// Round 2 (Codex REQUEST_CHANGES at 95b2dce1): one regression per blocker; each fails on 95b2dce1.
const tick = async (n) => { for (let i = 0; i < n; i++) await Promise.resolve(); };
const readKey = (m, p) => (m === "eth_getTransactionReceipt" ? (p[0] === OWN ? "own" : "rc") : { eth_blockNumber: "head", eth_getLogs: "logs", eth_getBlockByNumber: "blk", debug_traceTransaction: "trace" }[m]);
/** A provider over chain `c` whose reads named in `over` ({ own: { delay, throw | value } }) are scripted. */
const scripted = (c, name, over = {}) => {
  const base = node(c, { name });
  return { provider: name, calls: base.calls, call: async (m, p) => {
    const o = over[readKey(m, p)];
    if (o === undefined) return base.call(m, p);
    base.calls.push(m);
    await tick(o.delay ?? 0);
    if (o.throw) throw o.throw;
    return o.value;
  } };
};
const rpcErr = (httpStatus) => new RpcAnswerError("internal error", -32603, undefined, { rpcError: { code: -32603, message: "internal error" }, httpStatus });
const userTopic = (a) => `0x${a.slice(2).padStart(64, "0")}`;
const lostChain = () => chain({ logs: [log(RIVAL, 101, 7)] });
const disagreeing = (r, codes) => assert.deepEqual([r.status, r.reason, r.answerErrors], ["UNKNOWN", "PROVIDER_DISAGREEMENT", codes]);

describe("OEV P3 round 2: provider replies, quorum vs veto, evidence, traces", () => {
  it("blocker 1: a transport no-answer never masks a sibling answer of the same provider (Codex fixtures)", async () => {
    const c = lostChain();
    // own receipt TIMEOUT first, then the logs read answers a JSON-RPC error at HTTP 429 / a malformed (non-array) reply
    const err429 = scripted(c, "c", { own: { throw: new RpcNoAnswerError("t", "TIMEOUT") }, logs: { delay: 3, throw: rpcErr(429) } });
    disagreeing(await recon([node(c, { name: "a" }), node(c, { name: "b" }), err429]), ["RPC_ERROR_ANSWER"]);
    const bad = scripted(c, "c", { own: { throw: new RpcNoAnswerError("t", "TIMEOUT") }, logs: { delay: 3, value: { result: [] } } });
    disagreeing(await recon([node(c, { name: "a" }), node(c, { name: "b" }), bad]), ["RPC_MALFORMED"]);
    // same on the rival step: block read malformed while the receipt read times out
    const rival = scripted(c, "c", { rc: { throw: new RpcNoAnswerError("t", "NETWORK") }, blk: { delay: 2, value: 7 } });
    disagreeing(await recon([node(c, { name: "a" }), node(c, { name: "b" }), rival]), ["RPC_MALFORMED"]);
    // only no-answers: absent, never partially used
    const absent = scripted(c, "c", { own: { throw: new RpcNoAnswerError("t", "TIMEOUT") }, logs: { delay: 3, throw: new RpcNoAnswerError("t", "RATE_LIMITED") } });
    assert.equal((await recon([node(c, { name: "a" }), node(c, { name: "b" }), absent])).status, "LOST");
    // the pure decision
    const [OK, NA, ER] = [{ kind: "OK" }, { kind: "NO_ANSWER" }, { kind: "ANSWER_ERROR", code: "LOG_TOPIC_MISMATCH" }];
    assert.deepEqual([R.classifyProviderReplies([OK, OK]), R.classifyProviderReplies([NA, OK]), R.classifyProviderReplies([NA, ER]), R.classifyProviderReplies([ER, NA])],
      [{ kind: "OK" }, { kind: "ABSENT" }, { kind: "ANSWER_ERROR", code: "LOG_TOPIC_MISMATCH" }, { kind: "ANSWER_ERROR", code: "LOG_TOPIC_MISMATCH" }]);
    assert.deepEqual([R.classifyProviderReplies([OK, { kind: "X" }]).kind, R.classifyProviderReplies([{ kind: "ANSWER_ERROR", code: "free text" }]).code, R.classifyProviderReplies(null).kind], ["ANSWER_ERROR", "RPC_MALFORMED", "ABSENT"]);
  });
  it("blocker 1 model: random per-read outcomes and settle orders for 2-3 providers vs an independent statement of the rule", async () => {
    const c = lostChain();
    const BAD = { head: "zz", own: "receipt", logs: {}, rc: "x", blk: 7 };
    const STEPS = [["head"], ["own", "logs"], ["rc", "blk"]];
    let s = 0x8512;
    const rnd = (n) => { s = (Math.imul(s, 1103515245) + 12345) >>> 0; return (s >>> 8) % n; };
    for (let i = 0; i < 400; i++) {
      const plans = Array.from({ length: 2 + rnd(2) }, () => Object.fromEntries(STEPS.flat().map((k) => [k, ["OK", "OK", "OK", "OK", "BAD", "ERR", "NONE"][rnd(7)]])));
      const nodes = plans.map((pl, j) => scripted(c, `p${j}`, Object.fromEntries(Object.entries(pl).filter(([, o]) => o !== "OK").map(([k, o]) => [k,
        { delay: rnd(4), ...(o === "BAD" ? { value: BAD[k] } : { throw: o === "ERR" ? rpcErr([200, 429, 503][rnd(3)]) : new RpcNoAnswerError("x", ["TIMEOUT", "NETWORK", "HTTP_502"][rnd(3)]) }) }]))));
      // independent rule: per step, an error / malformed reply -> ANSWERED-with-error; else a no-answer -> ABSENT (stop)
      const fate = plans.map((pl) => {
        for (const step of STEPS) {
          if (step.some((k) => pl[k] === "BAD" || pl[k] === "ERR")) return "ERR";
          if (step.some((k) => pl[k] === "NONE")) return "ABSENT";
        }
        return "VIEW";
      });
      const r = await recon(nodes);
      const want = fate.includes("ERR") ? "PROVIDER_DISAGREEMENT" : fate.filter((f) => f === "VIEW").length < 2 ? "RECON_QUORUM_UNMET" : null;
      assert.equal(r.reason ?? null, want, `case ${i}: ${JSON.stringify(plans)}`);
      if (want === null) assert.equal(r.status, "LOST");
    }
  });
  it("blocker 2: every answer vetoes, only identified views make quorum (Codex fixture: blank-tag empty view vs two LOST)", async () => {
    const c = lostChain();
    const r = await recon([node(c, { name: "a" }), node(c, { name: "b" }), node(chain(), { name: "  " })]);
    assert.deepEqual([r.status, r.reason], ["UNKNOWN", "PROVIDER_DISAGREEMENT"]);
    // a duplicate tag of an identified provider with a conflicting view vetoes too
    const dup = await recon([node(c, { name: "rpc.alpha-provider.com" }), node(c, { name: "rpc.beta-provider.net" }), node(chain(), { name: "https://eu.alpha-provider.com/v2/key" })]);
    assert.equal(dup.reason, "PROVIDER_DISAGREEMENT");
    // an agreeing blank / duplicate tag neither vetoes nor makes quorum
    assert.equal((await recon([node(c, { name: "a" }), node(c, { name: "b" }), node(c, { name: "" })])).status, "LOST");
    assert.equal((await recon([node(c, { name: "a" }), node(c, { name: "" }), node(c, { name: " " })])).reason, "RECON_QUORUM_UNMET");
    // a blank tag that is absent is simply absent
    assert.equal((await recon([node(c, { name: "a" }), node(c, { name: "b" }), node(chain(), { name: "", failOn: "*" })])).status, "LOST");
  });
  it("blocker 3: logs are checked against the request and receipts against their logs (Codex's five fixtures + more) -> never WON / LOST", async () => {
    const rv = lostChain().receipts[RIVAL];
    const cases = [
      ["LOG_TOPIC_MISMATCH", chain({ own: ownRc(), logs: [log(OWN, 101, 4, BR1, { topics: [H(0xdead), H(1), H(2), userTopic(BR1)] })] })],
      ["LOG_BORROWER_MISMATCH", chain({ own: ownRc(), logs: [log(OWN, 101, 4, addr(0xb9))] })],
      ["LOG_RECEIPT_MISMATCH", chain({ own: ownRc(102), logs: [log(OWN, 101, 4)] })], // our receipt one block after our log
      ["LOG_OUTSIDE_WINDOW", chain({ logs: [log(RIVAL, 103, 7)], receipts: { [RIVAL]: { ...rv, blockNumber: q(103) } }, blocks: { 103: { number: q(103), miner: MINER, baseFeePerGas: q(10n * GWEI) } } })],
      ["RECEIPT_REVERTED_WITH_LOG", chain({ logs: [log(RIVAL, 101, 7)], receipts: { [RIVAL]: { ...rv, status: "0x0" } } })],
      ["LOG_RECEIPT_MISMATCH", chain({ logs: [log(RIVAL, 101, 7)], receipts: { [RIVAL]: { ...rv, blockNumber: q(102) } }, blocks: { 101: { number: q(101), miner: MINER, baseFeePerGas: q(10n * GWEI) }, 102: { number: q(102), miner: MINER, baseFeePerGas: q(10n * GWEI) } } })],
      ["LOG_RECEIPT_MISMATCH", chain({ own: { ...ownRc(), blockHash: H(2) }, logs: [log(OWN, 101, 4, BR1, { blockHash: H(1) })] })],
      ["LOG_RECEIPT_MISMATCH", chain({ logs: [log(RIVAL, 101, 7, BR1, { blockHash: H(1) })], blocks: { 101: { number: q(101), hash: H(3), miner: MINER, baseFeePerGas: q(10n * GWEI) } } })],
      ["RECEIPT_REVERTED_WITH_LOG", chain({ own: ownRc(101, "0x0"), logs: [log(OWN, 101, 4)] })],
      ["LOG_ADDRESS_MISMATCH", chain({ own: ownRc(), logs: [log(OWN, 101, 4), log(RIVAL, 101, 5, BR1, { address: addr(0x99) })] })],
      ["LOG_TOPIC_MISMATCH", chain({ own: ownRc(), logs: [log(OWN, 101, 4, BR1, { topics: [R.LIQUIDATION_CALL_TOPIC, H(1), H(2)] })] })],
      ["RPC_MALFORMED", chain({ own: { ...ownRc(), transactionHash: RIVAL }, logs: [] })], // a receipt for another tx
    ];
    for (const [code, c] of cases) {
      const r = await recon([c, c]);
      disagreeing(r, [code]);
      assert.equal(r.errorAnswers, 2, code);
    }
    // consistent hashes everywhere: still WON / LOST
    const wonC = chain({ own: { ...ownRc(), blockHash: H(7) }, logs: [log(OWN, 101, 4, BR1, { blockHash: H(7) })] });
    assert.equal((await recon([wonC, wonC])).status, "WON");
    const lostC = chain({ logs: [log(RIVAL, 101, 7, BR1, { blockHash: H(7) })], blocks: { 101: { number: q(101), hash: H(7), miner: MINER, baseFeePerGas: q(10n * GWEI) } } });
    lostC.receipts[RIVAL] = { ...lostC.receipts[RIVAL], blockHash: H(7) };
    assert.equal((await recon([lostC, lostC])).status, "LOST");
    // the pure validator on parsed values
    const pl = (tx, block, over = {}) => ({ address: POOL, topics: [R.LIQUIDATION_CALL_TOPIC, H(1), H(2), userTopic(BR1)], txHash: tx, blockNumber: block, blockHash: null, logIndex: 1n, removed: false, ...over });
    const rec = { ...REC, pool: POOL };
    assert.equal(R.evidenceViolation(rec, { logs: [pl(RIVAL, 101n)] }), null);
    assert.equal(R.evidenceViolation(rec, { logs: [pl(RIVAL, 99n)] }), "LOG_OUTSIDE_WINDOW");
    assert.equal(R.evidenceViolation(rec, { logs: [pl(RIVAL, 101n)], rival: { txHash: RIVAL, blockNumber: 101n, blockHash: null, status: 0n } }), "RECEIPT_REVERTED_WITH_LOG");
    assert.equal(R.evidenceViolation(rec, { logs: [pl(RIVAL, 101n)], rivalBlock: { number: 100n, hash: null } }), "LOG_RECEIPT_MISMATCH");
    assert.equal(R.evidenceViolation(rec, { logs: null }), "RPC_MALFORMED", "never throws");
  });
  it("round 3 (Codex): providers whose evidence names different blocks or different borrowers do not agree", async () => {
    // each provider is internally consistent (log, receipt and block share ONE hash), but the two providers' hashes differ
    const lostAt = (hash, user = BR1) => {
      const c = chain({ logs: [log(RIVAL, 101, 7, user, { blockHash: hash })], blocks: { 101: { number: q(101), hash, miner: MINER, baseFeePerGas: q(10n * GWEI) } } });
      c.receipts[RIVAL] = { ...c.receipts[RIVAL], blockHash: hash };
      return c;
    };
    const split = await recon([lostAt(H(7)), lostAt(H(8))]);
    assert.deepEqual([split.status, split.reason], ["UNKNOWN", "PROVIDER_DISAGREEMENT"], "different block hashes across providers");
    assert.equal((await recon([lostAt(H(7)), lostAt(H(7))])).status, "LOST", "the same hash: agreed");
    // the same tx and log position, but a different record borrower in the log
    const other = await recon([lostAt(H(7), BR1), lostAt(H(7), BR2)]);
    assert.deepEqual([other.status, other.reason], ["UNKNOWN", "PROVIDER_DISAGREEMENT"], "different indexed borrowers across providers");
    // our own receipt's block hash differs across providers
    const wonAt = (hash) => chain({ own: { ...ownRc(), blockHash: hash }, logs: [log(OWN, 101, 4, BR1, { blockHash: hash })] });
    assert.deepEqual([(await recon([wonAt(H(7)), wonAt(H(8))])).reason, (await recon([wonAt(H(7)), wonAt(H(7))])).status], ["PROVIDER_DISAGREEMENT", "WON"]);
    // a provider that returns no block hash at all is not a conflict with one that does (the fields are optional)
    assert.equal((await recon([lostAt(H(7)), chain({ logs: [log(RIVAL, 101, 7)] })])).status, "LOST");
    // three providers, two different hashes and one silent on hashes: still a disagreement (every pair is compared)
    assert.equal((await recon([lostAt(H(7)), chain({ logs: [log(RIVAL, 101, 7)] }), lostAt(H(8))])).reason, "PROVIDER_DISAGREEMENT");
    // the pure comparison
    const v = (hashes, borrower = BR1) => ({ view: { final: true, own: null, liquidations: [{ txHash: RIVAL, blockNumber: 101n, logIndex: 7n, borrower }], winner: null }, hashes });
    assert.deepEqual([R.viewsAgree(v([null, H(7)]), v([null, H(7)])), R.viewsAgree(v([null, H(7)]), v([null, H(8)])), R.viewsAgree(v([null, H(7)]), v([null, null])), R.viewsAgree(v([null, H(7)]), v([null, H(7)], BR2)), R.viewsAgree(v([null, H(7)]), v([null]))],
      [true, false, true, false, false]);
  });
  it("round 3 (Codex): sparse arrays and falsy entries cannot slip past validation", () => {
    // the exported reply rule: a falsy or missing reply is a malformed answer, never OK
    for (const bad of [[false], [null], [0], [undefined], Array(1), [{ kind: "OK", value: 1 }, false], [{ kind: "OK" }, , { kind: "OK" }]]) { // eslint-disable-line no-sparse-arrays
      assert.deepEqual(R.classifyProviderReplies(bad), { kind: "ANSWER_ERROR", code: "RPC_MALFORMED" }, JSON.stringify(bad));
    }
    assert.deepEqual(R.classifyProviderReplies([{ kind: "OK", value: 1 }]), { kind: "OK" });
    // the rolling table: a row with a hole is a malformed row -> replaced by an empty row (Codex: it was kept as length 2)
    const cfg = { shadeTable: B.DEFAULT_OEV_BID_CONFIG.shadeTable, maxPerBucket: 2 };
    const sparse = [{ shareBps: 5n, won: true }];
    sparse.length = 2; // one valid observation followed by an empty slot
    const n = cfg.shadeTable.length;
    const out = R.updateWinningBidTable({ rows: [sparse, ...Array.from({ length: n - 1 }, () => [])] }, null, cfg);
    assert.deepEqual(out.rows.map((r) => r.length), Array.from({ length: n }, () => 0), "the sparse row is dropped whole");
    const holes = Array(n); // a table whose rows array is all holes
    assert.deepEqual(R.updateWinningBidTable({ rows: holes }, null, cfg).rows.map((r) => r.length), Array.from({ length: n }, () => 0));
    // the proposal: a sparse samples array is refused (Codex: Array(1) returned PROPOSAL)
    for (const samples of [Array(1), [{ bucket: 0, shareBps: 1n }, , { bucket: 0, shareBps: 2n }]]) { // eslint-disable-line no-sparse-arrays
      const p = C.proposeShadeTable({ samples, ethUsd: 3_000n });
      assert.deepEqual([p.status, p.reason], ["REFUSED", "CALIBRATION_SAMPLE_INVALID"]);
    }
    const sparseEdges = [100n, , 10_000n]; // eslint-disable-line no-sparse-arrays
    assert.deepEqual([C.proposeShadeTable({ samples: [], ethUsd: 3_000n, edgesUsd: sparseEdges }).reason, C.samplesFromUsdRows([], "svr-eth", sparseEdges)], ["CALIBRATION_ARGS_INVALID", []]);
    assert.equal(C.proposeShadeTable({ samples: [], ethUsd: 3_000n }).status, "PROPOSAL", "a dense empty samples array is still a proposal");
  });
  it("blocker 4: an unusable trace leaves the coinbase part unknown (Codex fixtures: JSON null, a CALL frame without `to`)", async () => {
    for (const trace of [null, frame(addr(0xbee), 0, [{ type: "CALL", from: addr(1), value: q(255) }])]) {
      const c = chain({ logs: [log(RIVAL, 101, 7)], trace });
      const r = await recon([c, c]);
      assert.deepEqual([r.status, r.priorityFeeWei, r.coinbaseTransferWei, r.winningBidWei], ["LOST", 600_000n * GWEI, null, null]);
    }
    // one usable trace still suffices; two usable ones must agree
    const c = lostChain();
    assert.equal((await recon([c, { ...c, trace: null }])).winningBidWei, ETH / 2n + 600_000n * GWEI);
    const T = (o) => R.coinbaseTransferWei(o, MINER);
    const call = (to, value, over = {}) => ({ type: "CALL", from: addr(1), to, value: q(value), ...over });
    assert.deepEqual([T(call(MINER, 5)), T(call(MINER, 5, { calls: [call(MINER, 2), call(MINER, 9, { error: "reverted" })] })), T({ type: "STATICCALL", from: addr(1), to: addr(2) })], [5n, 7n, 0n]);
    assert.deepEqual([T({ type: "SELFDESTRUCT", from: addr(1), to: MINER, value: q(9) }), T({ type: "DELEGATECALL", from: addr(1), to: MINER, value: q(9) }), T({ type: "CREATE2", from: addr(1), to: MINER, value: q(3) })], [9n, 0n, 3n]);
    // callTracer creation shape: a FAILED CREATE has no address (usable); a successful one must name it
    assert.equal(T(call(MINER, 1, { calls: [{ type: "CREATE", from: addr(1), value: q(0), error: "out of gas" }] })), 1n);
    assert.equal(T(call(MINER, 1, { calls: [{ type: "CREATE", from: addr(1), value: q(0) }] })), null);
    const hostile = { type: "CALL", get to() { throw new Error("x"); } };
    for (const [i, bad] of [null, [], "x", 5, call(MINER, 5, { value: "5" }), call(MINER, 5, { value: 5 }), { type: "CALL", from: addr(1), to: MINER }, call(MINER, 5, { calls: {} }),
      call(MINER, 5, { calls: [null] }), call(MINER, 5, { type: "call" }), call(MINER, 5, { type: "FOO" }), call(MINER, 5, { error: 5 }), call([MINER], 5), hostile].entries()) {
      assert.equal(T(bad), null, `unusable trace #${i}`);
    }
    assert.equal(R.coinbaseTransferWei(call(MINER, 5), "miner"), null);
  });
  it("blocker 5: block heights must be bigints >= 0 with the pin not above the head (Codex fixtures: pin -1, head -1)", () => {
    const o = opt(ETH);
    const withPin = (number, headBlock = HB) => B.planOevBid({ evaluation: evalOf([o], { pin: { number, hash: H(0x919) } }), option: o, flags: [], headBlock }, CFG);
    assert.equal(withPin(-1n).reason, "BLOCK_HEIGHT_INVALID");
    assert.equal(B.planOevBid(input(o, { headBlock: -1n }), CFG).reason, "BLOCK_HEIGHT_INVALID");
    assert.equal(withPin(1_001n, 1_000n).reason, "BLOCK_HEIGHT_INVALID", "pin above the caller's head");
    assert.equal(withPin(1_000n, 1_000n).status, "BID");
    assert.ok(B.OEV_BID_REASONS.has("BLOCK_HEIGHT_INVALID"));
    // property: a bid only when 0 <= pin <= head < maxBlock (and pin < maxBlock)
    let s = 0x5;
    const rb = () => { s = (Math.imul(s, 1103515245) + 12345) >>> 0; return BigInt((s >>> 8) % 2_100) - 50n; };
    for (let i = 0; i < 500; i++) {
      const [pin, head, max] = [rb(), rb(), rb()];
      const ev = evalOf([o], { pin: { number: pin, hash: H(0x919) }, trigger: { maxBlock: max } });
      const p = B.planOevBid({ evaluation: ev, option: o, flags: [], headBlock: head }, CFG);
      assert.equal(p.status === "BID", pin >= 0n && pin <= head && head < max && pin < max, `pin ${pin} head ${head} max ${max}: ${p.reason}`);
      assert.ok(p.status === "BID" || B.OEV_BID_REASONS.has(p.reason));
    }
  });
  it("blocker 6: the rolling table is bounded on every row and total on table input; the proposal refuses, never throws", () => {
    const cfg = { shadeTable: TABLE, maxPerBucket: 2 };
    const e = (bps) => ({ shareBps: bps, won: false });
    const t = R.updateWinningBidTable({ rows: [[e(1n), e(2n), e(3n)], [], [], []] }, { netBeforeBidWei: ETH / 2n, winningBidWei: ETH / 4n, won: true }, cfg);
    assert.deepEqual(t.rows.map((r) => r.length), [2, 1, 0, 0], "the oversized row is trimmed to its newest 2");
    assert.deepEqual(t.rows[0].map((x) => x.shareBps), [2n, 3n]);
    const obs = { netBeforeBidWei: ETH / 2n, winningBidWei: ETH / 4n, won: false };
    const hostileRows = { get rows() { throw new Error("x"); } };
    const hostileEntry = [{ get shareBps() { throw new Error("x"); }, won: true }];
    // rows of any other shape are replaced by an empty row (documented), never partially used, never thrown
    for (const [table, want] of [[{ rows: [{}, []] }, [0, 1, 0, 0]], [hostileRows, [0, 1, 0, 0]], [5, [0, 1, 0, 0]], [{ rows: "x" }, [0, 1, 0, 0]],
      [{ rows: [[{ shareBps: "5000", won: true }], [e(1n), { shareBps: 1n, won: "yes" }], [e(-1n)], [e(4n)]] }, [0, 1, 0, 1]], [{ rows: [hostileEntry, [e(5n)]] }, [0, 2, 0, 0]]]) {
      const r = R.updateWinningBidTable(table, obs, cfg);
      assert.deepEqual(r.rows.map((x) => x.length), want);
    }
    assert.doesNotThrow(() => R.updateWinningBidTable(null, { get netBeforeBidWei() { throw new Error("x"); } }, cfg));
    // a bad CONFIG keeps its typed refusal, a hostile one too
    for (const c of [undefined, { shadeTable: TABLE, maxPerBucket: 2.5 }, { get shadeTable() { throw new Error("x"); } }]) assert.throws(() => R.updateWinningBidTable(null, obs, c), { code: "TABLE_CONFIG_INVALID" });
    // property: random tables never throw and every row ends <= maxPerBucket
    let s = 0x66;
    const rn = (n) => { s = (Math.imul(s, 1103515245) + 12345) >>> 0; return (s >>> 8) % n; };
    for (let i = 0; i < 300; i++) {
      const max = 1 + rn(4);
      const rows = Array.from({ length: rn(6) }, () => (rn(5) === 0 ? { x: 1 } : Array.from({ length: rn(9) }, () => (rn(12) === 0 ? { shareBps: 5 } : e(BigInt(rn(10_000)))))));
      const r = R.updateWinningBidTable({ rows }, rn(2) ? obs : null, { shadeTable: TABLE, maxPerBucket: max });
      assert.ok(r.rows.length === TABLE.length && r.rows.every((x) => x.length <= max && Object.isFrozen(x)), `case ${i}`);
    }
    // proposal: a malformed sample is a closed-list refusal, never an exception
    const refused = (args) => {
      const p = C.proposeShadeTable(args);
      assert.equal(p.status, "REFUSED");
      assert.ok(C.CALIBRATION_REFUSALS.has(p.reason));
      return p.reason;
    };
    assert.equal(refused({ samples: [{ bucket: 0, shareBps: "5000" }], ethUsd: 3_000 }), "CALIBRATION_SAMPLE_INVALID");
    for (const samples of [[{ bucket: 4, shareBps: 1n }], [{ bucket: 0, shareBps: -1n }], [null], "x", undefined]) assert.equal(refused({ samples, ethUsd: 3_000 }), "CALIBRATION_SAMPLE_INVALID");
    assert.equal(refused({ samples: [{ get bucket() { throw new Error("x"); } }], ethUsd: 3_000 }), "CALIBRATION_ERROR");
    for (const args of [null, { samples: [], ethUsd: 0 }, { samples: [], ethUsd: 3_000.5 }, { samples: [], ethUsd: 3_000, quantile: 2 }, { samples: [], ethUsd: 3_000, quantile: 1e-7 }]) assert.equal(refused(args), "CALIBRATION_ARGS_INVALID");
    assert.equal(refused({ samples: [], ethUsd: "1e30" }), "CALIBRATION_ARGS_INVALID");
    assert.equal(refused({ samples: [], ethUsd: "100000000000000000000000000000" }), "CALIBRATION_TABLE_INVALID", "an edge rounds to 0 wei");
    assert.equal(C.proposeShadeTable({ samples: [], ethUsd: "3000.25" }).status, "PROPOSAL");
  });
  it("blocker 7: CSV decimals are exact (Codex fixture svr-eth,0.55,0.11 -> 2000 bps); property vs BigInt rationals; malformed refuses", () => {
    const rows = C.parseCensusCsv("venue,gross_usd,paid_usd\nsvr-eth,0.55,0.11\n");
    assert.deepEqual(C.samplesFromUsdRows(rows, "svr-eth"), [{ bucket: 0, shareBps: 2_000n }]);
    let s = 0x77;
    const rn = (n) => { s = (Math.imul(s, 1103515245) + 12345) >>> 0; return (s >>> 8) % n; };
    const digits = (n) => Array.from({ length: n }, () => "0123456789"[rn(10)]).join("");
    const dec = () => { const f = rn(19); return `${rn(3) ? String(1 + rn(999_999)) : "0"}${f ? `.${digits(f)}` : ""}`; };
    /** independent: "a.b" -> [a b as an integer, 10^len(b)] */
    const rat = (t) => { const [i, f = ""] = t.split("."); return [BigInt(i + f), 10n ** BigInt(f.length)]; };
    for (let i = 0; i < 2_000; i++) {
      const [g, p] = [dec(), dec()];
      const [[gn, gd], [pn, pd]] = [rat(g), rat(p)];
      const got = C.samplesFromUsdRows(C.parseCensusCsv(`venue,gross_usd,paid_usd\nv,${g},${p}`), "v");
      if (gn === 0n) { assert.deepEqual(got, [], g); continue; }
      assert.equal(got[0].shareBps, (pn * gd * 10_000n) / (gd === 0n ? 1n : pd * gn), `${p} / ${g}`);
      assert.equal(C.parseUsdDecimal(g), (gn * C.USD_SCALE) / gd);
    }
    for (const bad of ["1e3", "1E3", "1.2.3", "-1", "", " ", ".5", "5.", "+1", "0x10", "1,000", "NaN", "Infinity", "1.0000000000000000001", "1".repeat(31), "1 000", 5, null, ["1"]]) {
      assert.equal(C.parseUsdDecimal(bad), null, JSON.stringify(bad));
    }
    assert.equal(C.parseCensusCsv("venue,gross_usd,paid_usd\nv,1e3,1\nv,10,-1\nv,10,1.5\n").length, 1);
    assert.equal(C.parseUsdDecimal(" 12.5 "), 12_500_000_000_000_000_000n);
  });
  it("non-blocking: both our tx and a rival liquidate in the window -> WON (we executed) with rivalAlsoLanded, either log order", async () => {
    for (const logs of [[log(OWN, 101, 4), log(RIVAL, 101, 7)], [log(RIVAL, 101, 2), log(OWN, 101, 4)]]) {
      const c = chain({ own: ownRc(), logs });
      const r = await recon([c, c]);
      assert.deepEqual([r.status, r.bidPaidWei, r.rivalAlsoLanded], ["WON", ETH / 2n, true], JSON.stringify(logs.map((l) => l.transactionHash)));
    }
    const alone = chain({ own: ownRc(), logs: [log(OWN, 101, 4)] });
    assert.equal((await recon([alone, alone])).rivalAlsoLanded, false);
  });
});

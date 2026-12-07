/**
 * W69 live-input attack matrix: the simulator's own test (tests only).
 *
 * tests/node/live_input_attack_sim.mjs restates selectors and ABI coding instead of importing the code under test, so
 * a wrong restatement would make every matrix cell test the wrong thing. This file pins each restatement to keccak256 of
 * its signature, round-trips the aggregate3 coding, and checks that every persona tells exactly the lie it names (and no
 * other), so a REFUSED cell means the reader refused that lie.
 */
import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { functionSelector } from "../../keepers_evm/evm_live_signer.mjs";
import {
  ATTACKS, ATTACK_IDS, GWEI, MC3, MULTICALL3, SEL, RpcError, accepted, chainlinkFeed, contract, countCells, createEvmWorld, decodeAggregate3Calls, decodeAggregate3Result,
  encodeAggregate3Result, evmFetch, evmPersona, evmProbe, hexWords, na, observe, outcome, quantity, refused, untestable, word,
} from "./live_input_attack_sim.mjs";

const T0 = 1_800_000_000n;
const FEED = "0x5f4ec3df9cbd43714fe2740f5e3616155c5b8419";
const mkWorld = () => createEvmWorld({ chainId: 1, headNumber: 1_000n, headTimestampS: T0, blockTimeS: 12n, baseFeeWei: 20n * GWEI, contracts: new Map([[FEED, chainlinkFeed({ price: (b) => 3_000n * 10n ** 8n + b.number })]]) });

/** Encode aggregate3 calldata the way a client does (independent of the simulator's decoder). */
function encodeAggregate3Calls(calls) {
  const tuples = calls.map(({ target, allowFailure, callData }) => {
    const raw = callData.slice(2);
    return `${target.slice(2).padStart(64, "0")}${word(allowFailure ? 1 : 0)}${word(96)}${word(raw.length / 2)}${raw.padEnd(Math.ceil(raw.length / 64) * 64, "0")}`;
  });
  let cursor = BigInt(tuples.length) * 32n;
  const heads = tuples.map((t) => { const h = word(cursor); cursor += BigInt(t.length / 2); return h; });
  return `${MC3.aggregate3}${word(32)}${word(tuples.length)}${heads.join("")}${tuples.join("")}`;
}
const call = (node, data, tag = "latest", tx = {}) => node.rpc("eth_call", [{ to: MULTICALL3, data, ...tx }, tag]);
const attested = (node, tag, extra = []) => call(node, encodeAggregate3Calls([
  { target: MULTICALL3, allowFailure: false, callData: MC3.getBlockNumber },
  { target: MULTICALL3, allowFailure: false, callData: MC3.getCurrentBlockTimestamp },
  ...extra,
]), tag).then(decodeAggregate3Result);

describe("live_input_attack_sim: restated selectors match keccak256 of their signatures", () => {
  const sigs = {
    [MC3.aggregate3]: "aggregate3((address,bool,bytes)[])", [MC3.getChainId]: "getChainId()", [MC3.getBlockNumber]: "getBlockNumber()", [MC3.getLastBlockHash]: "getLastBlockHash()",
    [MC3.getCurrentBlockTimestamp]: "getCurrentBlockTimestamp()", [MC3.getBasefee]: "getBasefee()", [MC3.getEthBalance]: "getEthBalance(address)", [MC3.getBlockHash]: "getBlockHash(uint256)",
    [SEL.latestRoundData]: "latestRoundData()", [SEL.decimals]: "decimals()", [SEL.balanceOf]: "balanceOf(address)",
  };
  for (const [sel, sig] of Object.entries(sigs)) it(`${sig} = ${sel}`, () => assert.equal(functionSelector(sig), sel));
});

describe("live_input_attack_sim: attack catalogue and cell constructors", () => {
  it("15 attack classes, each citing the PR(s) it was reproduced in", () => {
    assert.equal(ATTACK_IDS.length, 15);
    for (const id of ATTACK_IDS) {
      assert.ok(ATTACKS[id].from.length >= 1 && ATTACKS[id].from.every((p) => /^#\d{3}$/.test(p)), id);
      assert.ok(ATTACKS[id].what.length > 40, id);
    }
  });
  it("cell constructors and countCells", () => {
    const run = async () => outcome.refused("X_CODE");
    const cells = { a: refused("X_CODE", run), b: na("one line reason here"), c: accepted("x".repeat(40), run), d: untestable("missing seam named here") };
    assert.deepEqual(Object.values(cells).map((c) => c.kind), ["REFUSED", "N/A", "ACCEPTED", "UNTESTABLE"]);
    const rec = { readers: [{ cells: { a: { kind: "REFUSED" }, b: { kind: "N/A" }, c: { kind: "ACCEPTED", notRun: "x" } } }] };
    assert.deepEqual(countCells(rec), { readers: 1, cells: 3, REFUSED: 1, "N/A": 1, ACCEPTED: 1, UNTESTABLE: 0, notRun: 1 });
  });
  it("observe: a coded throw is that code, an uncoded throw is UNNAMED_THROW, a value goes to classify", async () => {
    assert.deepEqual(await observe(() => { throw Object.assign(new Error("boom"), { code: "SOME_REFUSAL" }); }, () => null), { kind: "REFUSED", code: "SOME_REFUSAL", detail: "boom" });
    assert.equal((await observe(() => { throw new RangeError("x"); }, () => null)).code, "UNNAMED_THROW:RangeError");
    assert.deepEqual(await observe(async () => 7, (v) => outcome.accepted(`v=${v}`)), { kind: "ACCEPTED", crossed: "v=7" });
  });
});

describe("live_input_attack_sim: aggregate3 coding round-trips", () => {
  it("calls decode to what was encoded; results decode to what was encoded", () => {
    const calls = [{ target: FEED, allowFailure: true, callData: SEL.latestRoundData }, { target: MULTICALL3, allowFailure: false, callData: `${MC3.getEthBalance}${"00".repeat(12)}${"ab".repeat(20)}` }];
    assert.deepEqual(decodeAggregate3Calls(encodeAggregate3Calls(calls)), calls);
    const rows = [{ success: true, returnData: hexWords(1, 2) }, { success: false, returnData: "0x" }, { success: true, returnData: "0x01" }];
    assert.deepEqual(decodeAggregate3Result(encodeAggregate3Result(rows)), rows.map((r) => ({ success: r.success, returnData: r.returnData })));
  });
  it("contract(): unknown selector reverts (null)", () => {
    const c = contract({ [SEL.decimals]: () => hexWords(8) });
    assert.equal(c(SEL.decimals, {}), hexWords(8));
    assert.equal(c(SEL.balanceOf, {}), null);
  });
});

describe("live_input_attack_sim: the honest node and every persona tell exactly their lie", () => {
  it("honest: head header, attested batch and blockHash pin all agree", async () => {
    const w = mkWorld();
    const n = evmPersona.honest(w);
    const head = await n.rpc("eth_getBlockByNumber", ["latest", false]);
    assert.equal(head.number, quantity(1_000n));
    assert.equal(head.timestamp, quantity(T0));
    const [num, ts] = await attested(n, { blockHash: head.hash, requireCanonical: true });
    assert.equal(BigInt(num.returnData), 1_000n);
    assert.equal(BigInt(ts.returnData), T0);
    assert.equal((await n.rpc("eth_getBlockByHash", [head.hash, false])).number, head.number);
    await assert.rejects(call(n, MC3.getBlockNumber, { blockHash: `0x${"11".repeat(32)}` }), (e) => e instanceof RpcError && e.code === -32000);
    // BASEFEE as geth runs eth_call: 0 with no gas price, the block's with one
    assert.equal(BigInt(await call(n, MC3.getBasefee)), 0n);
    assert.equal(BigInt(await call(n, MC3.getBasefee, "latest", { gasPrice: quantity(100n * GWEI) })), 20n * GWEI);
    await assert.rejects(call(n, MC3.getBasefee, "latest", { gasPrice: "0x1" }), /less than block base fee/);
  });
  it("state drifts per block, so a read at the wrong block shows", async () => {
    const w = mkWorld();
    const n = evmPersona.honest(w);
    const at = async (tag) => BigInt(`0x${(await n.rpc("eth_call", [{ to: FEED, data: SEL.latestRoundData }, tag])).slice(66, 130)}`);
    assert.equal(await at("latest") - await at(quantity(999n)), 1n);
  });
  it("forked: same height, another hash, forged state; honest history below the fork", async () => {
    const w = mkWorld();
    const f = evmPersona.forked(w, { contracts: (m) => m.set(FEED, chainlinkFeed({ price: 1n })) });
    const [fh, hh] = await Promise.all([f.rpc("eth_getBlockByNumber", ["latest", false]), evmPersona.honest(w).rpc("eth_getBlockByNumber", ["latest", false])]);
    assert.equal(fh.number, hh.number);
    assert.notEqual(fh.hash, hh.hash);
    assert.equal((await f.rpc("eth_getBlockByNumber", [quantity(999n), false])).hash, w.canon.block(999n).hash);
    assert.equal(BigInt(`0x${(await f.rpc("eth_call", [{ to: FEED, data: SEL.latestRoundData }, "latest"])).slice(66, 130)}`), 1n);
  });
  it("stale: an honest old block, true old time", async () => {
    const w = mkWorld();
    const h = await evmPersona.stale(w, { blocksBehind: 25n }).rpc("eth_getBlockByNumber", ["latest", false]);
    assert.equal(h.hash, w.canon.block(975n).hash);
    assert.equal(BigInt(h.timestamp), T0 - 25n * 12n);
  });
  it("headerLiar N-1: claims N-1 with N's hash; its EVM still executes N", async () => {
    const w = mkWorld();
    const liar = evmPersona.headerLiar(w, { lie: (j, b) => ({ ...j, number: quantity(b.number - 1n) }) });
    const h = await liar.rpc("eth_getBlockByNumber", ["latest", false]);
    assert.equal(h.number, quantity(999n));
    assert.equal(h.hash, w.canon.block(1_000n).hash);
    const [num] = await attested(liar, { blockHash: h.hash });
    assert.equal(BigInt(num.returnData), 1_000n);
  });
  it("replayer: claims head-1 with the canonical hash of the block 50 back; pinned reads execute there", async () => {
    const w = mkWorld();
    const r = evmPersona.replayer(w, { back: 50n, claimBack: 1n });
    const h = await r.rpc("eth_getBlockByNumber", ["latest", false]);
    assert.equal(h.number, quantity(999n));
    assert.equal(h.hash, w.canon.block(950n).hash);
    const [num, ts] = await attested(r, { blockHash: h.hash });
    assert.equal(BigInt(num.returnData), 950n);
    assert.equal(BigInt(ts.returnData), T0 - 50n * 12n);
  });
  it("pinIgnorer: honest header, every eth_call executes at head + drift", async () => {
    const w = mkWorld();
    const p = evmPersona.pinIgnorer(w, { drift: 1n });
    const h = await p.rpc("eth_getBlockByNumber", ["latest", false]);
    assert.equal(h.hash, w.canon.block(1_000n).hash);
    const [num] = await attested(p, { blockHash: h.hash });
    assert.equal(BigInt(num.returnData), 1_001n);
  });
  it("reorgBetweenReads: honest header for N, the pinned read runs on a sibling of N with forged state", async () => {
    const w = mkWorld();
    const r = evmPersona.reorgBetweenReads(w, { contracts: (m) => m.set(FEED, chainlinkFeed({ price: 1n })) });
    const h = await r.rpc("eth_getBlockByNumber", ["latest", false]);
    assert.equal(h.hash, w.canon.block(1_000n).hash);
    const [num, , px] = await attested(r, { blockHash: h.hash }, [{ target: FEED, allowFailure: false, callData: SEL.latestRoundData }]);
    assert.equal(BigInt(num.returnData), 1_000n); // same number: number + parent attestation cannot tell
    assert.equal(BigInt(`0x${px.returnData.slice(66, 130)}`), 1n);
  });
  it("unattested: Multicall3's header getters revert inside the batch; other rows untouched", async () => {
    const w = mkWorld();
    const rows = await call(evmPersona.unattested(w), encodeAggregate3Calls([
      { target: MULTICALL3, allowFailure: true, callData: MC3.getBlockNumber },
      { target: FEED, allowFailure: true, callData: SEL.latestRoundData },
    ])).then(decodeAggregate3Result);
    assert.equal(rows[0].success, false);
    assert.equal(rows[1].success, true);
  });
  it("nullHeaderField: the field is null (or absent with omit)", async () => {
    const w = mkWorld();
    assert.equal((await evmPersona.nullHeaderField(w).rpc("eth_getBlockByNumber", ["latest", false])).baseFeePerGas, null);
    assert.ok(!("baseFeePerGas" in await evmPersona.nullHeaderField(w, { omit: true }).rpc("eth_getBlockByNumber", ["latest", false])));
  });
  it("logOmitter: drops exactly the selected logs", async () => {
    const w = mkWorld();
    const logs = [{ address: FEED, blockNumber: 999n, topics: ["0x01"] }, { address: FEED, blockNumber: 1_000n, topics: ["0x02"] }];
    const out = await evmPersona.logOmitter(w, { logs, drop: (l) => l.topics[0] === "0x02" }).rpc("eth_getLogs", [{ fromBlock: quantity(990n), toBlock: "latest" }]);
    assert.deepEqual(out.map((l) => l.topics[0]), ["0x01"]);
  });
  it("down: fetch answers 503, a probe rejects as transport", async () => {
    const w = mkWorld();
    const d = evmPersona.down(w);
    const res = await evmFetch(new Map([["https://x.example.invalid/k", d]]))("https://x.example.invalid/k", { body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "eth_chainId" }) });
    assert.equal(res.status, 503);
    await assert.rejects(evmProbe(d).call("eth_chainId"), (e) => e.transport === true);
  });
  it("evmFetch: batch bodies answered in order; an unknown host never reaches a network", async () => {
    const w = mkWorld();
    const f = evmFetch(new Map([["https://x.example.invalid/k", evmPersona.honest(w)]]));
    const res = await f("https://x.example.invalid/k", { body: JSON.stringify([{ jsonrpc: "2.0", id: 1, method: "eth_chainId" }, { jsonrpc: "2.0", id: 2, method: "eth_blockNumber" }]) });
    assert.deepEqual((await res.json()).map((r) => r.result), ["0x1", quantity(1_000n)]);
    await assert.rejects(f("https://real.example.com/", { body: "{}" }), /never reach a real network/);
  });
});

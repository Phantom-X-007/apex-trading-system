// #846 r2 (Codex REQUEST_CHANGES at 7433df49, finding 2), shared layer: a provider's pinned Multicall3 read issued as
// several chunks is classified from EVERY chunk outcome it produced (classifyChunkedBatch over mapSettledLimit), never
// from the first rejection to arrive. Model test: random per-chunk outcomes for 2-3 stub providers, random arrival
// order, strict reads (#847 r3: the only mode), one or all chunks in flight, against an independent reference of the rule.
// callManyAttested: each chunk carries its own header rows (finding 3). Offline stubs only; nothing is signed or sent.
import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  FN_AGGREGATE3, MULTICALL3_ADDRESS, RpcAnswerError, SafetyError, abiDecode, abiEncode, classifyChunkedBatch, defineFn, mapSettledLimit, openScanQuorum, toQuantity,
} from "../../rpc_and_safety.mjs";

const NOW_MS = 1_800_000_000_000;
const NOW_S = BigInt(NOW_MS / 1000);
const HEAD = 21_000_000n;
const HASH = `0x${"cd".repeat(32)}`;
const BASE_FEE = 9n;
const ITEM = defineFn("v(uint256)", ["uint256"], ["uint256"]);
const HDR = defineFn("h()", [], ["uint256"]);
const [ITEM_TARGET, HDR_TARGET] = ["0x00000000000000000000000000000000000000a1", "0x00000000000000000000000000000000000000a2"];
const MC3 = new Map(["getChainId()", "getBlockNumber()", "getCurrentBlockTimestamp()", "getBasefee()"].map((sig) => [defineFn(sig, [], ["uint256"]).selector.toLowerCase(), sig]));
const CHUNK = 6; // 4 Multicall3 views + 2 items per chunk
const STEP = CHUNK - 4;
const timeout = () => Object.assign(new Error("request timed out"), { name: "TimeoutError" });

/**
 * A stub provider. outcomeOf(c) for chunk c: R (the rows), D (rows + 1: a different answer), E (a JSON-RPC error
 * answer), T (a timeout: no answer), H (Multicall3 states chain 2: a QUORUM_REFUSALS contradiction). headerOf(c): the
 * attestation row's value. delay(): ms before the reply (random arrival order).
 */
function stub({ outcomeOf = () => "R", headerOf = () => 777n, delay = () => 0 } = {}) {
  const p = {
    issued: [],
    async call(method, params = []) {
      if (method === "eth_getBlockByNumber") return { number: toQuantity(HEAD), hash: HASH, timestamp: toQuantity(NOW_S), baseFeePerGas: toQuantity(BASE_FEE) };
      if (method !== "eth_call" || String(params[0]?.to).toLowerCase() !== MULTICALL3_ADDRESS) throw new Error(`unexpected ${method}`);
      const [calls] = abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
      const items = calls.filter(([t]) => String(t).toLowerCase() === ITEM_TARGET).map(([, , cd]) => abiDecode(ITEM.inTypes, `0x${cd.slice(10)}`)[0]);
      const c = items.length ? Number(items[0]) / STEP | 0 : -1; // -1: a header-only batch (confirmPin)
      const o = c < 0 ? "R" : outcomeOf(c);
      if (c >= 0) p.issued.push(c);
      const ms = delay();
      if (ms) await new Promise((res) => setTimeout(res, ms));
      if (o === "T") throw timeout();
      if (o === "E") throw new RpcAnswerError("invalid params", -32602, null);
      return abiEncode(FN_AGGREGATE3.outTypes, [calls.map(([t, , cd]) => {
        const view = String(t).toLowerCase() === MULTICALL3_ADDRESS ? MC3.get(cd.slice(0, 10).toLowerCase()) : null;
        if (view) return [true, abiEncode(["uint256"], [view === "getChainId()" ? (o === "H" ? 2n : 1n) : view === "getBlockNumber()" ? HEAD : view === "getBasefee()" ? BASE_FEE : NOW_S])];
        if (String(t).toLowerCase() === HDR_TARGET) return [true, abiEncode(["uint256"], [headerOf(c)])];
        const v = abiDecode(ITEM.inTypes, `0x${cd.slice(10)}`)[0];
        return [true, abiEncode(["uint256"], [v + (o === "D" ? 1n : 0n)])];
      })]);
    },
  };
  return p;
}
const quorumOver = (providers, concurrency = 64) => openScanQuorum({ providers }, { chainId: 1, nowMs: NOW_MS, maxHeadLagS: 30, chunkSize: CHUNK, concurrency });
const itemsOf = (n) => Array.from({ length: n }, (_, i) => ({ target: ITEM_TARGET, fn: ITEM, args: [BigInt(i)] }));
function rng(seed) {
  let x = seed >>> 0 || 1;
  const next = () => ((x ^= x << 13), (x ^= x >>> 17), (x ^= x << 5), (x >>> 0) / 2 ** 32);
  return { next, int: (lo, hi) => lo + Math.floor(next() * (hi - lo + 1)) };
}

/**
 * Independent reference of the rule (written from the PR text, not the code): per provider, the chunks it was asked
 * (all of them with chunks in flight together; with one in flight, those up to and including its first failure); any
 * H asked -> RPC_WRONG_CHAIN; any E asked -> the mismatch code (#847 r3: always, the reader has no lenient mode); the providers whose EVERY chunk was
 * answered with rows are present (a mix of rows and no-answers is absent for the whole read); < 2 present ->
 * SCAN_QUORUM_UNMET; present providers differing on any chunk -> the mismatch code; else the agreed rows.
 */
function reference(table, { oneInFlight, n }) {
  const asked = table.map((row) => {
    if (!oneInFlight) return row;
    const k = row.findIndex((o) => o !== "R" && o !== "D");
    return k < 0 ? row : row.slice(0, k + 1);
  });
  if (asked.some((row) => row.includes("H"))) return { code: "RPC_WRONG_CHAIN" };
  if (asked.some((row) => row.includes("E"))) return { code: "MODEL_MISMATCH" };
  const present = table.filter((row) => row.every((o) => o === "R" || o === "D"));
  if (present.length < 2) return { code: "SCAN_QUORUM_UNMET" };
  if (table[0].some((_, c) => present.some((row) => row[c] !== present[0][c]))) return { code: "MODEL_MISMATCH" };
  return { rows: Array.from({ length: n }, (_, i) => BigInt(i) + (present[0][Math.floor(i / STEP)] === "D" ? 1n : 0n)) };
}

describe("#846 r2 finding 2: classifyChunkedBatch / mapSettledLimit", () => {
  it("the rule: rows only when every chunk answered rows; a contradiction first, then an error answer, else no answer", () => {
    const ok = (v) => ({ status: "fulfilled", value: v });
    const no = (reason) => ({ status: "rejected", reason });
    const err = new RpcAnswerError("invalid params", -32602, null);
    const hard = new SafetyError("RPC_WRONG_CHAIN", "x");
    assert.deepEqual(classifyChunkedBatch([ok([1]), ok([2])]), { kind: "ROWS", rows: [[1], [2]] });
    assert.equal(classifyChunkedBatch([no(timeout()), no(err)]).kind, "ANSWER_ERROR", "Codex: the timeout first, the error answer later");
    assert.equal(classifyChunkedBatch([no(timeout()), no(err)]).reason, err);
    assert.equal(classifyChunkedBatch([no(err), no(hard)]).reason, hard);
    assert.equal(classifyChunkedBatch([ok([1]), no(timeout()), { status: "skipped" }]).kind, "NO_ANSWER", "rows mixed with no-answers: absent, never partial");
    assert.equal(classifyChunkedBatch([ok([1]), { status: "skipped" }]).kind, "NO_ANSWER");
    assert.equal(classifyChunkedBatch([]).kind, "NO_ANSWER");
  });
  it("mapSettledLimit awaits every chunk already in flight, starts none after a failure, never rejects", async () => {
    const started = [];
    const out = await mapSettledLimit([0, 1, 2, 3], 2, async (x) => {
      started.push(x);
      await new Promise((res) => setTimeout(res, x === 0 ? 1 : 15));
      if (x === 0) throw new Error("first");
      if (x === 1) throw new RpcAnswerError("later", -32000, null);
      return x;
    });
    assert.deepEqual(started, [0, 1]);
    assert.deepEqual(out.map((o) => o.status), ["rejected", "rejected", "skipped", "skipped"]);
    assert.ok(out[1].reason instanceof RpcAnswerError, "the in-flight chunk's later error is kept");
  });
});

describe("#846 r2 finding 2: strict multicall outcomes over every chunk (model test vs an independent reference)", () => {
  it("Codex fixture: 3 providers, the third times out on one chunk then answers -32602 on another -> strict read refused (was: accepted 2-1)", async () => {
    const third = stub({ outcomeOf: (c) => (c === 0 ? "T" : "E"), delay: () => 0 });
    const call = third.call;
    third.call = async (m, params) => { // the error answer arrives after the timeout rejected
      if (m === "eth_call") await new Promise((res) => setTimeout(res, third.issued.length ? 20 : 0));
      return call(m, params);
    };
    const q = await quorumOver([stub(), stub(), third]);
    await assert.rejects(q.callMany(itemsOf(4), { mismatchCode: "MODEL_MISMATCH" }), { code: "MODEL_MISMATCH" });
    // #847 r3 (intent changed on purpose): there is no lenient mode any more; a caller that names no code gets the default
    await assert.rejects(q.callMany(itemsOf(4)), { code: "SCAN_STATE_MISMATCH" }, "no caller can let two batches outvote an error answer");
  });
  it("model: 600 random per-chunk outcome tables (2-3 providers, 1-4 chunks), random arrival order, 1 / all in flight (#847 r3: strict only)", async () => {
    const r = rng(0x846c);
    const tally = new Map();
    const W = [["R", 0.55], ["D", 0.07], ["E", 0.15], ["T", 0.18], ["H", 0.05]];
    const draw = () => {
      let u = r.next();
      for (const [o, w] of W) if ((u -= w) < 0) return o;
      return "R";
    };
    for (let n = 0; n < 600; n++) {
      const nProv = r.int(2, 3);
      const nChunks = r.int(1, 4);
      const nItems = r.int((nChunks - 1) * STEP + 1, nChunks * STEP);
      const table = Array.from({ length: nProv }, () => Array.from({ length: nChunks }, draw));
      r.next(); // (#847 r3: the former strict / lenient draw, kept so the seeded tables stay the same)
      const oneInFlight = r.next() < 0.3;
      const delays = table.map((row) => row.map(() => (r.next() < 0.4 ? r.int(1, 3) : 0)));
      const providers = table.map((row, p) => {
        let k = 0;
        const s = stub({ outcomeOf: (c) => row[c] });
        const call = s.call;
        s.call = async (m, params) => {
          if (m === "eth_call") {
            const ms = delays[p][Math.min(k++, nChunks - 1)];
            if (ms) await new Promise((res) => setTimeout(res, ms));
          }
          return call(m, params);
        };
        return s;
      });
      const q = await quorumOver(providers, oneInFlight ? 1 : 64);
      const want = reference(table, { oneInFlight, n: nItems });
      const ctx = JSON.stringify({ n, table, oneInFlight, nItems, want: want.code ?? "ROWS" });
      let got;
      try {
        got = { rows: (await q.callMany(itemsOf(nItems), { mismatchCode: "MODEL_MISMATCH" })).map((x) => x.value[0]) };
      } catch (e) {
        got = { code: e.code };
      }
      assert.deepEqual(got, want, ctx);
      if (oneInFlight) for (const [p, s] of providers.entries()) assert.deepEqual(s.issued, table[p].slice(0, (table[p].findIndex((o) => o !== "R" && o !== "D") + 1) || nChunks).map((_, c) => c), `${ctx} asked`);
      tally.set(want.code ?? "ROWS", (tally.get(want.code ?? "ROWS") ?? 0) + 1);
    }
    for (const k of ["ROWS", "MODEL_MISMATCH", "SCAN_QUORUM_UNMET", "RPC_WRONG_CHAIN"]) assert.ok((tally.get(k) ?? 0) >= 20, JSON.stringify([...tally]));
  });
});

describe("#846 r2 finding 3: callManyAttested — every chunk carries its own attestation rows", () => {
  it("chunkHeaders per chunk, chunkOf per item; the header is in the SAME execution as the chunk's rows", async () => {
    const q = await quorumOver([stub({ headerOf: (c) => 700n + BigInt(c) }), stub({ headerOf: (c) => 700n + BigInt(c) })]);
    // with one header call per chunk, CHUNK 6 leaves 1 item per chunk
    const hdrItems = (n) => Array.from({ length: n }, (_, i) => ({ target: ITEM_TARGET, fn: ITEM, args: [BigInt(i * STEP)] })); // (the stub's chunk id = arg / STEP)
    const got = await q.callManyAttested(hdrItems(3), { chunkHeader: [{ target: HDR_TARGET, fn: HDR }] });
    assert.deepEqual(got.chunkHeaders.map((h) => h[0].value[0]), [700n, 701n, 702n]);
    assert.deepEqual(got.chunkOf, [0, 1, 2]);
    assert.deepEqual(got.rows.map((x) => x.value[0]), [0n, 2n, 4n]);
    await assert.rejects(q.callManyAttested(hdrItems(1), { chunkHeader: [] }), { code: "INVALID_INPUT" });
  });
  it("a provider whose attestation differs on one chunk -> the mismatch code (never inferred from another chunk)", async () => {
    const q = await quorumOver([stub(), stub({ headerOf: (c) => (c === 1 ? 778n : 777n) })]);
    const items = Array.from({ length: 3 }, (_, i) => ({ target: ITEM_TARGET, fn: ITEM, args: [BigInt(i * STEP)] }));
    await assert.rejects(q.callManyAttested(items, { chunkHeader: [{ target: HDR_TARGET, fn: HDR }], mismatchCode: "SIM_PROVIDER_DISAGREEMENT" }), { code: "SIM_PROVIDER_DISAGREEMENT" });
  });
});

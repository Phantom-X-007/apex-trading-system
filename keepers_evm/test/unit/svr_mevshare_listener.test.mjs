// OEV P1 (lane-b): Chainlink SVR hint listener on Flashbots MEV-Share. Offline: fixtures + fake fetch, no network.
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  DEFAULT_BLOCK_SPAN, LIVE_BROADCAST_CAPABLE, MEVSHARE_STREAM_URL, SVR_FEED_TABLE_FILE, SVR_FORWARD_SELECTOR, SVR_REFUSALS,
  SVR_TRANSMIT_SECONDARY_SELECTOR, createBoundedJsonl, createSseParser, createSvrListener, decodeSvrHint, loadSvrFeedTable,
  runSvrShadow,
} from "../../svr_mevshare_listener.mjs";
import { keccak256Hex } from "../../evm_live_signer.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const MODULE_SRC = fs.readFileSync(path.join(HERE, "..", "..", "svr_mevshare_listener.mjs"), "utf8");
const FX = JSON.parse(fs.readFileSync(path.join(HERE, "..", "fixtures", "svr_mevshare_hints.json"), "utf8"));
const TABLE = loadSvrFeedTable();
const R = SVR_REFUSALS;
const REFUSAL_NAMES = new Set(Object.values(R));
const clone = (x) => JSON.parse(JSON.stringify(x));
const G0 = FX.svr[0].hint;

// seeded PRNG (mulberry32) so property runs are reproducible
function rng(seed) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

/** A minimal stand-in for fetch(): each call returns the next scripted stream (array of string chunks, or "hang"). */
function fakeFetch(script) {
  const calls = [];
  const fn = async (url, init) => {
    calls.push({ url, init });
    const plan = script[Math.min(calls.length - 1, script.length - 1)];
    const signal = init.signal;
    if (plan === "fail") throw new Error("ECONNREFUSED");
    if (plan === "hang") {
      return new Promise((_, rej) => signal.addEventListener("abort", () => rej(new Error("aborted")), { once: true }));
    }
    const chunks = [...plan.chunks];
    const enc = new TextEncoder();
    return {
      ok: true, status: 200,
      body: { getReader: () => ({
        read: () => (chunks.length
          ? Promise.resolve({ value: enc.encode(chunks.shift()), done: false })
          : plan.stall
            ? new Promise((res) => signal.addEventListener("abort", () => res({ done: true }), { once: true }))
            : Promise.resolve({ done: true })),
      }) },
    };
  };
  fn.calls = calls;
  return fn;
}
const sse = (ev) => `data: ${JSON.stringify(ev)}\n\n`;
const waitFor = async (cond, ms = 2000) => {
  const end = Date.now() + ms;
  while (!cond()) {
    if (Date.now() > end) throw new Error("waitFor timeout");
    await new Promise((r) => setTimeout(r, 5));
  }
};

test("pinned table: 28 SVR aggregators, verified-on-chain provenance, selectors are keccak of the signatures", () => {
  assert.equal(TABLE.size, 28);
  const doc = JSON.parse(fs.readFileSync(SVR_FEED_TABLE_FILE, "utf8"));
  assert.equal(doc.provenance.verifiedOnProviders.length, 2);
  assert.ok(doc.provenance.verifiedAtBlock > 26_000_000);
  for (const [sig, sel] of Object.entries(doc.selectors)) assert.equal(keccak256Hex(Buffer.from(sig)).slice(0, 10), sel, sig);
  assert.equal(SVR_FORWARD_SELECTOR, "0x6fadcf72");
  assert.equal(SVR_TRANSMIT_SECONDARY_SELECTOR, "0xba0cb29e");
  for (const [addr, row] of TABLE) {
    assert.match(addr, /^0x[0-9a-f]{40}$/);
    assert.ok(row.proxy !== addr && row.secondaryProxy !== addr && /svr|ondo/.test(row.path), row.path);
  }
});

test("pinned table: a tampered table is refused, never partially loaded", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "svr-table-"));
  const doc = JSON.parse(fs.readFileSync(SVR_FEED_TABLE_FILE, "utf8"));
  const cases = [
    (d) => { d.selectors["forward(address,bytes)"] = "0x6fadc72"; },
    (d) => { d.chainId = 8453; },
    (d) => { d.feeds[1].aggregator = d.feeds[0].aggregator; },
    (d) => { d.feeds[0].aggregator = d.feeds[0].aggregator.toUpperCase().replace("0X", "0x"); },
    (d) => { delete d.provenance.verifiedOnProviders; },
  ];
  for (const [i, mut] of cases.entries()) {
    const d = clone(doc);
    mut(d);
    const f = path.join(dir, `t${i}.json`);
    fs.writeFileSync(f, JSON.stringify(d));
    assert.throws(() => loadSvrFeedTable(f), /FEED_TABLE_INVALID/, `case ${i}`);
  }
});

test("golden: 6 recorded MEV-Share SVR hints (5 history API, 1 live stream) decode to the answer the aggregator then published on chain", () => {
  assert.equal(FX.svr.length, 6);
  for (const g of FX.svr) {
    const r = decodeSvrHint(g.hint, TABLE);
    assert.ok(r.ok, JSON.stringify(r));
    const t = r.trigger;
    assert.equal(t.feed, g.expected.feed);
    assert.equal(t.aggregator, g.expected.aggregator);
    assert.equal(t.answer, g.expected.answer);
    assert.equal(t.answer, g.onChain.answer, "decoded median == on-chain AnswerUpdated");
    assert.equal(t.observationsTimestamp, g.expected.observationsTimestamp);
    assert.equal(t.observationCount, g.expected.observationCount);
    assert.equal(t.hintHash, g.hint.hash);
    assert.equal(t.txHash, null, "MEV-Share hints carry only the double hash");
    assert.equal(t.stateBlock, Number.parseInt(g.hint.stateBlock, 16));
    assert.deepEqual(t.blockTarget, { block: t.stateBlock + 1, maxBlock: t.stateBlock + 1 + DEFAULT_BLOCK_SPAN });
    assert.equal(t.decimals, 8);
    assert.match(t.pair, /^(BTC|AAVE|COMP)\/USD$/);
    assert.deepEqual(t.hintFieldsPresent.event, ["hash", "logs", "stateBlock", "txs"]);
    assert.ok(t.hintFieldsPresent.tx.includes("callData") && t.hintFieldsPresent.tx.includes("functionSelector"));
  }
});

test("documented examples and real non-SVR forwards are named refusals", () => {
  const d = FX.docExamples;
  assert.equal(decodeSvrHint(d.flashbotsEventStream, TABLE).refusal, R.NOT_SVR_FORWARD);
  assert.equal(decodeSvrHint(d.flashbotsCurl, TABLE).refusal, R.NOT_SVR_FORWARD);
  assert.equal(decodeSvrHint(d.flashbotsHistoryNoTxs, TABLE).refusal, R.HINT_NO_TXS);
  assert.equal(decodeSvrHint(d.chainlinkSingleTx, TABLE).refusal, R.HINT_HASH_INVALID); // doc placeholders
  const withHash = { ...clone(d.chainlinkBundle), hash: G0.hash };
  assert.equal(decodeSvrHint(withHash, TABLE).refusal, R.HINT_SELECTOR_MISMATCH, "elided callData does not start with 0x6fadcf72");
  withHash.txs = withHash.txs.map((t) => ({ ...t, callData: `0x6fadcf72${t.callData.slice(10)}` }));
  assert.equal(decodeSvrHint(withHash, TABLE).refusal, R.HINT_CALLDATA_MISSING, "elided callData is not hex");
  for (const n of FX.nonSvrForward) {
    const r = decodeSvrHint(n.hint, TABLE);
    assert.equal(r.refusal, R.NOT_TRANSMIT_SECONDARY);
    assert.equal(r.detail, "0xb1dc65a4");
  }
});

test("wrong address, unknown/mismatched selector, wrong chain, missing fields, bundles", () => {
  const cd = G0.txs[0].callData;
  const otherAddr = "0x" + "11".repeat(20);
  const wrongTo = clone(G0);
  wrongTo.txs[0].callData = cd.slice(0, 10) + "0".repeat(24) + otherAddr.slice(2) + cd.slice(74);
  assert.deepEqual(decodeSvrHint(wrongTo, TABLE), { ok: false, refusal: R.AGGREGATOR_NOT_PINNED, detail: otherAddr });
  const dirty = clone(G0);
  dirty.txs[0].callData = cd.slice(0, 10) + "ff" + cd.slice(12);
  assert.equal(decodeSvrHint(dirty, TABLE).refusal, R.FORWARD_ABI_INVALID);
  const innerSel = clone(G0);
  innerSel.txs[0].callData = cd.replace("ba0cb29e", "deadbeef");
  assert.equal(decodeSvrHint(innerSel, TABLE).refusal, R.NOT_TRANSMIT_SECONDARY);
  const unk = clone(G0);
  unk.txs[0].functionSelector = "0x12345678";
  assert.equal(decodeSvrHint(unk, TABLE).refusal, R.NOT_SVR_FORWARD);
  const typo = clone(G0);
  typo.txs[0].functionSelector = "6fadc72"; // the Chainlink TS sample's typo
  assert.equal(decodeSvrHint(typo, TABLE).refusal, R.NOT_SVR_FORWARD);
  const mism = clone(G0);
  mism.txs[0].callData = "0xa9059cbb" + cd.slice(10);
  assert.equal(decodeSvrHint(mism, TABLE).refusal, R.HINT_SELECTOR_MISMATCH);
  const noSel = clone(G0);
  delete noSel.txs[0].functionSelector;
  assert.ok(decodeSvrHint(noSel, TABLE).ok, "selector taken from callData when the field is not shared");
  const noCd = clone(G0);
  delete noCd.txs[0].callData;
  assert.equal(decodeSvrHint(noCd, TABLE).refusal, R.HINT_CALLDATA_MISSING);
  const chain = clone(G0);
  chain.txs[0].chainId = "0x2105";
  assert.equal(decodeSvrHint(chain, TABLE).refusal, R.HINT_CHAIN_MISMATCH);
  const noState = clone(G0);
  delete noState.stateBlock;
  assert.equal(decodeSvrHint(noState, TABLE).refusal, R.HINT_STATE_BLOCK_MISSING);
  for (const bad of [null, 7, "x", [], {}, { hash: "0x12" }, { hash: G0.hash, txs: [] }, { hash: G0.hash, txs: [null, 3] }]) {
    const r = decodeSvrHint(bad, TABLE);
    assert.equal(r.ok, false);
    assert.ok(REFUSAL_NAMES.has(r.refusal), String(r.refusal));
  }
  const bundle = clone(G0);
  bundle.txs = [FX.nonSvrForward[0].hint.txs[0], G0.txs[0]];
  const b = decodeSvrHint(bundle, TABLE);
  assert.ok(b.ok);
  assert.equal(b.trigger.txIndex, 1);
  assert.equal(b.trigger.txCount, 2);
  const two = clone(G0);
  two.txs = [G0.txs[0], FX.svr[1].hint.txs[0]];
  assert.equal(decodeSvrHint(two, TABLE).refusal, R.HINT_MULTIPLE_SVR_UPDATES, "ambiguous bundle -> no trigger");
});

test("report checks: unsorted observations and out-of-range values refuse", () => {
  const cd = G0.txs[0].callData;
  const r0 = decodeSvrHint(G0, TABLE).trigger;
  const answerWord = BigInt(r0.answer).toString(16).padStart(64, "0");
  const idx = cd.indexOf(answerWord);
  assert.ok(idx > 0);
  const lowered = clone(G0); // set one middle observation below its predecessor
  lowered.txs[0].callData = cd.slice(0, idx) + "1".padStart(64, "0") + cd.slice(idx + 64);
  assert.equal(decodeSvrHint(lowered, TABLE).refusal, R.REPORT_OBSERVATIONS_UNSORTED);
  const huge = clone(G0); // beyond int192
  huge.txs[0].callData = cd.slice(0, idx) + "7f" + "0".repeat(62) + cd.slice(idx + 64);
  assert.equal(decodeSvrHint(huge, TABLE).refusal, R.REPORT_ABI_INVALID);
});

test("property: truncation / byte flips / random hints never throw and always give a trigger or a named refusal", () => {
  const rand = rng(0x5eed);
  const hex = "0123456789abcdef";
  let refused = 0, ok = 0;
  for (let k = 0; k < 600; k++) {
    const g = clone(FX.svr[k % FX.svr.length].hint); // 6 real hints
    const cd = g.txs[0].callData;
    const mode = k % 3;
    if (mode === 0) g.txs[0].callData = cd.slice(0, 10 + 2 * Math.floor(rand() * ((cd.length - 10) / 2)));
    else if (mode === 1) {
      const chars = cd.split("");
      for (let f = 0; f < 1 + Math.floor(rand() * 4); f++) chars[10 + Math.floor(rand() * (cd.length - 10))] = hex[Math.floor(rand() * 16)];
      g.txs[0].callData = chars.join("");
    } else {
      g.stateBlock = rand() < 0.2 ? "0xzz" : g.stateBlock;
      g.hash = rand() < 0.2 ? g.hash.slice(0, 40) : g.hash;
      if (rand() < 0.3) g.txs.push(clone(g.txs[0]));
    }
    const r = decodeSvrHint(g, TABLE, { headBlock: Math.floor(rand() * 3) ? null : Number.parseInt(G0.stateBlock, 16) + 10 });
    if (r.ok) {
      ok++;
      assert.match(r.trigger.answer, /^-?\d+$/);
      assert.ok(TABLE.has(r.trigger.aggregator));
    } else {
      refused++;
      assert.ok(REFUSAL_NAMES.has(r.refusal), `unnamed refusal ${r.refusal}`);
    }
    // cutting only the ABI tail padding (< 32 bytes) leaves the call intact, as Solidity calldata decoding also accepts
    if (mode === 0 && g.txs[0].callData.length < cd.length - 64) assert.equal(r.ok, false, "a truncated call never decodes");
  }
  assert.ok(refused > 300 && ok > 0, `${refused}/${ok}`);
});

test("SSE parser: any chunking, CRLF, multi-line data, comments; oversize events and floods stay bounded", () => {
  const evs = [{ a: 1 }, { b: "x:y" }, { c: [1, 2] }];
  const text = `:ping\r\n${evs.map((e) => `data: ${JSON.stringify(e)}\r\n\r\n`).join("")}data: {"m":\ndata: 1}\n\n`;
  for (const step of [1, 2, 3, 7, text.length]) {
    const got = [];
    const p = createSseParser({ onData: (d) => got.push(JSON.parse(d)) });
    for (let i = 0; i < text.length; i += step) p.push(text.slice(i, i + step));
    assert.deepEqual(got, [...evs, { m: 1 }], `step ${step}`);
    assert.equal(p.stats.comments, 1);
  }
  const got = [];
  const p = createSseParser({ onData: (d) => got.push(d), maxEventBytes: 64 });
  p.push(`data: ${"x".repeat(200)}\n\ndata: ok\n\n`);
  p.push("y".repeat(10_000)); // no newline flood
  p.push("\n\ndata: after\n\n");
  assert.deepEqual(got, ["ok", "after"]);
  assert.equal(p.stats.oversize, 2);
});

test("listener: duplicates and repeats trigger once; out-of-order hints whose window passed are STALE", () => {
  const trig = [], refs = [];
  const L = createSvrListener({ feedTable: TABLE, onTrigger: (t) => trig.push(t), onRefusal: (r) => refs.push(r) });
  const later = clone(FX.svr[0].hint); // newest hint first (block 26589420)
  for (let i = 0; i < 3; i++) L.handleData(JSON.stringify(later));
  const repeat = clone(later);
  repeat.stateBlock = `0x${(Number.parseInt(later.stateBlock, 16) + 1).toString(16)}`;
  L.handleData(JSON.stringify(repeat));
  L.handleData(JSON.stringify(FX.svr[4].hint)); // 6k blocks older: arrives out of order
  L.handleData("{not json");
  L.handleData(JSON.stringify(FX.docExamples.flashbotsEventStream));
  assert.equal(trig.length, 1);
  assert.equal(trig[0].hintHash, later.hash);
  assert.equal(typeof trig[0].receivedAtMs, "number");
  const s = L.stats();
  assert.equal(s.duplicates, 3);
  assert.equal(s.refusals[R.STALE_TARGET_BLOCK_PASSED], 1);
  assert.equal(s.refusals[R.HINT_JSON_INVALID], 1);
  assert.equal(s.hints, 7);
  assert.equal(s.headBlock, Number.parseInt(repeat.stateBlock, 16));
  assert.ok(s.latencyMs.decodeSvr.n === 5 && s.latencyMs.decodeSvr.p99 >= s.latencyMs.decodeSvr.p50);
  assert.deepEqual(refs.map((r) => r.refusal).sort(), [R.HINT_JSON_INVALID, R.STALE_TARGET_BLOCK_PASSED]);
});

test("listener: memory stays bounded (dedup set, latency window)", () => {
  const L = createSvrListener({ feedTable: TABLE, onTrigger: () => {}, dedupMax: 8, latencyWindow: 16 });
  for (let i = 0; i < 50; i++) {
    const h = clone(G0);
    h.hash = `0x${i.toString(16).padStart(64, "0")}`;
    L.handleData(JSON.stringify(h));
  }
  const s = L.stats();
  assert.equal(s.triggers, 50);
  assert.equal(s.dedupSize, 8);
  assert.equal(s.latencyMs.decodeAll.n, 16);
});

test("reconnect: a hint repeated on a new connection never re-triggers; GET-only on the pinned URL", async () => {
  const A = FX.svr[0].hint, B = clone(FX.svr[0].hint);
  B.hash = `0x${"ab".repeat(32)}`;
  const f = fakeFetch([{ chunks: [":ping\n\n", sse(A)] }, "fail", { chunks: [sse(A), sse(B)], stall: true }]);
  const trig = [];
  const L = createSvrListener({ feedTable: TABLE, onTrigger: (t) => trig.push(t.hintHash), fetchImpl: f, sleep: async () => {} });
  const done = L.start();
  await waitFor(() => trig.length === 2);
  assert.ok(L.health().ok);
  L.stop();
  await done;
  assert.deepEqual(trig, [A.hash, B.hash]);
  assert.equal(L.stats().reconnects, 2);
  assert.equal(L.stats().duplicates, 1);
  for (const c of f.calls) {
    assert.equal(c.url, MEVSHARE_STREAM_URL);
    assert.equal(c.init.method, "GET");
    assert.equal(c.init.body, undefined);
    assert.deepEqual(Object.keys(c.init.headers), ["accept"]);
  }
});

test("stall: a silent stream or a hung connect is STREAM_STALE, aborted and retried with backoff", async () => {
  const f = fakeFetch([{ chunks: [":ping\n\n"], stall: true }, "hang", { chunks: [sse(G0)], stall: true }]);
  const sleeps = [];
  const trig = [];
  const L = createSvrListener({
    feedTable: TABLE, onTrigger: (t) => trig.push(t), fetchImpl: f, staleMs: 60, random: () => 1,
    backoffBaseMs: 10, sleep: async (ms) => { sleeps.push(ms); },
  });
  const done = L.start();
  await waitFor(() => f.calls.length >= 2);
  assert.deepEqual(L.health(), { ok: false, refusal: R.STREAM_STALE });
  await waitFor(() => trig.length === 1);
  L.stop();
  await done;
  const s = L.stats();
  assert.ok(s.staleAborts >= 2, `staleAborts ${s.staleAborts}`);
  assert.deepEqual(sleeps.slice(0, 2), [10, 20], "exponential backoff across failed attempts");
});

test("bounded JSONL rotates at the cap", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "svr-jsonl-"));
  const f = path.join(dir, "t.jsonl");
  const append = createBoundedJsonl(f, { maxBytes: 200 });
  for (let i = 0; i < 40; i++) append({ i, pad: "x".repeat(20) });
  assert.ok(fs.statSync(f).size <= 200 && fs.statSync(`${f}.1`).size <= 200);
  assert.deepEqual(fs.readdirSync(dir).sort(), ["t.jsonl", "t.jsonl.1"]);
});

test("shadow: off unless KEEPER_SVR_SHADOW=1 (no fetch); on, it only logs triggers and status", async () => {
  for (const [v, reason] of [[undefined, "SVR_SHADOW_OFF"], ["0", "SVR_SHADOW_OFF"], ["true", "SVR_SHADOW_FLAG_INVALID"]]) {
    const f = fakeFetch([{ chunks: [sse(G0)] }]);
    const env = v === undefined ? {} : { KEEPER_SVR_SHADOW: v };
    assert.deepEqual(runSvrShadow({ env, fetchImpl: f }), { started: false, reason });
    assert.equal(f.calls.length, 0);
  }
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "svr-shadow-"));
  const f = fakeFetch([{ chunks: [sse(G0), sse(G0)], stall: true }]);
  const run = runSvrShadow({ env: { KEEPER_SVR_SHADOW: "1" }, stateDir: dir, fetchImpl: f, statusEveryMs: 10 });
  assert.equal(run.started, true);
  await waitFor(() => fs.existsSync(path.join(run.dir, "status.json")) && run.listener.stats().triggers === 1);
  run.stop();
  await run.done;
  const rows = fs.readFileSync(path.join(run.dir, "triggers.jsonl"), "utf8").trim().split("\n").map((l) => JSON.parse(l));
  assert.equal(rows.length, 1);
  assert.equal(rows[0].answer, FX.svr[0].expected.answer);
  const st = JSON.parse(fs.readFileSync(path.join(run.dir, "status.json"), "utf8"));
  assert.equal(st.mode, "shadow");
  assert.equal(st.liveBroadcastCapable, false);
  assert.equal(st.duplicates, 1);
});

test("no sign/send surface: read-only module with no keys, signer imports, bundle or tx methods", () => {
  assert.equal(LIVE_BROADCAST_CAPABLE, false);
  for (const re of [/sendBundle/i, /sendRawTransaction/i, /PRIVATE_KEY/, /signTransaction|signMessage|signTypedData/,
    /evm_live_signer/, /method:\s*"POST"/, /_ARMED/]) {
    assert.doesNotMatch(MODULE_SRC, re);
  }
  const envReads = [...MODULE_SRC.matchAll(/env\.([A-Z][A-Z0-9_]+)/g)].map((m) => m[1]);
  assert.deepEqual([...new Set(envReads)].sort(), ["KEEPER_STATE_DIR", "KEEPER_SVR_SHADOW"]);
});

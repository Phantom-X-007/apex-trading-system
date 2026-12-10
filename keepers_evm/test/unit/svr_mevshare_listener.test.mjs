// OEV P1 (lane-b): Chainlink SVR hint listener on Flashbots MEV-Share. Offline: fixtures + fake fetch, no network.
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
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
  // R3: the doc's elided callData ("0x80640b.....") is not hex, so the whole frame is malformed before any classification
  assert.deepEqual(decodeSvrHint(withHash, TABLE), { ok: false, refusal: R.HINT_FIELD_INVALID, detail: "txs[0].callData:string" });
  withHash.txs = withHash.txs.map((t) => ({ ...t, callData: `0x6fadcf72${t.callData.slice(10)}` }));
  assert.equal(decodeSvrHint(withHash, TABLE).refusal, R.HINT_FIELD_INVALID, "elided callData is not hex");
  const hexBundle = { ...clone(d.chainlinkBundle), hash: G0.hash };
  hexBundle.txs = hexBundle.txs.map((t) => ({ ...t, callData: "0x80640b00" }));
  assert.equal(decodeSvrHint(hexBundle, TABLE).refusal, R.HINT_SELECTOR_MISMATCH, "hex callData that does not start with 0x6fadcf72");
  hexBundle.txs = hexBundle.txs.map((t) => ({ ...t, callData: "0x6fadcf" }));
  assert.equal(decodeSvrHint(hexBundle, TABLE).refusal, R.HINT_CALLDATA_MISSING, "hex callData shorter than a selector");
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
  typo.txs[0].functionSelector = "6fadc72"; // the Chainlink TS sample's typo: not a 4-byte hex selector (R3: malformed)
  assert.equal(decodeSvrHint(typo, TABLE).refusal, R.HINT_FIELD_INVALID);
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

// ---- Round 2 (Codex REQUEST_CHANGES at 57a60c59): each test below fails on 57a60c59 and passes after the fix ----

/** Loopback HTTP server; tracks responses still open from the server's side. */
async function loopServer(handler) {
  const st = { served: 0, open: 0 };
  const srv = http.createServer((req, res) => {
    st.served++; st.open++;
    res.on("close", () => { st.open--; });
    handler(req, res);
  });
  await new Promise((r) => srv.listen(0, "127.0.0.1", r));
  st.url = `http://127.0.0.1:${srv.address().port}/`;
  st.close = () => new Promise((r) => { srv.closeAllConnections(); srv.close(r); });
  return st;
}
const tick = (ms) => new Promise((r) => setTimeout(r, ms));
const hexBlock = (n) => `0x${n.toString(16)}`;
const G0_BLOCK = Number.parseInt(G0.stateBlock, 16);

test("R2 #1: the SSE GET refuses redirects (native fetch, loopback): the second origin is never contacted", async () => {
  const other = await loopServer((req, res) => { res.writeHead(200, { "content-type": "text/event-stream" }); res.end(sse(G0)); });
  const pinned = await loopServer((req, res) => { res.writeHead(302, { location: other.url }); res.end(); });
  const inits = [];
  const trig = [];
  const L = createSvrListener({
    feedTable: TABLE, onTrigger: (t) => trig.push(t), sleep: () => tick(5),
    fetchImpl: (url, init) => { assert.equal(url, MEVSHARE_STREAM_URL); inits.push(init); return fetch(pinned.url, init); },
  });
  const done = L.start();
  try {
    await waitFor(() => L.stats().reconnects >= 2);
  } finally {
    L.stop();
    await done;
    await pinned.close();
    await other.close();
  }
  assert.equal(other.served, 0, "redirect target contacted");
  assert.equal(trig.length, 0);
  assert.ok(pinned.served >= 2);
  for (const init of inits) assert.equal(init.redirect, "error");
  // an injected fetch that reports a followed redirect (or hands back a 3xx) is refused before the body is read
  for (const resp of [{ ok: true, status: 200, redirected: true }, { ok: false, status: 302 }, { ok: false, status: 0, type: "opaqueredirect" }]) {
    let reads = 0;
    const f = async () => ({ ...resp, body: { getReader: () => ({ read: () => { reads++; return Promise.resolve({ value: new TextEncoder().encode(sse(G0)), done: false }); } }) } });
    const t2 = [];
    const L2 = createSvrListener({ feedTable: TABLE, onTrigger: (t) => t2.push(t), fetchImpl: f, sleep: () => tick(5) });
    const d2 = L2.start();
    await waitFor(() => L2.stats().reconnects >= 1);
    const lastError = L2.stats().lastError;
    L2.stop();
    await d2;
    assert.equal(reads, 0, JSON.stringify(resp));
    assert.equal(t2.length, 0);
    assert.equal(lastError, "REDIRECT_REFUSED");
  }
});

test("R2 #2a: malformed field types are named refusals (never a trigger, never a throw)", () => {
  const evil = () => ({ toString: 1 }); // a JSON object whose own toString is not callable: String(x) throws
  const cases = [
    ["stateBlock", [G0.stateBlock]], ["stateBlock", evil()], ["stateBlock", 26589420], ["stateBlock", true],
    ["tx.chainId", ["0x1"]], ["tx.chainId", evil()], ["tx.chainId", 1],
    ["tx.functionSelector", 0x6fadcf72], ["tx.functionSelector", [SVR_FORWARD_SELECTOR]], ["tx.functionSelector", evil()],
    ["tx.callData", [G0.txs[0].callData]], ["tx.callData", evil()],
    ["tx.to", ["0x2dbbd12bf0f6a23cf4455cc6be874b7a246288ce"]], ["tx.to", evil()], ["tx.hash", 5], ["tx.hash", evil()],
    ["hash", [G0.hash]], ["hash", evil()], ["txs", evil()],
  ];
  for (const [field, v] of cases) {
    const h = clone(G0);
    if (field.startsWith("tx.")) h.txs[0][field.slice(3)] = v; else h[field] = v;
    let r;
    assert.doesNotThrow(() => { r = decodeSvrHint(h, TABLE); }, `${field}=${JSON.stringify(v)}`);
    assert.equal(r.ok, false, `${field}=${JSON.stringify(v)} produced a trigger`);
    assert.ok(REFUSAL_NAMES.has(r.refusal), `${field}: ${r.refusal}`);
  }
  const arr = clone(G0);
  arr.stateBlock = [G0.stateBlock];
  assert.deepEqual(decodeSvrHint(arr, TABLE), { ok: false, refusal: R.HINT_FIELD_INVALID, detail: "stateBlock:array" });
  const num = clone(G0);
  num.txs[0].functionSelector = 0x6fadcf72;
  assert.deepEqual(decodeSvrHint(num, TABLE), { ok: false, refusal: R.HINT_FIELD_INVALID, detail: "txs[0].functionSelector:number" });
  // the listener path (JSON text) never throws either, and keeps the malformed hash out of the refusal record
  const refs = [];
  const L = createSvrListener({ feedTable: TABLE, onTrigger: () => {}, onRefusal: (x) => refs.push(x) });
  const bad = clone(G0);
  bad.stateBlock = evil();
  assert.doesNotThrow(() => L.handleData(JSON.stringify(bad)));
  assert.equal(refs[0].refusal, R.HINT_FIELD_INVALID);
  const badHash = clone(G0);
  badHash.hash = evil();
  assert.doesNotThrow(() => L.handleData(JSON.stringify(badHash)));
  assert.equal(refs[1].hintHash, null);
});

test("R2 #2b: a malformed frame on a live loopback stream neither reconnects nor leaks; stop() closes every response", async () => {
  const bad = clone(G0);
  bad.stateBlock = { toString: 1 };
  const srv = await loopServer((req, res) => { res.writeHead(200, { "content-type": "text/event-stream" }); res.write(sse(bad)); });
  const L = createSvrListener({ feedTable: TABLE, onTrigger: () => {}, sleep: () => tick(5), fetchImpl: (u, init) => fetch(srv.url, init) });
  const done = L.start();
  try {
    await waitFor(() => L.stats().hints >= 1);
    await tick(100);
    assert.equal(L.stats().reconnects, 0, "a malformed frame tore down the connection");
    assert.equal(L.stats().refusals[R.HINT_FIELD_INVALID], 1);
    assert.equal(srv.open, 1);
  } finally {
    L.stop();
    await done;
  }
  await waitFor(() => srv.open === 0);
  assert.equal(srv.served, 1);
  await srv.close();
});

test("R2 #2c: every exit path (read error, HTTP error, stream end, stop) aborts the request and releases the body", async () => {
  const calls = [];
  const plans = ["boom", "http503", "end", "stall"];
  const f = async (url, init) => {
    const rec = { plan: plans[calls.length], init, cancelled: 0, released: 0, bodyCancelled: 0 };
    calls.push(rec);
    if (rec.plan === "http503") return { ok: false, status: 503, body: { cancel: async () => { rec.bodyCancelled++; } } };
    let sent = false;
    const reader = {
      read: () => {
        if (!sent) { sent = true; return Promise.resolve({ value: new TextEncoder().encode(":ping\n\n"), done: false }); }
        if (rec.plan === "boom") return Promise.reject(new Error("ECONNRESET"));
        if (rec.plan === "end") return Promise.resolve({ done: true });
        return new Promise((_, rej) => init.signal.addEventListener("abort", () => rej(new Error("aborted")), { once: true }));
      },
      cancel: async () => { rec.cancelled++; },
      releaseLock: () => { rec.released++; },
    };
    return { ok: true, status: 200, body: { getReader: () => reader } };
  };
  const L = createSvrListener({ feedTable: TABLE, onTrigger: () => {}, fetchImpl: f, sleep: async () => {} });
  const done = L.start();
  await waitFor(() => calls.length === 4 && L.stats().connected);
  L.stop();
  await done;
  for (const rec of calls) {
    assert.equal(rec.init.signal.aborted, true, `${rec.plan}: request not aborted`);
    if (rec.plan === "http503") assert.equal(rec.bodyCancelled, 1, "unread error body not cancelled");
    else assert.deepEqual([rec.cancelled, rec.released], [1, 1], `${rec.plan}: reader not cancelled/released`);
  }
  // a throwing trigger sink is counted and never tears down the stream
  const f2 = fakeFetch([{ chunks: [sse(G0)], stall: true }]);
  const L2 = createSvrListener({ feedTable: TABLE, onTrigger: () => { throw new Error("ENOSPC"); }, fetchImpl: f2, sleep: async () => {} });
  const d2 = L2.start();
  await waitFor(() => L2.stats().sinkErrors === 1);
  assert.equal(L2.stats().reconnects, 0);
  L2.stop();
  await d2;
});

test("R2 #3: only accepted frames move the stale-block cutoff; a rejected frame cannot suppress a valid hint", () => {
  const trig = [];
  const L = createSvrListener({ feedTable: TABLE, onTrigger: (t) => trig.push(t) });
  L.handleData(JSON.stringify({ stateBlock: hexBlock(G0_BLOCK + 4) })); // HINT_HASH_INVALID
  const refusedFar = clone(G0); // well-hashed, but its SVR decode is refused
  refusedFar.hash = `0x${"cd".repeat(32)}`;
  refusedFar.stateBlock = hexBlock(G0_BLOCK + 100);
  refusedFar.txs[0].chainId = "0x2105";
  L.handleData(JSON.stringify(refusedFar));
  const arrBlock = { ...clone(FX.docExamples.flashbotsCurl), stateBlock: [hexBlock(G0_BLOCK + 50)] };
  L.handleData(JSON.stringify(arrBlock));
  assert.equal(L.stats().headBlock, null);
  L.handleData(JSON.stringify(G0));
  assert.equal(trig.length, 1, JSON.stringify(L.stats().refusals));
  assert.equal(L.stats().headBlock, G0_BLOCK);
  assert.deepEqual(L.stats().refusals, { [R.HINT_HASH_INVALID]: 1, [R.HINT_CHAIN_MISMATCH]: 1, [R.HINT_FIELD_INVALID]: 1 });
  // a well-formed non-SVR hint still supplies head information, so a hint whose window passed is still STALE
  L.handleData(JSON.stringify({ ...clone(FX.docExamples.flashbotsCurl), stateBlock: hexBlock(G0_BLOCK + 10) }));
  assert.equal(L.stats().headBlock, G0_BLOCK + 10);
  const late = clone(G0);
  late.hash = `0x${"ef".repeat(32)}`;
  L.handleData(JSON.stringify(late));
  assert.equal(L.stats().refusals[R.STALE_TARGET_BLOCK_PASSED], 1);
});

/** Hex-string index of the report's juelsPerFeeCoin word inside forward(to, transmitSecondary(...)) callData. */
function juelsHexIndex(cdHex) {
  const b = Buffer.from(cdHex.slice(2), "hex");
  const w = (o) => Number(BigInt(`0x${b.toString("hex", o, o + 32)}`));
  const innerAt = 4 + w(4 + 32) + 32; // forward(address,bytes): start of the bytes payload
  const repAt = innerAt + 4 + w(innerAt + 4 + 96) + 32; // transmitSecondary: start of the report payload
  return 2 + 2 * (repAt + 96); // (uint32 ts, bytes32 observers, int192[] obs, int192 juelsPerFeeCoin)
}

test("R2 #4: juelsPerFeeCoin outside int192 is REPORT_ABI_INVALID; in-range values (incl. negative) still decode", () => {
  for (const g of FX.svr) {
    const cd = g.hint.txs[0].callData;
    const at = juelsHexIndex(cd);
    const withJuels = (word) => {
      const h = clone(g.hint);
      h.txs[0].callData = cd.slice(0, at) + word + cd.slice(at + 64);
      return decodeSvrHint(h, TABLE);
    };
    const orig = BigInt.asIntN(256, BigInt(`0x${cd.slice(at, at + 64)}`));
    assert.equal(BigInt.asIntN(192, orig), orig, "recorded juels is a valid int192");
    for (const bad of [(1n << 191n), (1n << 192n) - 1n, (1n << 255n), (1n << 256n) - (1n << 191n) - 1n]) {
      const r = withJuels(bad.toString(16).padStart(64, "0"));
      assert.equal(r.refusal, R.REPORT_ABI_INVALID, `${g.expected.feed} juels 0x${bad.toString(16)}`);
      assert.match(r.detail, /juelsPerFeeCoin outside int192/);
    }
    for (const ok of [(1n << 191n) - 1n, (1n << 256n) - (1n << 191n), (1n << 256n) - 1n, 0n]) { // max, min, -1, 0
      const r = withJuels(ok.toString(16).padStart(64, "0"));
      assert.equal(r.ok, true, `${g.expected.feed} juels 0x${ok.toString(16)}`);
      assert.equal(r.trigger.answer, g.onChain.answer);
    }
  }
});

test("R2 #5: the SSE cap counts UTF-8 bytes (string or Uint8Array chunks); multi-byte characters split across chunks", () => {
  const frame = `data: ${"é".repeat(530_000)}\n\n`; // 530,000 chars, 1,060,000 payload bytes > 1 MiB
  for (const asBytes of [false, true]) {
    const got = [];
    const p = createSseParser({ onData: (d) => got.push(d) });
    const src = asBytes ? new TextEncoder().encode(frame) : frame;
    for (let i = 0; i < src.length; i += 16_000) p.push(src.slice(i, i + 16_000));
    p.push(asBytes ? new TextEncoder().encode("data: ok\n\n") : "data: ok\n\n");
    assert.deepEqual(got, ["ok"], `asBytes=${asBytes}`);
    assert.equal(p.stats.oversize, 1);
  }
  // exactly at the cap passes, one byte over drops; byte-at-a-time delivery splits every 2-byte character
  for (const [text, want] of [["éééé", ["éééé"]], ["ééééx", []]]) {
    const got = [];
    const p = createSseParser({ onData: (d) => got.push(d), maxEventBytes: 9 }); // 8 payload bytes + 1
    for (const byte of new TextEncoder().encode(`data: ${text}\r\n\r\n`)) p.push(Uint8Array.of(byte));
    assert.deepEqual(got, want, text);
  }
  // a pending partial line is capped in bytes too
  const p = createSseParser({ onData: () => {}, maxEventBytes: 64 });
  p.push("é".repeat(40)); // 40 chars, 80 bytes, no newline
  p.push("\n\n");
  assert.equal(p.stats.oversize, 1);
});

test("R2 follow-up: bounded JSONL never writes a row over the cap and never throws ENOENT on the first row", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "svr-jsonl-r2-"));
  const f = path.join(dir, "t.jsonl");
  const append = createBoundedJsonl(f, { maxBytes: 64 });
  const big = { pad: "x".repeat(80) }; // 92 bytes as a line
  assert.equal(append(big), false);
  assert.equal(append({ i: 1 }), true);
  assert.equal(append(big), false);
  for (let i = 0; i < 20; i++) append({ i, pad: "y".repeat(10) });
  assert.ok(fs.statSync(f).size <= 64 && fs.statSync(`${f}.1`).size <= 64);
});

// ---- Round 3 (Codex REQUEST_CHANGES at 3b533234) ----

const NON_SVR_TX = () => clone(FX.docExamples.flashbotsCurl.txs[0]);
const frameAt = (block, patch) => ({ hash: `0x${"ab".repeat(32)}`, logs: null, stateBlock: hexBlock(block), txs: [NON_SVR_TX()], ...patch });
/** Gating state after feeding `frames` (objects are JSON-encoded, strings sent as is) and then the unmodified golden G0. */
function gateAfter(frames) {
  const trig = [];
  const L = createSvrListener({ feedTable: TABLE, onTrigger: (t) => trig.push(t) });
  for (const f of frames) L.handleData(typeof f === "string" ? f : JSON.stringify(f));
  L.handleData(JSON.stringify(G0));
  const s = L.stats();
  return { triggers: trig.length, headBlock: s.headBlock, dedupSize: s.dedupSize, duplicates: s.duplicates, refusals: s.refusals };
}

test("R3 #1 (Codex): malformed transaction envelopes never advance the cutoff; the BTC/USD golden still triggers", () => {
  const far = G0_BLOCK + 4; // >= G0's maxBlock: an advanced cutoff would make G0 STALE_TARGET_BLOCK_PASSED
  const cases = {
    "object-valued txs": frameAt(far, { txs: { 0: NON_SVR_TX() } }),
    "txs containing a number": frameAt(far, { txs: [7] }),
    "non-SVR tx with a numeric hash": frameAt(far, { txs: [{ ...NON_SVR_TX(), hash: 5 }] }),
  };
  for (const [name, frame] of Object.entries(cases)) {
    const g = gateAfter([frame]);
    assert.equal(g.triggers, 1, `${name}: ${JSON.stringify(g.refusals)}`);
    assert.equal(g.headBlock, G0_BLOCK, name);
    assert.equal(g.refusals[R.STALE_TARGET_BLOCK_PASSED], undefined, name);
    assert.equal(g.refusals[R.HINT_FIELD_INVALID], 1, `${name} is a counted refusal, not a silent non-SVR frame`);
  }
  // controls: the same envelope, well formed, is an accepted non-SVR frame that does advance the cutoff
  for (const ok of [frameAt(far, {}), frameAt(far, { txs: null }), frameAt(far, { txs: [] })]) {
    const g = gateAfter([ok]);
    assert.equal(g.triggers, 0);
    assert.equal(g.headBlock, far);
    assert.equal(g.refusals[R.STALE_TARGET_BLOCK_PASSED], 1);
  }
});

test("R3 #1 property: no frame rejected at any stage moves the cutoff, the de-dup set or the duplicate counter", () => {
  const rand = rng(0xc0ffee);
  const pick = (a) => a[Math.floor(rand() * a.length)];
  const evil = () => ({ toString: 1 });
  const badValues = [5, true, [], ["0x1"], {}, evil(), "0xzz", "0x12", "", "x".repeat(80)];
  const txFields = ["to", "hash", "functionSelector", "callData", "chainId"];
  const svrTx = () => clone(G0.txs[0]);
  const mutators = [
    (f) => { f.txs = pick([{}, { 0: NON_SVR_TX() }, "x", 5, true, evil()]); },
    (f) => { f.txs.splice(Math.floor(rand() * (f.txs.length + 1)), 0, pick([0, "tx", null, [], true, [NON_SVR_TX()]])); },
    (f) => { pick(f.txs)[pick(txFields)] = pick(badValues); },
    (f) => { pick(f.txs).chainId = pick(["0x2105", "0x0", "0x89"]); },
    (f) => { f.stateBlock = pick([5, [], {}, evil(), "0xzz", "", `0x${"f".repeat(13)}`]); },
    (f) => { f.hash = pick([5, null, "0x12", `0x${"g".repeat(64)}`, evil()]); },
    (f) => `${JSON.stringify(f).slice(0, 1 + Math.floor(rand() * 40))}`, // truncated JSON
  ];
  let checked = 0;
  for (let k = 0; k < 400; k++) {
    const frames = [];
    for (let n = 1 + Math.floor(rand() * 4); n > 0; n--) {
      const f = frameAt(G0_BLOCK + 4 + Math.floor(rand() * 1000), {});
      if (rand() < 0.5) f.txs.push(rand() < 0.5 ? svrTx() : NON_SVR_TX()); // SVR-shaped and plain bundles alike
      if (rand() < 0.3) f.hash = G0.hash; // a rejected frame carrying the golden's own hash must not pre-empt it
      const out = pick(mutators)(f);
      frames.push(out === undefined ? f : out);
    }
    const g = gateAfter(frames);
    assert.equal(g.triggers, 1, `case ${k}: ${JSON.stringify(frames).slice(0, 400)} ${JSON.stringify(g.refusals)}`);
    assert.equal(g.headBlock, G0_BLOCK, `case ${k}`);
    assert.equal(g.dedupSize, 1);
    assert.equal(g.duplicates, 0);
    checked++;
  }
  assert.equal(checked, 400);
});

/** Ground-truth SSE stream: good events (expected payloads) and oversize events (marker "Z", must vanish whole). */
function genSseStream(rand, cap) {
  let last = "";
  const eol = () => { // a bare CR followed by a line starting with LF would be one CRLF terminator, so never generate that
    const opts = last === "\r" ? ["\r\n", "\r"] : ["\n", "\r\n", "\r"];
    last = opts[Math.floor(rand() * opts.length)];
    return last;
  };
  // "🚀" is four UTF-8 bytes and two UTF-16 units, so string chunking can split it between its surrogates
  const alphabet = ["a", "b", "é", "€", "🚀", ":", " ", "{", "}"];
  const text = (bytes) => { // a string of exactly `bytes` UTF-8 bytes
    let s = "", n = 0;
    while (n < bytes) {
      const c = alphabet[Math.floor(rand() * alphabet.length)];
      const b = Buffer.byteLength(c);
      if (n + b > bytes) { s += "a"; n += 1; } else { s += c; n += b; }
    }
    return s;
  };
  const marked = (bytes) => `Z${text(Math.max(0, bytes - 1))}`;
  let out = "", good = [], oversize = 0;
  for (let e = 0; e < 12; e++) {
    if (rand() < 0.2) out += `:${text(Math.floor(rand() * 10))}${eol()}`; // short comment between events
    if (rand() < 0.15) out += eol(); // stray blank line (no data, no dispatch)
    const kind = Math.floor(rand() * 5);
    if (kind <= 1) { // good: 1-3 data lines, total (payload + 1 per line) <= cap, sometimes exactly cap
      const lines = 1 + Math.floor(rand() * 3);
      let budget = cap - lines;
      const parts = [];
      for (let i = 0; i < lines; i++) {
        const take = i === lines - 1 && rand() < 0.4 ? budget : Math.floor(rand() * (budget + 1));
        parts.push(text(take));
        budget -= take;
      }
      // "data:" without the space is the same field unless the payload itself starts with a space
      for (const p of parts) out += `${rand() < 0.2 && !p.startsWith(" ") ? "data:" : "data: "}${p}${eol()}`;
      out += eol();
      good.push(parts.join("\n"));
    } else { // oversize: (a) one huge line first then more lines, (b) small lines then a huge one, (c) many lines summing over
      const shape = kind - 2;
      const lines = [];
      if (shape === 0) lines.push(marked(cap + 1 + Math.floor(rand() * 3 * cap)), marked(Math.floor(rand() * cap / 4)));
      else if (shape === 1) lines.push(marked(Math.floor(rand() * cap / 4)), marked(cap + 1 + Math.floor(rand() * 3 * cap)));
      else { const per = Math.ceil(cap / 3) + 1; lines.push(marked(per), marked(per), marked(per)); }
      if (rand() < 0.3) out += `:${"Z".repeat(cap + 6 + Math.floor(rand() * cap))}${eol()}`; // an over-long comment drops it too
      for (const p of lines) out += `data: ${p}${eol()}`;
      out += eol();
      oversize++;
    }
  }
  return { text: out, good, oversize };
}

test("R3 #2 (Codex): an oversized event split before its line ends is dropped whole; no remaining line leaks", () => {
  const big = "X".repeat(1_060_000);
  for (const [eolA, eolB] of [["\n", "\n"], ["\r\n", "\r\n"], ["\r", "\r"]]) {
    for (const asBytes of [false, true]) {
      const enc = (s) => (asBytes ? new TextEncoder().encode(s) : s);
      const got = [];
      const p = createSseParser({ onData: (d) => got.push(d) });
      p.push(enc(`data: ${big}`)); // the chunk ends just before the line's terminator
      p.push(enc(`${eolA}data: {"leak":1}${eolB}${eolB}data: next${eolB}${eolB}`));
      assert.deepEqual(got, ["next"], `eol ${JSON.stringify(eolA)} asBytes=${asBytes}`);
      assert.equal(p.stats.oversize, 1);
      // the same bytes in one chunk: identical result
      const one = [];
      const q = createSseParser({ onData: (d) => one.push(d) });
      q.push(enc(`data: ${big}${eolA}data: {"leak":1}${eolB}${eolB}data: next${eolB}${eolB}`));
      assert.deepEqual(one, got);
    }
  }
  // a CR that ends the oversized line arrives alone; the LF of its CRLF comes in the next chunk
  const got = [];
  const p = createSseParser({ onData: (d) => got.push(d), maxEventBytes: 64 });
  p.push(`data: ${"X".repeat(200)}`);
  p.push("\r");
  p.push("\ndata: leak\r\n\r\ndata: next\r\n\r\n");
  assert.deepEqual(got, ["next"]);
});

test("R3 #2 property: any chunking (bytes or strings) emits exactly the good events; no oversize prefix ever leaks", () => {
  const rand = rng(0x55e);
  for (let k = 0; k < 300; k++) {
    const cap = [16, 40, 64, 97][k % 4];
    const { text, good, oversize } = genSseStream(rand, cap);
    const asBytes = k % 2 === 0;
    const src = asBytes ? new TextEncoder().encode(text) : text;
    const cuts = [];
    for (let i = 0; i < src.length;) {
      const step = rand() < 0.3 ? 1 : 1 + Math.floor(rand() * (rand() < 0.5 ? 8 : 3 * cap));
      cuts.push([i, Math.min(src.length, i + step)]);
      i += step;
    }
    const got = [];
    const p = createSseParser({ onData: (d) => got.push(d), maxEventBytes: cap });
    assert.equal(typeof p.bufferedBytes, "function");
    for (const [a, b] of cuts) {
      p.push(src.slice(a, b));
      assert.ok(p.bufferedBytes() <= cap + 5, `case ${k}: ${p.bufferedBytes()} bytes buffered at cap ${cap}`);
    }
    for (const g of got) assert.ok(!g.includes("Z"), `case ${k}: part of an oversize event leaked: ${JSON.stringify(g)}`);
    assert.deepEqual(got, good, `case ${k} (cap ${cap}, ${asBytes ? "bytes" : "string"}, ${cuts.length} chunks)`);
    assert.equal(p.stats.oversize, oversize, `case ${k}`);
    assert.equal(p.stats.events, good.length);
  }
});

test("R4 (Codex): a four-byte character split between its surrogates (string chunks) counts and decodes like the bytes", () => {
  const run = (chunks, cap) => {
    const got = [];
    const p = createSseParser({ onData: (d) => got.push(d), maxEventBytes: cap });
    for (const c of chunks) p.push(c);
    return { got, oversize: p.stats.oversize, events: p.stats.events };
  };
  // cap 5: "🚀" is 4 payload bytes + 1 line byte, exactly at the cap; then a JSON payload with room under the cap
  for (const [text, cap] of [["data: \u{1F680}\n\ndata: next\n\n", 5], ['data: {"s":"\u{1F680}"}\n\ndata: next\n\n', 64]]) {
    const whole = run([text], cap);
    assert.equal(whole.oversize, 0);
    assert.ok(whole.got[0].includes("\u{1F680}"));
    const bytes = new TextEncoder().encode(text);
    for (let i = 1; i < text.length; i++) assert.deepEqual(run([text.slice(0, i), text.slice(i)], cap), whole, `string split ${i}`);
    for (let i = 1; i < bytes.length; i++) assert.deepEqual(run([bytes.slice(0, i), bytes.slice(i)], cap), whole, `byte split ${i}`);
    assert.deepEqual(run(text.split(""), cap), whole); // one UTF-16 unit per chunk: a chunk that is only the high surrogate
  }
  // one byte over the cap still drops, however the surrogates are split
  const over = "data: \u{1F680}\u{1F680}\n\ndata: next\n\n";
  for (let i = 1; i < over.length; i++) {
    assert.deepEqual(run([over.slice(0, i), over.slice(i)], 8), { got: ["next"], oversize: 1, events: 1 }, `split ${i}`);
  }
  // a lone high surrogate that is never completed encodes as U+FFFD, exactly as the unsplit string does (string or byte next)
  const lone = run(["data: a\uD83D", "\nb\n\n"], 64);
  assert.deepEqual(lone, run(["data: a\uD83D\nb\n\n"], 64));
  assert.deepEqual(run(["data: a\uD83D", new TextEncoder().encode("\nb\n\n")], 64), lone);
  // reset() discards a held surrogate
  const got = [];
  const p = createSseParser({ onData: (d) => got.push(d), maxEventBytes: 64 });
  p.push("data: x\uD83D");
  p.reset();
  p.push("\uDE80\n\ndata: ok\n\n");
  assert.deepEqual(got, ["ok"]);
});

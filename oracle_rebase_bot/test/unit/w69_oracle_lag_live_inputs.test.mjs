// W69 (Lane B): the live supplier of oracle-lag evidence inputs (oracle_lag_live_inputs.mjs). Before it the CLI wired
// no evidence source and every ORACLE_LAG_PRESTAGE_PLAN was vetoed ORACLE_EVIDENCE_MISSING. Covers: decoders on real
// mainnet ABI bytes, the >= 2-provider canonical-block attestation, every fail-closed refusal (stale round, provider
// disagreement, fork hash, wrong chain, revert, Hermes stale / wide / newer than the block, decimals mismatch, clock
// skew), one aggregate3 per provider, read-only methods only, and main() --once producing evidence from live inputs.
// Offline: mocked RPC transport + fake WebSocket. No key, no network, nothing signed.
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { buildOracleLagEvidence } from "../../oracle_lag_evidence.mjs";
import * as L from "../../oracle_lag_live_inputs.mjs";
import { createLiveRefPriceStreamAdapter } from "../../oracle_lag_watcher.mjs";
import * as R from "../../oracle_rebase_runner.mjs";
import * as RS from "../../rpc_safety.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const q = (n) => `0x${BigInt(n).toString(16)}`;
const FEED = A(0x1111);
const BLOCK = 100n;
const TS = 1_800_000_000n; // block N time
const NOW_MS = Number((TS + 2n) * 1_000n); // PC clock: 2 s after the block
const HASH = `0x${"ab".repeat(32)}`;
const PRICE_ID = "ff".repeat(32);
const ID = "eth-lag";

// Real mainnet bytes: Chainlink ETH/USD (0x5f4eC3Df9cbd43714FE2740f5E3616155c5b8419) latestRoundData() and decimals(),
// read 2026-12-07 from a public Ethereum RPC.
const REAL_ROUND_HEX = "0x000000000000000000000000000000000000000000000007000000000000916d00000000000000000000000000000000000000000000000000000022dce6c7c0000000000000000000000000000000000000000000000000000000006b16842f000000000000000000000000000000000000000000000000000000006b168447000000000000000000000000000000000000000000000007000000000000916d";
const REAL_DECIMALS_HEX = "0x0000000000000000000000000000000000000000000000000000000000000008";

const roundWords = ({ roundId = 5n, answer = 320_000_000_000n, updatedAt = TS - 30n, answeredInRound = roundId } = {}) =>
  RS.abiEncode(RS.FN_LATEST_ROUND_DATA.outTypes, [roundId, answer, updatedAt, updatedAt, answeredInRound]);

/** Mock read transport for one provider at block N. `feed` overrides the round; `revert` reverts the feed's calls. */
function probe(provider, { chainId = 1, hash = HASH, ts = TS, has = true, down = false, feed = {}, decimals = 8n, revert = false, delayMs = 0, reorged = false } = {}) {
  const calls = [];
  const tags = [];
  return {
    provider,
    calls,
    tags,
    async call(method, params) {
      calls.push(method);
      assert.ok(RS.READ_ONLY_METHODS.has(method), `${method} is read-only`);
      if (delayMs) await new Promise((r) => setTimeout(r, delayMs));
      if (down) throw new RS.RpcTransportError("down", { network: true });
      if (method === "eth_chainId") return q(chainId);
      if (method === "eth_getBlockByNumber") return has && params[0] === q(BLOCK) ? { number: params[0], hash, timestamp: q(ts) } : null;
      assert.equal(method, "eth_call");
      tags.push(params[1]);
      // Gemini #802 follow-up 2: pinned by EIP-1898 to the HASH this provider answered for block N, never the number
      assert.deepEqual([params[0].to, params[1]], [RS.MULTICALL3_ADDRESS, { blockHash: hash, requireCanonical: true }], "pinned to block N's hash");
      assert.ok(calls.includes("eth_getBlockByNumber"), "the header is read before the call it pins");
      if (reorged) throw new RS.RpcAnswerError("header not found", -32000); // block N's hash is no longer canonical here
      const [items] = RS.abiDecode(RS.FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
      return RS.abiEncode(RS.FN_AGGREGATE3.outTypes, [items.map(([target, , data]) => {
        if (target !== FEED.toLowerCase() || revert) return [false, "0x"];
        return data === RS.FN_DECIMALS.selector ? [true, RS.abiEncode(["uint8"], [decimals])] : [true, roundWords(feed)];
      })]);
    },
  };
}

/** Fake Hermes stream: `quotes` = [{ price, conf, publishTimeS }] for ETH, ascending; getFreshPythQuotes semantics. */
const hermes = (quotes = [{ price: 322_000_000_000n, conf: 100_000_000n, publishTimeS: TS - 1n }]) => ({
  protocol: "pyth_hermes",
  getFreshPythQuotes: ({ atOrBeforeS = null } = {}) => {
    const ok = quotes.filter((x) => atOrBeforeS === null || x.publishTimeS <= atOrBeforeS);
    return ok.length ? { ETH: { priceId: `0x${PRICE_ID}`, expo: -8, heldMs: 0n, ...ok[ok.length - 1] } } : {};
  },
});

const FEED_ROW = { opportunityId: ID, asset: "ETH", oracleKind: "chainlink", feedAddress: FEED, decimals: 8, deviationThresholdBp: 50, heartbeatS: 3600 };
const CFG = { enabled: true, chainId: 1, feedsFile: "feeds.json", maxRefAgeMs: 15_000n, maxStaleGraceS: 60n };
const lagPlan = (over = {}) => ({ kind: "ORACLE_LAG_PRESTAGE_PLAN", scanner: "oracle_lag", opportunityId: ID, asset: "ETH", chain: "ethereum", chainId: 1, grossProfitUsdMicro: 80_000_000n, totalCostUsdMicro: 20_000_000n, netProfitUsdMicro: 60_000_000n, ...over });
const scanOf = (over = {}) => ({ scanner: "oracle_lag", chainId: 1, summary: { blockNumber: BLOCK, blockTimestampS: TS }, plans: [lagPlan()], ...over });

async function supply({ probes = [probe("a.example"), probe("b.example")], stream = hermes(), row = {}, scan = scanOf(), nowMs = NOW_MS, cfg = CFG } = {}) {
  const src = L.createLiveOracleLagEvidenceSource({ cfg, probes, refStream: () => stream, now: () => nowMs, readFeeds: () => [{ ...FEED_ROW, ...row }] });
  return { out: await src({ scans: [scan] }), probes, scan };
}

describe("W69 decoders on real ABI layouts", () => {
  it("decodes a real Chainlink ETH/USD latestRoundData() + decimals() and the producer accepts its shape", () => {
    const r = L.decodeLatestRoundData(REAL_ROUND_HEX);
    assert.deepEqual(r, { roundId: 0x7000000000000916dn, answer: 0x22dce6c7c0n, startedAt: 0x6b16842fn, updatedAt: 0x6b168447n, answeredInRound: 0x7000000000000916dn });
    assert.equal(L.decodeFeedDecimals(REAL_DECIMALS_HEX), 8);
    const ev = buildOracleLagEvidence({ chainlink: { ...r, decimals: 8 }, pyth: { price: r.answer * 101n / 100n, conf: 1n, expo: -8, publishTime: r.updatedAt + 3n }, nowS: r.updatedAt + 3n });
    assert.deepEqual([ev.verified, ev.oracleLagDetected, ev.divergenceBps], [true, true, 100n]);
  });

  it("refuses wrong-length or out-of-range return data and malformed block headers", () => {
    assert.throws(() => L.decodeLatestRoundData(REAL_ROUND_HEX.slice(0, -64)), /exactly 5 words/);
    assert.throws(() => L.decodeLatestRoundData(`${REAL_ROUND_HEX}00`), /exactly 5 words/);
    assert.throws(() => L.decodeLatestRoundData(`0x${"ff".repeat(32)}${REAL_ROUND_HEX.slice(66)}`), /uint80 overflow/);
    assert.throws(() => L.decodeFeedDecimals(RS.abiEncode(["uint8"], [19n])), /> 18/);
    assert.throws(() => L.decodeFeedDecimals(`0x${"00".repeat(31)}`), /exactly 1 word/);
    assert.equal(L.decodeLatestRoundData(roundWords({ answer: -5n })).answer, -5n, "int256 sign is kept (the producer refuses it)");
    assert.deepEqual(L.decodeBlockHeader({ number: "0x64", hash: HASH.toUpperCase().replace("0X", "0x"), timestamp: q(TS) }), { number: 100n, hash: HASH, timestampS: TS });
    for (const bad of [null, { number: "0x64", timestamp: q(TS) }, { number: "0x64", hash: "0x12", timestamp: q(TS) }, { number: "0x64", hash: HASH, timestamp: "0x0" }]) {
      assert.throws(() => L.decodeBlockHeader(bad));
    }
  });

  it("the Hermes stream keeps each frame's exact fields and serves the newest quote at or before a block time", () => {
    class Ws {
      static last = null;
      constructor() { this.h = {}; Ws.last = this; }
      addEventListener(t, fn) { this.h[t] = fn; }
      send() {}
      close() {}
    }
    const nowMs = NOW_MS;
    const s = createLiveRefPriceStreamAdapter({ url: "wss://hermes.example.invalid/ws", protocol: "pyth_hermes", priceIdToSymbol: { [PRICE_ID]: "ETH" }, WebSocketImpl: Ws, nowMs: () => nowMs, env: {} });
    const frame = (pub, price) => Ws.last.h.message({ data: JSON.stringify({ type: "price_update", price_feed: { id: PRICE_ID, price: { price, conf: "100000000", expo: -8, publish_time: Number(pub) } } }) });
    frame(TS - 1n, "322000000000");
    frame(TS + 1n, "322500000000");
    const at = s.getFreshPythQuotes({ nowMs, atOrBeforeS: TS });
    assert.deepEqual({ ...at.ETH, heldMs: undefined }, { priceId: `0x${PRICE_ID}`, price: 322_000_000_000n, conf: 100_000_000n, expo: -8, publishTimeS: TS - 1n, heldMs: undefined });
    assert.equal(s.getFreshPythQuotes({ nowMs }).ETH.price, 322_500_000_000n, "no bound: the newest");
    assert.deepEqual(s.getFreshPythQuotes({ nowMs, atOrBeforeS: TS - 2n }), {}, "nothing that old is held");
    s.close();
  });

  it("Gemini #802 P1: a Hermes frame with a missing / null conf or a null / empty / non-number expo is dropped, never defaulted", () => {
    class Ws {
      static last = null;
      constructor() { this.h = {}; Ws.last = this; }
      addEventListener(t, fn) { this.h[t] = fn; }
      send() {}
      close() {}
    }
    const nowMs = NOW_MS;
    const s = createLiveRefPriceStreamAdapter({ url: "wss://hermes.example.invalid/ws", protocol: "pyth_hermes", priceIdToSymbol: { [PRICE_ID]: "ETH" }, WebSocketImpl: Ws, nowMs: () => nowMs, env: {} });
    const send = (price) => Ws.last.h.message({ data: JSON.stringify({ type: "price_update", price_feed: { id: PRICE_ID, price } }) });
    const base = { price: "322000000000", conf: "100000000", expo: -8, publish_time: Number(TS - 1n) };
    const bad = [
      { ...base, conf: undefined }, // missing conf (would have defaulted to 0: no confidence width at all)
      { ...base, conf: null },
      { ...base, conf: 100000000 }, // conf as a JSON number, not Hermes' decimal string
      { ...base, expo: null }, // Number(null) === 0: a 10^8 scale error
      { ...base, expo: "" },
      { ...base, expo: false },
      { ...base, expo: [] },
      { ...base, expo: "-8" },
      { ...base, price: ["322000000000"] }, // String([x]) === x
      { ...base, conf: ["100000000"] },
      { ...base, price: 322000000000 },
    ];
    for (const p of bad) {
      send(p);
      assert.deepEqual(s.getFreshPythQuotes({ nowMs, atOrBeforeS: TS }), {}, `dropped: ${JSON.stringify(p)}`);
    }
    send(base);
    assert.equal(s.getFreshPythQuotes({ nowMs, atOrBeforeS: TS }).ETH.conf, 100_000_000n, "a well-formed frame is still kept");
    s.close();
  });
});

describe("W69 live supplier: evidence from attested live inputs", () => {
  it("one aggregate3 per provider, read-only, stamped with block number / hash / providers; the producer qualifies it", async () => {
    const { out, probes } = await supply();
    const e = out.byOpportunity[ID];
    assert.equal(out.schema, L.LIVE_INPUTS_SCHEMA);
    assert.deepEqual(e.oracle.chainlink, { roundId: 5n, answer: 320_000_000_000n, updatedAt: TS - 30n, answeredInRound: 5n, decimals: 8 });
    assert.deepEqual(e.oracle.pyth, { price: 322_000_000_000n, conf: 100_000_000n, expo: -8, publishTime: TS - 1n });
    assert.equal(e.oracle.nowS, TS);
    assert.deepEqual(e.provenance.chainlink, { source: "onchain_multicall3", chainId: 1, feedAddress: FEED, blockNumber: BLOCK, blockHash: HASH, blockTimestampS: TS, providers: ["a.example", "b.example"] });
    assert.deepEqual([e.provenance.pyth.source, e.provenance.pyth.priceId, e.provenance.pyth.publishTimeS], ["pyth_hermes", `0x${PRICE_ID}`, TS - 1n]);
    for (const p of probes) assert.deepEqual(p.calls.sort(), ["eth_call", "eth_chainId", "eth_getBlockByNumber"], "one round, one multicall");
    const att = R.attachOracleEvidenceToScans({ scans: [scanOf()], evidence: out });
    assert.deepEqual([...att.oracleResults.values()].map((v) => [v.qualified, v.summary.divergenceBps]), [[true, 62n]]);
  });

  it("no oracle-lag plan this cycle: no I/O at all", async () => {
    const { out, probes } = await supply({ scan: scanOf({ plans: [] }) });
    assert.deepEqual(out.byOpportunity, {});
    assert.deepEqual(probes.flatMap((p) => p.calls), []);
  });

  const cases = [
    ["stale round", { probes: [probe("a.example", { feed: { updatedAt: TS - 3_700n } }), probe("b.example", { feed: { updatedAt: TS - 3_700n } })] }, "ONCHAIN_ROUND_STALE"],
    ["round newer than its block", { probes: [probe("a.example", { feed: { updatedAt: TS + 1n } }), probe("b.example", { feed: { updatedAt: TS + 1n } })] }, "ONCHAIN_ROUND_FUTURE"],
    ["provider disagreement on the answer", { probes: [probe("a.example"), probe("b.example", { feed: { answer: 320_000_000_001n } })] }, "ONCHAIN_PROVIDER_DISAGREE"],
    ["provider disagreement on decimals", { probes: [probe("a.example"), probe("b.example", { decimals: 18n })] }, "ONCHAIN_PROVIDER_DISAGREE"],
    ["a fork: another hash for block N", { probes: [probe("a.example"), probe("b.example", { hash: `0x${"cd".repeat(32)}` })] }, "ONCHAIN_BLOCK_NOT_CANONICAL"],
    ["one provider down", { probes: [probe("a.example"), probe("b.example", { down: true })] }, "ONCHAIN_UNATTESTED"],
    ["one provider without block N", { probes: [probe("a.example"), probe("b.example", { has: false })] }, "ONCHAIN_UNATTESTED"],
    ["wrong chain on one provider", { probes: [probe("a.example"), probe("b.example", { chainId: 8453 })] }, "ONCHAIN_UNATTESTED"],
    ["a single provider", { probes: [probe("a.example")] }, "ONCHAIN_UNATTESTED"],
    ["two URLs of one provider are one witness", { probes: L.oracleLagEvidenceProbes(["https://x.provider-one.io/k1", "https://y.provider-one.io/k2"], { clientFactory: () => probe("unused") }) }, "ONCHAIN_UNATTESTED"],
    ["feed reverts", { probes: [probe("a.example", { revert: true }), probe("b.example", { revert: true })] }, "ONCHAIN_READ_REVERTED"],
    ["Hermes too old for the block", { stream: hermes([{ price: 322_000_000_000n, conf: 1n, publishTimeS: TS - 6n }]) }, "HERMES_STALE"],
    ["Hermes confidence too wide", { stream: hermes([{ price: 322_000_000_000n, conf: 900_000_000n, publishTimeS: TS - 1n }]) }, "HERMES_WIDE_CONFIDENCE"],
    ["Hermes only newer than the block", { stream: hermes([{ price: 322_000_000_000n, conf: 1n, publishTimeS: TS + 1n }]) }, "HERMES_NONE_AT_BLOCK"],
    ["no Hermes quote for the asset", { stream: hermes([]) }, "HERMES_MISSING"],
    ["no Hermes stream", { stream: null }, "HERMES_UNAVAILABLE"],
    ["decimals mismatch (feed row says 18, chain says 8)", { row: { decimals: 18 } }, "DECIMALS_MISMATCH"],
    ["block ahead of the PC clock", { nowMs: NOW_MS - 10_000 }, "CLOCK_SKEW"],
    ["head stale against the PC clock", { nowMs: NOW_MS + 60_000 }, "ONCHAIN_HEAD_STALE"],
    ["attested block time differs from the scan's", { probes: [probe("a.example", { ts: TS + 1n }), probe("b.example", { ts: TS + 1n })] }, "SCAN_BLOCK_MISMATCH"],
    ["scan on another chain", { scan: scanOf({ chainId: 8453 }) }, "EVIDENCE_WRONG_CHAIN"],
    ["scan without a block", { scan: scanOf({ summary: {} }) }, "SCAN_BLOCK_UNKNOWN"],
    ["on-chain Pyth feed row", { row: { oracleKind: "pyth" } }, "ORACLE_KIND_UNSUPPORTED"],
    ["feed row for another asset", { row: { asset: "BTC" } }, "FEED_ROW_MISSING"],
    ["fractional heartbeat", { row: { heartbeatS: 3600.5 } }, "FEED_ROW_INVALID"],
  ];
  for (const [label, opts, reason] of cases) {
    it(`fails closed: ${label} -> ${reason}, no oracle input`, async () => {
      const { out } = await supply(opts);
      assert.deepEqual(out.byOpportunity[ID], { refusedReason: reason });
      // the gate vetoes it with that code (an armed session never sees it)
      const scan = scanOf();
      const { planVerdicts } = R.attachOracleEvidenceToScans({ scans: [scan], evidence: out });
      const gate = R.applyOracleRebaseEvidenceGates({ candidates: R.oracleRebaseCandidates([scan]), scans: [scan], evidence: out, planVerdicts });
      assert.deepEqual([gate.accepted, gate.evaluations.map((x) => [x.status, x.reason])], [[], [["VETOED", reason]]]);
    });
  }

  it("Gemini #802 follow-up 2: the aggregate3 is pinned to the block HASH the provider itself answered, after the header read", async () => {
    const { out, probes } = await supply();
    assert.ok(out.byOpportunity[ID].oracle);
    for (const p of probes) {
      assert.deepEqual(p.tags, [{ blockHash: HASH, requireCanonical: true }], "one call, by hash, requireCanonical");
      assert.equal(p.calls.at(-1), "eth_call", "the pinned call is the last request");
    }
    // a provider that reorged block N away between its header answer and the call cannot answer for another block N:
    // it is no witness (2 providers -> unattested; with a third honest one the other two still attest)
    const two = await supply({ probes: [probe("a.example"), probe("b.example", { reorged: true })] });
    assert.deepEqual(two.out.byOpportunity[ID], { refusedReason: "ONCHAIN_UNATTESTED" });
    const three = await supply({ probes: [probe("a.example"), probe("b.example", { reorged: true }), probe("c.example")] });
    assert.deepEqual(three.out.byOpportunity[ID].provenance.chainlink.providers, ["a.example", "c.example"]);
    // a provider on a fork never receives the fork-less number: it is asked for ITS hash, and the fork is still refused
    const fork = await supply({ probes: [probe("a.example"), probe("b.example", { hash: `0x${"cd".repeat(32)}` })] });
    assert.deepEqual(fork.out.byOpportunity[ID], { refusedReason: "ONCHAIN_BLOCK_NOT_CANONICAL" });
  });

  it("a provider that throws everywhere never throws out of the supplier", async () => {
    const boom = { provider: "c.example", call: () => { throw new Error("sync boom"); } };
    const { out } = await supply({ probes: [probe("a.example"), boom] });
    assert.deepEqual(out.byOpportunity[ID], { refusedReason: "ONCHAIN_UNATTESTED" });
  });

  it("liveOracleLagEvidenceFromConfig: nothing to read -> null; offline sample -> null", () => {
    const fetchImpl = () => { throw new Error("no network"); };
    assert.equal(L.liveOracleLagEvidenceFromConfig({ cfg: { ...CFG, rpcUrls: ["https://a.example"] }, sample: true, fetchImpl }), null);
    assert.equal(L.liveOracleLagEvidenceFromConfig({ cfg: { ...CFG, rpcUrls: [] }, fetchImpl }), null);
    assert.equal(L.liveOracleLagEvidenceFromConfig({ cfg: { ...CFG, feedsFile: "", rpcUrls: ["https://a.example"] }, fetchImpl }), null);
    assert.equal(typeof L.liveOracleLagEvidenceFromConfig({ cfg: { ...CFG, rpcUrls: ["https://a.example"] }, fetchImpl, refStream: () => null }), "function");
  });
});

// ---- main() --once: the runner produces the evidence from live inputs (mocked transport, fake Hermes socket) ----
const TRUE_S = TS + 2n;
class FakeWs {
  static all = [];
  constructor() { this.h = {}; FakeWs.all.push(this); setImmediate(() => FakeWs.onCreate?.(this)); }
  addEventListener(type, fn) { this.h[type] = fn; }
  send() {}
  close() { this.closed = true; }
  emit(pub) { this.h.message?.({ data: JSON.stringify({ type: "price_update", price_feed: { id: PRICE_ID, price: { price: "322000000000", conf: "100000000", expo: -8, publish_time: Number(pub) } } }) }); }
}

/** JSON-RPC fetch stub for chain 1 at block N on hosts a / b; `bAnswer` overrides provider b's answer. */
function fetchStub({ bAnswer = null } = {}) {
  const log = [];
  return {
    log,
    fetchImpl: async (url, init) => {
      const host = new URL(url).hostname;
      const body = JSON.parse(init.body);
      log.push(`${host}:${body.method}`);
      let result;
      if (body.method === "eth_chainId") result = "0x1";
      else if (body.method === "eth_getBlockByNumber") result = { number: q(BLOCK), hash: HASH, timestamp: q(TS), baseFeePerGas: "0x3b9aca00" };
      else {
        assert.equal(body.method, "eth_call");
        const [items] = RS.abiDecode(RS.FN_AGGREGATE3.inTypes, `0x${body.params[0].data.slice(10)}`);
        result = RS.abiEncode(RS.FN_AGGREGATE3.outTypes, [items.map(([target, , data]) => {
          const sel = data.slice(0, 10);
          if (target === RS.MULTICALL3_ADDRESS) return [true, RS.abiEncode(["uint256"], [sel === RS.FN_MC_GET_BLOCK_NUMBER.selector ? BLOCK : TS])];
          if (target !== FEED.toLowerCase()) return [false, "0x"];
          if (sel === RS.FN_DECIMALS.selector) return [true, RS.abiEncode(["uint8"], [8n])];
          return [true, roundWords(host.startsWith("b.") && bAnswer !== null ? { answer: bAnswer } : {})];
        })]);
      }
      return { ok: true, status: 200, headers: { get: () => null }, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result }) };
    },
  };
}

async function runOnce({ rpcUrls = "https://a.lag.invalid,https://b.lag.invalid", bAnswer = null } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-live-inputs-"));
  try {
    const feeds = path.join(dir, "feeds.json");
    fs.writeFileSync(feeds, JSON.stringify([{ ...FEED_ROW, pmmOpportunity: { venue: "pmm", maxFillUsd: "100000", gasCostUsd: "2" } }]));
    const stub = fetchStub({ bAnswer });
    FakeWs.all = [];
    FakeWs.onCreate = (ws) => { ws.h.open?.(); ws.emit(TS - 1n); ws.emit(TRUE_S - 1n); }; // snapshot, then a live frame
    const code = await R.main(["--once", "--state-dir", dir], {
      env: {
        ORACLE_REBASE_LIVE_ARMED: "0", ORACLE_LAG_RPC_URLS: rpcUrls, ORACLE_LAG_FEEDS_FILE: feeds,
        ORACLE_LAG_WS_URL: "wss://hermes.example.invalid/ws", ORACLE_LAG_WS_PROTOCOL: "pyth_hermes", ORACLE_LAG_WS_PRICE_IDS_JSON: JSON.stringify({ [`0x${PRICE_ID}`]: "ETH" }),
      },
      loadDotenv: false, now: () => Number(TRUE_S * 1_000n), stdout: { write: () => {} },
      fetchImpl: stub.fetchImpl, WebSocketImpl: FakeWs, onceWitnessTimeoutMs: 500, onceWitnessPollMs: 5,
    });
    return { code, status: JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8")), log: stub.log };
  } finally {
    FakeWs.onCreate = null;
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

describe("W69 main() --once wires the live evidence source", () => {
  it("live inputs from two providers + Hermes -> qualified evidence; the latency gate's oracle check passes on it", async () => {
    const { code, status, log } = await runOnce();
    assert.equal(code, 0);
    assert.equal(status.scanners.oracle_lag.plans, 1);
    const v = status.oracleEvidenceVerdicts[ID];
    assert.deepEqual([v.qualified, v.reason, v.summary.divergenceBps], [true, null, "62"]);
    const lat = status.nextgenPendlePythGate.evaluations.find((e) => e.opportunityId === ID);
    assert.equal(lat.oraclePassed, true, "the plan now carries verified oracle evidence");
    assert.ok(!lat.reasons.includes("ORACLE_EVIDENCE_MISSING"));
    // no executor address is configured in this run: the simulation supplier refuses with its own code, no eth_call sent
    assert.ok(lat.reasons.includes("NO_SIMULATION_EVIDENCE") && lat.reasons.includes("SIM_NO_EXECUTOR"), JSON.stringify(lat.reasons));
    assert.deepEqual(status.simulationEvidence.byOpportunity[ID].refusedReason, "SIM_NO_EXECUTOR");
    assert.equal(status.broadcastsAttempted ?? status.nextgenPendlePythGate.broadcastsAttempted, 0);
    for (const host of ["a.lag.invalid", "b.lag.invalid"]) assert.ok(log.includes(`${host}:eth_getBlockByNumber`), `${host} attested block N`);
    assert.ok(log.every((l) => /:(eth_chainId|eth_getBlockByNumber|eth_call)$/.test(l)), "read-only methods only");
  });

  it("bad live inputs -> no evidence, coded refusal (provider disagreement; a single RPC provider)", async () => {
    const dis = await runOnce({ bAnswer: 321_000_000_000n });
    assert.deepEqual([dis.status.oracleEvidenceVerdicts[ID].qualified, dis.status.oracleEvidenceVerdicts[ID].reason], [false, "ONCHAIN_PROVIDER_DISAGREE"]);
    assert.ok(dis.status.nextgenPendlePythGate.evaluations.find((e) => e.opportunityId === ID).reasons.includes("ORACLE_EVIDENCE_MISSING"));
    const one = await runOnce({ rpcUrls: "https://a.lag.invalid" });
    assert.equal(one.status.oracleEvidenceVerdicts[ID].reason, "ONCHAIN_UNATTESTED");
  });
});

// W69 review round 3 (cross-vendor review of 9c036427, Lane B). Every case marked "9c036427:" failed there.
//   P1  a stale head was admitted under a slow PC clock: (i) the RPC's own Date header vouched for its own stale head in
//       --once, (ii) HEAD_ADVANCED admitted on daemon cycle 2, (iii) scanners sharing one RPC saw a one-block advance
//       mid-tick in --once; makeRpc kept an old Date header when a later answer had none.
//       Round 3 rule: the RPC, its Date header and the PC clock only REFUSE; a head is admitted only on a fresh publish
//       time from an independent publisher (Pyth Hermes) received after the connect snapshot.
//   P1  Hermes frames with a future or stale publish_time leaked into trustedTimes() and replaced the cached quote.
//   P2  --once never opened the Hermes stream, so it had no witness.
// Offline: mock RPC / fake WebSocket / injected clocks only. No key, no network, nothing signed.
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { createLiveRefPriceStreamAdapter } from "../../oracle_lag_watcher.mjs";
import * as R from "../../oracle_rebase_runner.mjs";
import { sqrtPriceX96FromRateWad } from "../../rebase_arb_scanner.mjs";
import * as RS from "../../rpc_safety.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const TRUE_S = 1_800_000_000n;
const TRUE_MS = Number(TRUE_S * 1_000n);
const FEED = A(0x1111), VAULT = A(0x2222), POOL = A(0x3333), MARKET = A(0x4444), PT_ORACLE = A(0x5555);
const SP = sqrtPriceX96FromRateWad(1_184_000_000_000_000_000n);
const PRICE_ID = "ff".repeat(32);
const u256 = (v) => [true, RS.abiEncode(["uint256"], [v])];
const round = (answer, updatedAtS) => [true, RS.abiEncode(RS.FN_LATEST_ROUND_DATA.outTypes, [5n, answer, updatedAtS, updatedAtS, 5n])];
const hermesFrame = (publishTimeS) => JSON.stringify({
  type: "price_update",
  price_feed: { id: PRICE_ID, price: { price: "323200000000", conf: "100000000", expo: -8, publish_time: Number(publishTimeS) } },
});

/** A fake WebSocket; `FakeWs.onCreate(ws)` runs after the adapter attached its listeners (next macrotask). */
class FakeWs {
  static all = [];
  static onCreate = null;
  constructor(url) {
    this.url = url;
    this.h = {};
    this.sent = [];
    this.closed = false;
    FakeWs.all.push(this);
    const hook = FakeWs.onCreate;
    if (hook) setImmediate(() => hook(this));
  }
  addEventListener(type, fn) { this.h[type] = fn; }
  send(m) { this.sent.push(m); }
  close() { this.closed = true; }
  open() { this.h.open?.(); }
  emit(publishTimeS) { this.h.message?.({ data: hermesFrame(publishTimeS) }); }
}

function withTmp(fn) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w69r3-"));
  const file = (name, value) => {
    const p = path.join(dir, name);
    fs.writeFileSync(p, JSON.stringify(value));
    return p;
  };
  return Promise.resolve(fn({ dir, file })).finally(() => fs.rmSync(dir, { recursive: true, force: true }));
}

const fixtures = (file, { edge = true } = {}) => ({
  ORACLE_LAG_FEEDS_FILE: file("feeds.json", [{ opportunityId: "eth-lag", asset: "ETH", oracleKind: "chainlink", feedAddress: FEED, decimals: 8, deviationThresholdBp: 50, heartbeatS: 3600, pmmOpportunity: { venue: "pmm", maxFillUsd: "100000", gasCostUsd: "2" } }]),
  REBASE_ARB_VAULTS_FILE: file("vaults.json", [{ opportunityId: "eth-reb", vaultSymbol: "wstETH", assetSymbol: "WETH", vaultAddress: VAULT, poolAddress: POOL, poolKind: "v3_slot0", token0Decimals: 18, token1Decimals: 18, vaultIsToken0: true, dexPoolLiquidityUsd: "50000000", vaultInstantCapacityUsd: "1000000", maxFlashLoanUsd: "1500000", gasCostUsd: "5" }]),
  PENDLE_ARB_MARKETS_FILE: file("markets.json", [{ opportunityId: "eth-pen", marketSymbol: "PT-X", sySymbol: "SY-X", marketAddress: MARKET, oracleAddress: PT_ORACLE, ytPriceInSy: "0.068", ptAmmLiquidityUsd: "25000000", ytAmmLiquidityUsd: "5000000", maxFlashLoanUsd: "500000", gasCostUsd: "5" }]),
  _edge: edge,
});

/**
 * fetch stub: JSON-RPC for chain 1 (`head()` -> { number, tsS }) with an optional `Date` header (`dateS()` -> BigInt
 * seconds | null), and the Hyperliquid allMids fallback. `edge: false` serves the three no-edge fixtures.
 */
function fetchStub({ head, dateS = () => null, edge = true }) {
  return async (url, init) => {
    if (String(url).includes("hl-info")) return { ok: true, status: 200, headers: { get: () => null }, text: async () => JSON.stringify({ ETH: "3232" }) };
    const body = JSON.parse(init.body);
    const { number, tsS } = head(body);
    let result;
    if (body.method === "eth_chainId") result = "0x1";
    else if (body.method === "eth_getBlockByNumber") result = { number: `0x${number.toString(16)}`, timestamp: `0x${tsS.toString(16)}`, baseFeePerGas: "0x3b9aca00" };
    else {
      const [calls] = RS.abiDecode(RS.FN_AGGREGATE3.inTypes, `0x${body.params[0].data.slice(10)}`);
      result = RS.abiEncode(RS.FN_AGGREGATE3.outTypes, [calls.map(([target, , callData]) => {
        const sel = callData.slice(0, 10);
        if (target === RS.MULTICALL3_ADDRESS) return sel === RS.FN_MC_GET_BLOCK_NUMBER.selector ? u256(number) : sel === RS.FN_MC_GET_BLOCK_TIMESTAMP.selector ? u256(tsS) : [false, "0x"];
        if (target === FEED) return edge ? round(320_000_000_000n, tsS - 100n) : round(323_200_000_000n, tsS - 1n);
        if (target === VAULT) return u256(edge ? 1_186_000_000_000_000_000n : 1_184_000_000_000_000_000n);
        if (target === POOL) return [true, RS.abiEncode(RS.FN_SLOT0.outTypes, [SP, 0n, 0n, 0n, 0n, 0n, true])];
        if (target === MARKET) return u256(tsS + 86_400n * 40n);
        if (target === PT_ORACLE) return u256(edge ? 942_000_000_000_000_000n : 932_000_000_000_000_000n);
        return [false, "0x"];
      })]);
    }
    const d = dateS();
    return {
      ok: true, status: 200,
      headers: { get: (k) => (d !== null && k.toLowerCase() === "date" ? new Date(Number(d) * 1_000).toUTCString() : null) },
      text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result }),
    };
  };
}

const HERMES_ENV = {
  ORACLE_LAG_WS_URL: "wss://hermes.example.invalid/ws",
  ORACLE_LAG_WS_PROTOCOL: "pyth_hermes",
  ORACLE_LAG_WS_PRICE_IDS_JSON: JSON.stringify({ [`0x${PRICE_ID}`]: "ETH" }),
};

/**
 * Hermes scenarios (publish times relative to TRUE time at the moment of the frame):
 *   none      no stream configured
 *   fresh     snapshot on connect (t-2), then a live frame (t-1); one more live frame before daemon cycle 2
 *   replayed  only the snapshot replayed on connect (t-1, fresh-looking), nothing after it
 *   future    snapshot (t-2), then a frame dated t+3600
 */
function hermesScript(kind, trueNowS) {
  return {
    connect: (ws) => {
      ws.open();
      if (kind === "fresh") { ws.emit(trueNowS() - 2n); ws.emit(trueNowS() - 1n); }
      if (kind === "replayed") ws.emit(trueNowS() - 1n);
      if (kind === "future") { ws.emit(trueNowS() - 2n); ws.emit(trueNowS() + 3_600n); }
    },
    between: (ws) => {
      if (kind === "fresh") ws.emit(trueNowS() - 1n);
      if (kind === "future") ws.emit(trueNowS() + 3_600n);
    },
  };
}

/**
 * One main() run. mode "once" | "daemon" (two cycles, true time T-12 then T; the result is cycle 2); `skewS`: PC clock
 * minus true time; `headAgeS`: how old every head is at true now; `date`: "none" | "accurate" | "matching" (the head's
 * own stale time); `hermes`: see hermesScript; `shared`: one RPC for all three scanners with a block advance mid-tick.
 */
async function runMain({ dir, file }, { mode, skewS, headAgeS, date = "none", hermes = "none", edge = true, shared = false, timeoutMs = 150 }) {
  const stateDir = fs.mkdtempSync(path.join(dir, "state-"));
  let tick = 0;
  const trueNowS = () => (mode === "daemon" && tick === 0 ? TRUE_S - 12n : TRUE_S);
  let ethCalls = 0;
  const head = (body) => {
    if (shared && body.method === "eth_call") return { number: ethCalls++ === 0 ? 99n : 100n, tsS: trueNowS() - BigInt(headAgeS) };
    return { number: mode === "daemon" && tick === 0 ? 99n : 100n, tsS: trueNowS() - BigInt(headAgeS) };
  };
  const dateS = () => (date === "accurate" ? trueNowS() : date === "matching" ? trueNowS() - BigInt(headAgeS) : null);
  const fx = fixtures(file, { edge });
  const env = {
    ORACLE_REBASE_LIVE_ARMED: "0",
    ...(shared
      ? { ORACLE_REBASE_RPC_URLS: "https://shared.example.invalid" }
      : { ORACLE_LAG_RPC_URLS: "https://lag.example.invalid", REBASE_ARB_RPC_URLS: "https://reb.example.invalid", PENDLE_ARB_RPC_URLS: "https://pen.example.invalid" }),
    ORACLE_LAG_HL_INFO_URL: "https://hl-info.example.invalid/info",
    ORACLE_LAG_FEEDS_FILE: fx.ORACLE_LAG_FEEDS_FILE,
    REBASE_ARB_VAULTS_FILE: fx.REBASE_ARB_VAULTS_FILE,
    PENDLE_ARB_MARKETS_FILE: fx.PENDLE_ARB_MARKETS_FILE,
    ...(hermes === "none" ? {} : HERMES_ENV),
  };
  const script = hermesScript(hermes, trueNowS);
  FakeWs.all = [];
  FakeWs.onCreate = script.connect;
  const logs = [];
  const cycles = [];
  const readStatus = () => JSON.parse(fs.readFileSync(path.join(stateDir, "keeper_status.json"), "utf8"));
  try {
    const exitCode = await R.main(mode === "once" ? ["--once", "--state-dir", stateDir] : ["--poll-ms", "3000", "--state-dir", stateDir], {
      env,
      loadDotenv: false,
      now: () => Number((trueNowS() + BigInt(skewS)) * 1_000n),
      stdout: { write: (s) => logs.push(String(s).trim()) },
      fetchImpl: fetchStub({ head, dateS, edge }),
      WebSocketImpl: FakeWs,
      onceWitnessTimeoutMs: timeoutMs,
      onceWitnessPollMs: 5,
      ...(mode === "daemon"
        ? {
          maxCycles: 2,
          sleep: async () => {
            await new Promise((r) => setImmediate(r)); // let the stream connect (a macrotask), as the poll wait would
            cycles.push(readStatus().scanners);
            tick = 1;
            for (const ws of FakeWs.all) script.between(ws);
          },
        }
        : {}),
    });
    cycles.push(readStatus().scanners);
    const last = cycles[cycles.length - 1];
    return {
      exitCode,
      logs,
      wsClosed: FakeWs.all.every((ws) => ws.closed),
      sockets: FakeWs.all.length,
      cycles: cycles.map((sc) => Object.fromEntries(Object.entries(sc).map(([k, v]) => [k, [v.status, v.error ?? null, v.plans]]))),
      plans: Object.values(last).reduce((n, v) => n + v.plans, 0),
      anyPlan: cycles.some((sc) => Object.values(sc).some((v) => v.plans > 0)),
    };
  } finally {
    FakeWs.onCreate = null;
  }
}

describe("round 3 P1 + P2: the reviewer's head-age matrix through main()", () => {
  it("skew {0, -60 s} x {--once, daemon cycle 2} x Date {none, accurate, matching} x Hermes {none, fresh, replayed-on-connect, future}: no plan on a 72 s old head anywhere; a healthy 2 s head plans only with a fresh witness", () => withTmp(async (t) => {
    const rows = [];
    for (const skewS of [0, -60]) {
      for (const mode of ["once", "daemon"]) {
        for (const date of ["none", "accurate", "matching"]) {
          for (const hermes of ["none", "fresh", "replayed", "future"]) {
            for (const headAgeS of [72, 2]) {
              const out = await runMain(t, { mode, skewS, headAgeS, date, hermes });
              const cell = `skew ${skewS} ${mode} date=${date} hermes=${hermes} head ${headAgeS}s`;
              rows.push([cell, out.plans, out.exitCode]);
              if (headAgeS === 72) {
                assert.equal(out.anyPlan, false, `${cell}: a 72 s old head must never plan (${JSON.stringify(out.cycles)})`);
              } else {
                const witnessed = hermes === "fresh" && skewS === 0;
                const last = out.cycles[out.cycles.length - 1];
                for (const [name, [status, error, plans]] of Object.entries(last)) {
                  if (witnessed) assert.deepEqual([status, plans], ["OK", 1], `${cell} ${name}`);
                  else {
                    assert.equal(plans, 0, `${cell} ${name}`);
                    assert.equal(error, skewS === -60 ? "HEAD_AHEAD_OF_CLOCK" : "HEAD_LIVENESS_UNPROVEN", `${cell} ${name}`);
                  }
                }
              }
              if (hermes !== "none") assert.equal(out.wsClosed, true, `${cell}: the stream is closed on exit`);
              if (mode === "once") {
                // --once opens Hermes and waits for a witness: none in time -> exit 1 (the existing failure code)
                const expectExit = hermes === "none" || (hermes === "fresh" && skewS === 0) ? 0 : 1;
                assert.equal(out.exitCode, expectExit, `${cell}: exit code`);
                if (hermes !== "none") assert.equal(out.sockets, 1, `${cell}: --once opened the Hermes stream`);
              }
            }
          }
        }
      }
    }
    assert.equal(rows.length, 96);
  }));

  it("9c036427 reviewer leads, exactly: (a) --once + matching Date at -60 s, (b) daemon cycle 2 + no Date at -60 s, (c) shared RPC mid-tick advance: no plan", () => withTmp(async (t) => {
    for (const headAgeS of [72, 90]) {
      const a = await runMain(t, { mode: "once", skewS: -60, headAgeS, date: "matching" });
      assert.deepEqual(Object.values(a.cycles[0]).map((v) => v.slice(0, 2)), Array(3).fill(["ERROR", "HEAD_LIVENESS_UNPROVEN"]), `9c036427: OK, 1 plan each (TRUSTED_TIME), ${headAgeS} s`);
      const b = await runMain(t, { mode: "daemon", skewS: -60, headAgeS });
      assert.deepEqual(Object.values(b.cycles[1]).map((v) => v.slice(0, 2)), Array(3).fill(["ERROR", "HEAD_LIVENESS_UNPROVEN"]), `9c036427: OK, 1 plan each (HEAD_ADVANCED), ${headAgeS} s`);
    }
    for (const hermes of ["none", "fresh", "replayed"]) {
      for (const skewS of [0, -60]) {
        const c = await runMain(t, { mode: "once", skewS, headAgeS: 72, shared: true, hermes });
        assert.equal(c.anyPlan, false, `shared RPC, hermes ${hermes}, skew ${skewS}: ${JSON.stringify(c.cycles)}`);
      }
    }
    // the same shared RPC on a healthy head plans only with a fresh witness
    assert.equal((await runMain(t, { mode: "once", skewS: 0, headAgeS: 2, shared: true, hermes: "fresh" })).plans, 3);
    assert.equal((await runMain(t, { mode: "once", skewS: 0, headAgeS: 2, shared: true })).plans, 0);
  }));

  it("controls: with a fresh witness and a healthy head the three no-edge fixtures emit nothing", () => withTmp(async (t) => {
    for (const mode of ["once", "daemon"]) {
      const out = await runMain(t, { mode, skewS: 0, headAgeS: 2, hermes: "fresh", edge: false });
      assert.deepEqual(out.cycles[out.cycles.length - 1], { oracle_lag: ["OK", null, 0], rebase_arb: ["OK", null, 0], pendle_arb: ["OK", null, 0] }, mode);
    }
  }));

  it("--once: a witness that arrives within the wait is used; none in time -> HEAD_LIVENESS_UNPROVEN, exit 1, the stream closed", () => withTmp(async (t) => {
    const ok = await runMain(t, { mode: "once", skewS: 0, headAgeS: 2, hermes: "fresh" });
    assert.deepEqual([ok.exitCode, ok.plans, ok.wsClosed], [0, 3, true]);
    assert.ok(ok.logs.some((l) => /ws ref stream active \(pyth_hermes\)/.test(l)), "9c036427: --once never opened the stream");
    const none = await runMain(t, { mode: "once", skewS: 0, headAgeS: 2, hermes: "replayed" });
    assert.deepEqual([none.exitCode, none.plans, none.wsClosed], [1, 0, true]);
    assert.ok(none.logs.some((l) => /refused: HEAD_LIVENESS_UNPROVEN/.test(l)));
    assert.deepEqual(Object.values(none.cycles[0]).map((v) => v[1]), Array(3).fill("HEAD_LIVENESS_UNPROVEN"));
  }));

  it("waitForHeadWitness is bounded on the injected timeout and polls the stream's own witness list", async () => {
    let calls = 0;
    const never = { trustedTimes: () => { calls++; return []; } };
    assert.equal(await R.waitForHeadWitness(never, { now: () => TRUE_MS, timeoutMs: 30, pollMs: 5 }), false);
    assert.ok(calls >= 2);
    let n = 0;
    const later = { trustedTimes: () => (++n >= 3 ? [{ timeS: TRUE_S, heldMs: 0n }] : []) };
    assert.equal(await R.waitForHeadWitness(later, { now: () => TRUE_MS, timeoutMs: 5_000, pollMs: 1 }), true);
    assert.deepEqual(R.withoutHeadWitnesses({ active: true, protocol: "pyth_hermes", getFreshMids: () => ({ mids: { ETH: 1 } }), trustedTimes: () => [1], close: () => {} }).trustedTimes(), []);
  });
});

describe("round 3 P1: a Hermes frame outside the publish-time bounds is rejected at parse and is never a witness", () => {
  const open = (nowMs = () => TRUE_MS, opts = {}) => {
    FakeWs.onCreate = null;
    const stream = createLiveRefPriceStreamAdapter({ url: "wss://hermes.example.invalid/ws", protocol: "pyth_hermes", priceIdToSymbol: { [PRICE_ID]: "ETH" }, WebSocketImpl: FakeWs, nowMs, env: {}, ...opts });
    const ws = FakeWs.all[FakeWs.all.length - 1];
    ws.open();
    return { stream, ws };
  };
  const mid = (stream, nowMs = TRUE_MS) => stream.getFreshMids({ nowMs, maxAgeMs: 15_000n }).mids.ETH ?? null;
  const witnesses = (stream, nowMs = TRUE_MS) => stream.trustedTimes({ nowMs, maxAgeMs: 15_000n }).map((w) => w.timeS);

  it("reviewer case +1 h: rejected at parse, counted, the cached ETH quote stays, never in trustedTimes()", () => {
    const { stream, ws } = open();
    ws.emit(TRUE_S - 2n); // snapshot
    ws.emit(TRUE_S - 1n); // live
    ws.emit(TRUE_S + 3_600n);
    assert.equal(mid(stream).publishTimeS, TRUE_S - 1n, "9c036427: the +1 h frame replaced the quote and the ETH mid vanished");
    assert.deepEqual(witnesses(stream), [TRUE_S - 1n], "9c036427: [TRUE_S + 3600] was handed to head liveness");
    assert.deepEqual([stream.stats().rejectedPublishTime, stream.stats().rejectedFrames], [1, 1]);
    for (const ahead of [6n, 60n]) ws.emit(TRUE_S + ahead);
    assert.deepEqual([mid(stream).publishTimeS, stream.stats().rejectedPublishTime], [TRUE_S - 1n, 3]);
    ws.emit(TRUE_S + 5n); // inside PUBLISH_MAX_AHEAD_MS (5 s): accepted
    assert.deepEqual(witnesses(stream), [TRUE_S + 5n]);
    stream.close();
  });

  it("reviewer case replayed 95 s: rejected at parse (getFreshMids already refused it), never a witness, never replaces a quote", () => {
    const { stream, ws } = open();
    ws.emit(TRUE_S - 95n);
    assert.deepEqual([mid(stream), witnesses(stream), stream.stats().rejectedPublishTime], [null, [], 1], "9c036427: trustedTimes() returned [TRUE_S - 95]");
    ws.emit(TRUE_S - 1n);
    ws.emit(TRUE_S - 95n);
    assert.equal(mid(stream).publishTimeS, TRUE_S - 1n);
    // round 4: a REJECTED first frame sets no baseline; the first ACCEPTED frame (T-1) is the connect snapshot, so it is
    // not a witness (6904e642: the 95 s replay set the baseline and T-1 became a witness); only a newer frame is
    assert.deepEqual(witnesses(stream), []);
    ws.emit(TRUE_S);
    assert.deepEqual(witnesses(stream), [TRUE_S]);
    // the staleness bound follows maxPublishAgeMs (the runner passes ORACLE_LAG_MAX_REF_AGE_MS)
    const tight = open(() => TRUE_MS, { maxPublishAgeMs: 5_000n });
    tight.ws.emit(TRUE_S - 7n);
    assert.equal(tight.stream.stats().rejectedPublishTime, 1);
    tight.ws.emit(TRUE_S - 6n);
    assert.equal(tight.stream.stats().rejectedPublishTime, 1, "6 s = 5 s + the 1 s publish_time resolution");
    stream.close();
    tight.stream.close();
  });

  it("the connect snapshot is never a witness; only a strictly newer frame on the same connection is; an older frame never replaces the quote", () => {
    let mono = 0;
    const { stream, ws } = open(() => TRUE_MS, { monoMs: () => mono });
    ws.emit(TRUE_S - 1n);
    assert.deepEqual([mid(stream).publishTimeS, witnesses(stream)], [TRUE_S - 1n, []], "a fresh-looking replay on connect proves nothing");
    ws.emit(TRUE_S - 1n);
    assert.deepEqual(witnesses(stream), [], "equal to the snapshot is not newer");
    ws.emit(TRUE_S);
    assert.deepEqual(witnesses(stream), [TRUE_S]);
    ws.emit(TRUE_S - 3n);
    assert.deepEqual([mid(stream).publishTimeS, stream.stats().rejectedPublishTime], [TRUE_S, 1], "an out-of-order older frame never replaces the quote");
    // received more than maxRefAgeMs ago (MONOTONIC clock, round 4): no longer a witness (and no longer a price)
    mono += 15_000;
    assert.deepEqual(witnesses(stream), [TRUE_S], "held exactly maxRefAgeMs");
    mono += 1;
    assert.deepEqual([witnesses(stream), mid(stream)], [[], null]);
    stream.close();
  });

  it("a superseded socket's late frames are ignored; the new connection's snapshot is excluded again", async () => {
    const stream = createLiveRefPriceStreamAdapter({ url: "wss://hermes.example.invalid/ws", protocol: "pyth_hermes", priceIdToSymbol: { [PRICE_ID]: "ETH" }, WebSocketImpl: FakeWs, nowMs: () => TRUE_MS, env: {}, reconnectDelayMs: 1, maxReconnectDelayMs: 1 });
    const first = FakeWs.all[FakeWs.all.length - 1];
    first.open();
    first.emit(TRUE_S - 3n);
    first.emit(TRUE_S - 2n);
    assert.deepEqual(witnesses(stream), [TRUE_S - 2n]);
    first.h.close();
    await new Promise((r) => setTimeout(r, 20));
    const second = FakeWs.all[FakeWs.all.length - 1];
    assert.notEqual(second, first);
    second.open();
    assert.deepEqual(witnesses(stream), [], "the previous connection's frames are not this connection's witnesses");
    first.emit(TRUE_S);
    assert.deepEqual([mid(stream).publishTimeS, witnesses(stream)], [TRUE_S - 2n, []], "late frame on the dead socket ignored");
    second.emit(TRUE_S - 1n); // the new connection's snapshot
    assert.deepEqual(witnesses(stream), []);
    second.emit(TRUE_S);
    assert.deepEqual(witnesses(stream), [TRUE_S]);
    stream.close();
  });

  it("one bad frame does not stop the scanners: a +1 h frame next to valid ones leaves all three planning on a healthy head", () => withTmp(async ({ dir, file }) => {
    const { stream, ws } = open();
    ws.emit(TRUE_S - 2n);
    ws.emit(TRUE_S - 1n);
    ws.emit(TRUE_S + 3_600n);
    const fx = fixtures(file);
    const cfg = R.buildConfig({ ORACLE_LAG_FEEDS_FILE: fx.ORACLE_LAG_FEEDS_FILE, ORACLE_LAG_HL_INFO_URL: "https://hl-info.example.invalid/info", REBASE_ARB_VAULTS_FILE: fx.REBASE_ARB_VAULTS_FILE, PENDLE_ARB_MARKETS_FILE: fx.PENDLE_ARB_MARKETS_FILE }, { stateDir: path.join(dir, "state") });
    const breaker = RS.createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => TRUE_MS });
    const cycle = async (headTsS, nowMs) => {
      const rpc = RS.makeFailoverRpc(["https://eth.example.invalid"], { expectChainId: 1, retries: 0, fetchImpl: fetchStub({ head: () => ({ number: 100n, tsS: headTsS }), dateS: () => TRUE_S }) });
      const doc = await R.runCycle({
        cfg, now: () => nowMs, cycle: 1, sample: false, breaker, rpcFor: () => rpc, fetchImpl: fetchStub({ head: () => ({ number: 100n, tsS: headTsS }) }),
        lastAlerts: new Map(), rateHistory: new Map(), say: () => {}, refStream: stream, pendleStatePath: path.join(dir, "absent.json"),
      });
      return Object.values(doc.scanners).map((v) => [v.status, v.error ?? null, v.plans]);
    };
    assert.deepEqual(await cycle(TRUE_S - 2n, TRUE_MS), Array(3).fill(["OK", null, 1]), "9c036427: STALE_HEAD in all three for 15 s");
    assert.deepEqual(await cycle(TRUE_S - 72n, TRUE_MS), Array(3).fill(["ERROR", "STALE_HEAD", 0]));
    stream.close();
  }));
});

// ---------------------------------------------------------------------------------------------------------------------
// W69 review round 4: the cross-vendor reviewer's round-3 findings on 6904e642. Every case marked "6904e642:" failed there.
//   P1  a REJECTED first frame on a connection set the snapshot baseline: a +1 h first frame on any feed blocked every
//       witness for the life of the connection; a stale first frame let the real snapshot pass as a witness.
//   P1  hold age / witness heldMs came from the wall clock while head liveness treats heldMs as a monotonic interval:
//       a backward wall-clock step kept a 2-minute-old witness fresh; a -5 ms step dropped every witness and mid.
//   P2  the snapshot baseline was keyed by symbol: two price ids mapped to one symbol made one frozen snapshot a witness.
// ---------------------------------------------------------------------------------------------------------------------
const ID_BTC = "ee".repeat(32);
const ID_ALT = "dd".repeat(32);
const frameFor = (id, publishTimeS, price = "323200000000") => ({
  data: JSON.stringify({ type: "price_update", price_feed: { id, price: { price, conf: "100000000", expo: -8, publish_time: Number(publishTimeS) } } }),
});

describe("round 4 P1: a rejected Hermes frame changes nothing but its counter; the first ACCEPTED frame per feed is the snapshot", () => {
  const open = (ids, { nowMs = () => TRUE_MS, monoMs = () => 0 } = {}) => {
    FakeWs.onCreate = null;
    const stream = createLiveRefPriceStreamAdapter({ url: "wss://hermes.example.invalid/ws", protocol: "pyth_hermes", priceIdToSymbol: ids, WebSocketImpl: FakeWs, nowMs, monoMs, env: {} });
    const ws = FakeWs.all[FakeWs.all.length - 1];
    ws.open();
    return { stream, send: (id, t, px) => ws.h.message(frameFor(id, t, px)) };
  };
  const witnesses = (stream) => stream.trustedTimes({ nowMs: TRUE_MS, maxAgeMs: 15_000n }).map((w) => w.timeS);

  it("reviewer case firstFrameFuturePoison: a +1 h (or 99_999_999_999) first frame on another feed does not poison the baseline", () => {
    for (const future of [TRUE_S + 3_600n, 99_999_999_999n]) {
      const { stream, send } = open({ [PRICE_ID]: "ETH", [ID_BTC]: "BTC" });
      send(PRICE_ID, TRUE_S - 2n); // ETH snapshot
      send(PRICE_ID, TRUE_S - 1n); // ETH live
      send(ID_BTC, future, "9500000000000"); // BTC first frame, ahead of the clock: rejected
      assert.equal(stream.stats().rejectedPublishTime, 1);
      send(PRICE_ID, TRUE_S);
      assert.deepEqual(witnesses(stream), [TRUE_S], `6904e642: [] for the life of the connection (${future})`);
      assert.equal(stream.getFreshMids({ nowMs: TRUE_MS }).mids.BTC, undefined, "the rejected frame is not a price");
      send(ID_BTC, TRUE_S - 1n, "9500000000000"); // BTC's first ACCEPTED frame is its snapshot: baseline T-1, not a witness
      assert.deepEqual(witnesses(stream), [TRUE_S]);
      stream.close();
    }
  });

  it("reviewer case staleFirstWitnesses: a rejected stale (T-95) or ahead first frame on the same feed does not make the snapshot a witness", () => {
    for (const bad of [TRUE_S - 95n, TRUE_S + 3_600n]) {
      const { stream, send } = open({ [PRICE_ID]: "ETH" });
      send(PRICE_ID, bad);
      send(PRICE_ID, TRUE_S - 1n); // the connect snapshot
      assert.deepEqual(witnesses(stream), [], `6904e642: [${TRUE_S - 1n}] (bad first frame ${bad})`);
      send(PRICE_ID, TRUE_S);
      assert.deepEqual(witnesses(stream), [TRUE_S], `6904e642: [] after a +1 h first frame (${bad})`);
      stream.close();
    }
    // malformed and wide-confidence first frames set nothing either
    const { stream, send } = open({ [PRICE_ID]: "ETH" });
    FakeWs.all[FakeWs.all.length - 1].h.message({ data: JSON.stringify({ type: "price_update", price_feed: { id: PRICE_ID, price: { price: "323200000000", conf: "100000000", expo: -8, publish_time: "soon" } } }) });
    FakeWs.all[FakeWs.all.length - 1].h.message({ data: JSON.stringify({ type: "price_update", price_feed: { id: PRICE_ID, price: { price: "323200000000", conf: "99999999999", expo: -8, publish_time: Number(TRUE_S - 3n) } } }) });
    send(PRICE_ID, TRUE_S - 1n);
    assert.deepEqual([witnesses(stream), stream.stats().rejectedFrames], [[], 2]);
    send(PRICE_ID, TRUE_S);
    assert.deepEqual(witnesses(stream), [TRUE_S]);
    stream.close();
  });

  it("through main() --once: a +1 h first frame on BTC next to a live ETH stream still plans on a healthy 2 s head (all three scanners)", () => withTmp(async ({ dir, file }) => {
    const fx = fixtures(file);
    const stateDir = path.join(dir, "state");
    FakeWs.all = [];
    FakeWs.onCreate = (ws) => {
      ws.open();
      ws.h.message(frameFor(PRICE_ID, TRUE_S - 2n));
      ws.h.message(frameFor(PRICE_ID, TRUE_S - 1n));
      ws.h.message(frameFor(ID_BTC, TRUE_S + 3_600n, "9500000000000"));
      ws.h.message(frameFor(PRICE_ID, TRUE_S));
    };
    try {
      const code = await R.main(["--once", "--state-dir", stateDir], {
        env: {
          ORACLE_REBASE_LIVE_ARMED: "0", ORACLE_REBASE_RPC_URLS: "https://eth.example.invalid", ORACLE_LAG_HL_INFO_URL: "https://hl-info.example.invalid/info",
          ORACLE_LAG_FEEDS_FILE: fx.ORACLE_LAG_FEEDS_FILE, REBASE_ARB_VAULTS_FILE: fx.REBASE_ARB_VAULTS_FILE, PENDLE_ARB_MARKETS_FILE: fx.PENDLE_ARB_MARKETS_FILE,
          ...HERMES_ENV, ORACLE_LAG_WS_PRICE_IDS_JSON: JSON.stringify({ [`0x${PRICE_ID}`]: "ETH", [`0x${ID_BTC}`]: "BTC" }),
        },
        loadDotenv: false, now: () => TRUE_MS, stdout: { write: () => {} }, WebSocketImpl: FakeWs, onceWitnessTimeoutMs: 150, onceWitnessPollMs: 5,
        fetchImpl: fetchStub({ head: () => ({ number: 100n, tsS: TRUE_S - 2n }) }),
      });
      const st = JSON.parse(fs.readFileSync(path.join(stateDir, "keeper_status.json"), "utf8"));
      assert.deepEqual([code, Object.values(st.scanners).map((v) => [v.status, v.error ?? null, v.plans])], [0, Array(3).fill(["OK", null, 1])], "6904e642: exit 1, HEAD_LIVENESS_UNPROVEN x3");
    } finally {
      FakeWs.onCreate = null;
    }
  }));
});

describe("round 4 P1: hold age and witness heldMs are measured on the monotonic clock; the wall clock only refuses", () => {
  const open = (clock) => {
    FakeWs.onCreate = null;
    const stream = createLiveRefPriceStreamAdapter({ url: "wss://hermes.example.invalid/ws", protocol: "pyth_hermes", priceIdToSymbol: { [PRICE_ID]: "ETH" }, WebSocketImpl: FakeWs, nowMs: () => clock.wall, monoMs: () => clock.mono, env: {} });
    const ws = FakeWs.all[FakeWs.all.length - 1];
    ws.open();
    return { stream, ws };
  };
  const tt = (stream, clock) => stream.trustedTimes({ nowMs: clock.wall, maxAgeMs: 15_000n });
  const mids = (stream, clock) => stream.getFreshMids({ nowMs: clock.wall, maxAgeMs: 15_000n }).mids;

  it("reviewer case wallClockStepBack10msDrop: a -5 ms wall step keeps the witness and the mid (heldMs 0)", () => {
    const clock = { wall: TRUE_MS, mono: 1_000 };
    const { stream, ws } = open(clock);
    ws.emit(TRUE_S - 2n);
    ws.emit(TRUE_S - 1n);
    clock.wall -= 5;
    assert.deepEqual(tt(stream, clock), [{ timeS: TRUE_S - 1n, heldMs: 0n }], "6904e642: [] after a -5 ms NTP step");
    assert.equal(mids(stream, clock).ETH?.timestampMs, BigInt(clock.wall), "6904e642: the ETH mid vanished");
    // heldMs is the monotonic interval even when the wall clock moved by a different amount
    clock.mono += 3_000;
    clock.wall -= 2_000;
    assert.deepEqual(tt(stream, clock), [{ timeS: TRUE_S - 1n, heldMs: 3_000n }]);
    assert.equal(mids(stream, clock).ETH.timestampMs, BigInt(clock.wall) - 3_000n, "receipt time on the caller's clock: now - monotonic hold age");
    stream.close();
  });

  it("reviewer case wallClockStepBack134sHead: Hermes stalls 120 s (monotonic) while the wall clock steps back; the witness and mid expire and a 134 s head is refused", () => {
    const clock = { wall: TRUE_MS + 1_000, mono: 0 };
    const { stream, ws } = open(clock);
    ws.emit(TRUE_S - 1n); // snapshot
    ws.emit(TRUE_S); // live, then Hermes stalls
    const hl = RS.createHeadLiveness({ monoMs: () => clock.mono });
    const admit = (headTsS) => {
      try {
        return hl.admit({ number: 100n + BigInt(clock.mono), timestampS: headTsS }, { pcNowMs: clock.wall, maxAgeMs: 30_000n, witnesses: tt(stream, clock) }).evidence;
      } catch (e) {
        return e.code;
      }
    };
    assert.equal(admit(TRUE_S - 134n), "STALE_HEAD");
    clock.mono += 120_000; // 120 s of true time, no new frame
    clock.wall = TRUE_MS + 16_000; // the wall clock stepped back: it reads only +15 s since receipt
    assert.deepEqual([tt(stream, clock), mids(stream, clock).ETH ?? null], [[], null], "6904e642: the 2-minute-old witness was still fresh");
    assert.equal(admit(TRUE_S + 120n - 134n), "HEAD_LIVENESS_UNPROVEN", "6904e642: admitted (INDEPENDENT_WITNESS)");
    // control: a healthy head with a frame that is fresh on the monotonic clock is admitted
    ws.emit(TRUE_S + 16n);
    assert.equal(admit(TRUE_S + 14n), "INDEPENDENT_WITNESS");
    stream.close();
  });

  it("through main() daemon: performance.now() +120 s with the wall clock stepped back refuses the 134 s head on every cycle", () => withTmp(async ({ dir, file }) => {
    const fx = fixtures(file);
    const stateDir = path.join(dir, "state");
    let tick = 0;
    const realPerf = performance.now;
    let perfOff = 0;
    performance.now = () => realPerf.call(performance) + perfOff;
    FakeWs.all = [];
    FakeWs.onCreate = (ws) => { ws.open(); ws.emit(TRUE_S - 1n); ws.emit(TRUE_S); };
    const cycles = [];
    const readStatus = () => JSON.parse(fs.readFileSync(path.join(stateDir, "keeper_status.json"), "utf8")).scanners;
    try {
      await R.main(["--poll-ms", "3000", "--state-dir", stateDir], {
        env: {
          ORACLE_REBASE_LIVE_ARMED: "0", ORACLE_REBASE_RPC_URLS: "https://eth.example.invalid", ORACLE_LAG_HL_INFO_URL: "https://hl-info.example.invalid/info",
          ORACLE_LAG_FEEDS_FILE: fx.ORACLE_LAG_FEEDS_FILE, REBASE_ARB_VAULTS_FILE: fx.REBASE_ARB_VAULTS_FILE, PENDLE_ARB_MARKETS_FILE: fx.PENDLE_ARB_MARKETS_FILE, ...HERMES_ENV,
        },
        loadDotenv: false, maxCycles: 2, stdout: { write: () => {} }, WebSocketImpl: FakeWs,
        now: () => (tick === 0 ? TRUE_MS + 1_000 : TRUE_MS + 16_000),
        sleep: async () => {
          await new Promise((r) => setImmediate(r));
          cycles.push(readStatus());
          tick = 1;
          perfOff += 120_000; // the injected monotonic clock advances 120 s; no new Hermes frame
        },
        fetchImpl: fetchStub({ head: () => (tick === 0 ? { number: 90n, tsS: TRUE_S - 134n } : { number: 100n, tsS: TRUE_S + 120n - 134n }) }),
      });
    } finally {
      performance.now = realPerf;
      FakeWs.onCreate = null;
    }
    cycles.push(readStatus());
    assert.equal(cycles.length, 2);
    for (const [i, sc] of cycles.entries()) {
      assert.deepEqual(Object.values(sc).map((v) => v.plans), [0, 0, 0], `cycle ${i + 1}: 6904e642 planned 3 on cycle 2 (${JSON.stringify(sc)})`);
      for (const v of Object.values(sc)) assert.equal(v.status, "ERROR");
    }
  }));
});

describe("round 4 P2: the snapshot baseline is per price-feed id; one symbol per feed at configuration", () => {
  it("reviewer case duplicateSymbolMapping: two frozen snapshots of two ids mapped to one symbol are never a witness", () => {
    FakeWs.onCreate = null;
    const pcSlowMs = TRUE_MS - 60_000;
    const stream = createLiveRefPriceStreamAdapter({ url: "wss://hermes.example.invalid/ws", protocol: "pyth_hermes", priceIdToSymbol: { [PRICE_ID]: "ETH", [ID_ALT]: "ETH" }, WebSocketImpl: FakeWs, nowMs: () => pcSlowMs, monoMs: () => 0, env: {} });
    const ws = FakeWs.all[FakeWs.all.length - 1];
    ws.open();
    ws.h.message(frameFor(PRICE_ID, TRUE_S - 62n));
    ws.h.message(frameFor(ID_ALT, TRUE_S - 61n));
    assert.deepEqual(stream.trustedTimes({ nowMs: pcSlowMs, maxAgeMs: 15_000n }), [], "6904e642: [TRUE_S - 61] admitted a 90 s head at -60 s skew");
    stream.close();
  });

  it("oracleLagConfigFromEnv refuses two ids for one symbol (any case) and two spellings of one id with BAD_CONFIG", () => {
    const env = (ids) => ({ ORACLE_LAG_WS_PROTOCOL: "pyth_hermes", ORACLE_LAG_WS_URL: "wss://hermes.example.invalid/ws", ORACLE_LAG_WS_PRICE_IDS_JSON: JSON.stringify(ids) });
    assert.throws(() => R.buildConfig(env({ [`0x${PRICE_ID}`]: "ETH", [`0x${ID_ALT}`]: "ETH" }), {}), /BAD_CONFIG.*more than one price id to symbol ETH/, "6904e642: accepted");
    assert.throws(() => R.buildConfig(env({ [`0x${PRICE_ID}`]: "ETH", [`0x${ID_ALT}`]: " eth " }), {}), /BAD_CONFIG.*symbol ETH/);
    assert.throws(() => R.buildConfig(env({ [`0x${PRICE_ID}`]: "ETH", [PRICE_ID.toUpperCase()]: "WETH" }), {}), /BAD_CONFIG.*price id 0xffffffff\.\.\. more than once/);
    assert.equal(Object.keys(R.buildConfig(env({ [`0x${PRICE_ID}`]: "ETH", [`0x${ID_ALT}`]: "BTC" }), {}).oracleLag.wsPriceIds).length, 2, "control: distinct ids and symbols");
  });

  it("through main(): a duplicate-symbol mapping refuses to start (exit 2, BAD_CONFIG) before any stream or RPC", () => withTmp(async ({ dir, file }) => {
    const fx = fixtures(file);
    FakeWs.all = [];
    let fetched = 0;
    const logs = [];
    const code = await R.main(["--once", "--state-dir", path.join(dir, "state")], {
      env: {
        ORACLE_REBASE_LIVE_ARMED: "0", ORACLE_REBASE_RPC_URLS: "https://eth.example.invalid", ORACLE_LAG_FEEDS_FILE: fx.ORACLE_LAG_FEEDS_FILE,
        ...HERMES_ENV, ORACLE_LAG_WS_PRICE_IDS_JSON: JSON.stringify({ [`0x${PRICE_ID}`]: "ETH", [`0x${ID_ALT}`]: "ETH" }),
      },
      loadDotenv: false, now: () => TRUE_MS - 60_000, stdout: { write: (s) => logs.push(String(s)) }, WebSocketImpl: FakeWs, onceWitnessTimeoutMs: 50,
      fetchImpl: async (...a) => { fetched++; return fetchStub({ head: () => ({ number: 100n, tsS: TRUE_S - 90n }) })(...a); },
    });
    assert.deepEqual([code, FakeWs.all.length, fetched], [2, 0, 0], "6904e642: exit 0, three plans on a 90 s head");
    assert.ok(logs.some((l) => /refused: BAD_CONFIG/.test(l)), logs.join("\n"));
  }));
});

describe("round 4 follow-ups", () => {
  it("an oversized binary Hermes frame is refused before it is decoded", () => {
    FakeWs.onCreate = null;
    const stream = createLiveRefPriceStreamAdapter({ url: "wss://hermes.example.invalid/ws", protocol: "pyth_hermes", priceIdToSymbol: { [PRICE_ID]: "ETH" }, WebSocketImpl: FakeWs, nowMs: () => TRUE_MS, monoMs: () => 0, env: {} });
    const ws = FakeWs.all[FakeWs.all.length - 1];
    ws.open();
    const big = Buffer.alloc(524_289, 0x20);
    let decoded = 0;
    big.toString = function toString(...a) { decoded++; return Buffer.prototype.toString.apply(this, a); };
    ws.h.message({ data: big });
    assert.deepEqual([decoded, stream.stats().rejectedFrames], [0, 1], "6904e642: the 512 KiB+ buffer was decoded first");
    const ok = Buffer.from(frameFor(PRICE_ID, TRUE_S - 1n).data);
    ws.h.message({ data: ok });
    assert.equal(stream.getFreshMids({ nowMs: TRUE_MS }).mids.ETH.publishTimeS, TRUE_S - 1n, "control: a normal binary frame is decoded");
    stream.close();
  });

  it("head liveness: an anchor older than the 10 min window is evicted on the read that brings the next block, not one read later", () => {
    let m = 1_000;
    const hl = RS.createHeadLiveness({ monoMs: () => m });
    const admit = (number, timestampS, pcNowMs) => {
      try {
        return hl.admit({ number, timestampS }, { pcNowMs, maxAgeMs: 30_000n, witnesses: [{ timeS: timestampS + 1n, heldMs: 0n }] }).evidence;
      } catch (e) {
        return e.code;
      }
    };
    assert.equal(admit(100n, TRUE_S - 2n, TRUE_MS), "INDEPENDENT_WITNESS");
    m += 935_000; // 15 min idle; the monotonic clock ran 35 s fast against true time (+900 s)
    assert.equal(admit(175n, TRUE_S + 898n, TRUE_MS + 900_000), "INDEPENDENT_WITNESS", "6904e642: STALE_HEAD on this read, admitted only on the next");
    // inside the window the anchor still refuses a head that fell behind it
    m += 40_000;
    assert.equal(admit(176n, TRUE_S + 899n, TRUE_MS + 900_000), "STALE_HEAD", "the PC clock alone would admit it");
  });
});

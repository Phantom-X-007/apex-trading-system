// #847 round 3 (Codex REQUEST_CHANGES at e4c747b5), lane-b. Offline only: the shared answer rule at the callers of
// evm_hidden_edges_bot that Codex replayed. Every third provider below sits behind the production transport (real
// makeRpc / makeFailoverRpc over a fixture fetch); the two honest providers answer from the existing fixtures.
//   finding 1: the Morpho pre-liquidation watcher's pinned state read refuses a third provider's HTTP 503 JSON-RPC error
//              (it used the shared reader's lenient mode, which no longer exists);
//   finding 3: the Morpho Blue liquidation scanner's log quorum (CreateMarket discovery and the Borrow-log index): a range
//              limit never vetoes two confirmed, agreeing log lists.
// (The model test of the shared functions and the Aave v3 replays: keepers_evm/test/unit/w69_one_answer_rule_r3.test.mjs.)
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, it } from "node:test";

import * as W from "../../morpho_preliq_watcher.mjs";
import * as B from "../../morpho_blue_liq_scanner.mjs";
import { makeFailoverRpc } from "../../rpc_and_safety.mjs";
import { armedScanFixture } from "./armed_morpho_fixture.mjs";
import { CID, HOSTS, NOW_MS, cfgFor, cleanupTmp, node } from "./morpho_blue_multi_market_fixture.mjs";

const show = (v) => JSON.stringify(v, (_k, x) => (typeof x === "bigint" ? String(x) : x));
const DIAG = { code: -32010, message: "fixture provider diagnostic" };
const json = (status, body) => new Response(typeof body === "string" ? body : JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const MC3_HEADER_ONLY = 4; // a pinned batch of Multicall3's 4 header views alone is a pin confirmation
/** calls in an aggregate3 eth_call: the array length word of its first argument (enough to tell a pin confirmation). */
const callsIn = (params) => {
  const data = String(params?.[0]?.data ?? "");
  return data.length >= 138 ? Number(BigInt(`0x${data.slice(74, 138)}`)) : -1;
};
/**
 * A fetch over `answer(method, params)` (an honest node's call), with `mode` (mutable) making it misbehave:
 *   down / state503 / pinRefused / refuseConfirm / range35 / tooLarge, as in the keepers_evm r3 test.
 */
function httpProvider(answer, mode) {
  return async (_url, init) => {
    if (mode.down) throw new TypeError("fetch failed");
    const { id, method, params } = JSON.parse(init.body);
    mode.asked = [...(mode.asked ?? []), method];
    const err = (status, error) => json(status, { jsonrpc: "2.0", id, error });
    if (method === "eth_getLogs" && mode.range35) return err(400, { code: 35, message: "ranges over 100 blocks are not supported on free plan" });
    if (method === "eth_getLogs" && mode.tooLarge) return json(200, `{"jsonrpc":"2.0","id":${id},"result":[{"data":"0x${"00".repeat(mode.tooLarge)}"}]}`);
    if (method === "eth_call" && typeof params?.[1] === "object") {
      const headerOnly = callsIn(params) === MC3_HEADER_ONLY;
      if (mode.pinRefused || (headerOnly && mode.refuseConfirm)) return err(200, { code: -32000, message: "header not found" });
      if (!headerOnly && mode.state503) return err(503, DIAG);
    }
    try {
      return json(200, { jsonrpc: "2.0", id, result: await answer(method, params) });
    } catch (e) {
      return err(200, { code: -32000, message: String(e?.message ?? e) });
    }
  };
}

after(cleanupTmp);
const tmp = [];
after(() => tmp.forEach((d) => fs.rmSync(d, { recursive: true, force: true })));

describe("#847 r3 finding 1: Morpho pre-liquidation watcher — a third provider's HTTP 503 JSON-RPC error on the pinned state read refuses", () => {
  async function scanWithThird(setMode) {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-r3-preliq-"));
    tmp.push(dir);
    const fx = armedScanFixture(dir);
    const cfg = W.morphoConfigFromEnv(fx.env);
    const base = fx.rpcFor("morpho", cfg);
    const mode = {};
    setMode(mode);
    const honest = base.providers[0];
    const third = makeFailoverRpc(["https://m3.live.invalid"], { expectChainId: 1, retries: 0, fetchImpl: httpProvider((m, p) => honest.call(m, p), mode) }).providers[0];
    const rpc = { call: (m, p) => base.call(m, p), providers: [...base.providers, third] };
    const r = await W.scanMorpho({ cfg, rpc, nowMs: 1_800_000_000_000, quorum: true, cycle: 1, morphoState: W.createMorphoScanState() });
    return { ...r, thirdAsked: mode.asked ?? [] };
  }
  it("baseline: three honest providers -> OK", async () => {
    const r = await scanWithThird(() => {});
    assert.equal(r.status, "OK", show(r.summary));
    assert.ok(r.thirdAsked.filter((m) => m === "eth_call").length >= 2, "the third provider answered the pinned state reads too");
  });
  it("Codex fixture: two matching pinned batches + a third HTTP 503 {code:-32010} -> ERROR SCAN_STATE_MISMATCH, no plan (was OK at e4c747b5)", async () => {
    const r = await scanWithThird((m) => { m.state503 = true; });
    assert.equal(r.status, "ERROR");
    assert.equal(r.error, "SCAN_STATE_MISMATCH");
    assert.deepEqual(r.plans, []);
  });
  it("control: the third provider down at the network -> absent: OK", async () => {
    const r = await scanWithThird((m) => { m.down = true; });
    assert.equal(r.status, "OK", show(r.summary));
  });
  it("control: the third provider genuinely refuses the pin hash -> absent: OK", async () => {
    const r = await scanWithThird((m) => { m.pinRefused = true; });
    assert.equal(r.status, "OK", show(r.summary));
  });
});

describe("#847 r3 finding 3: Morpho Blue liquidation scanner — a range limit never vetoes two confirmed, agreeing log lists (production transport)", () => {
  const CAP = 2 * 1024 * 1024;
  /** Two cycles over three fixture providers on the real transport (byte-capped, as the keepers' clients are). */
  async function twoCyclesWithThird(setMode) {
    const nodes = [node(), node(), node()];
    const mode = {};
    setMode(mode);
    const modes = [{}, {}, mode];
    const fetchImpl = async (url, init) => {
      const i = HOSTS.findIndex((h) => new URL(h).host === new URL(url).host);
      return httpProvider((m, p) => nodes[i].call(m, p), modes[i])(url, init);
    };
    const rpc = makeFailoverRpc(HOSTS, { expectChainId: CID, retries: 0, fetchImpl, maxResponseBytes: CAP });
    const cfg = cfgFor();
    const morphoState = {};
    const first = await B.scanMorphoBlueLiq({ cfg, rpc, nowMs: NOW_MS, cycle: 1, morphoState });
    const second = await B.scanMorphoBlueLiq({ cfg, rpc, nowMs: NOW_MS, cycle: 2, morphoState });
    return { first, second };
  }
  const indexStatuses = (scan) => Object.values(scan.summary.index ?? {}).map((r) => r.status);
  it("baseline: three honest providers -> markets discovered, every market indexed OK, candidates", async () => {
    const { first, second } = await twoCyclesWithThird(() => {});
    assert.equal(first.summary.discovery.status, "OK", first.summary.discovery.error);
    assert.ok(indexStatuses(second).length > 0 && indexStatuses(second).every((s) => s === "OK"), show(second.summary.index));
    assert.ok(second.candidates.length > 0);
  });
  it("3a: the third provider always answers HTTP 400 code 35 -> discovery and every index advance on the two agreeing providers (was DISCOVERY_BEHIND)", async () => {
    const { first, second } = await twoCyclesWithThird((m) => { m.range35 = true; });
    assert.equal(first.summary.discovery.status, "OK", first.summary.discovery.error);
    assert.equal(first.summary.discovery.cursor, first.summary.pinnedBlock);
    assert.ok(indexStatuses(second).length > 0 && indexStatuses(second).every((s) => s === "OK"), show(second.summary.index));
    assert.ok(second.candidates.length > 0);
  });
  it("3b: the third provider exceeds the response cap AND fails its pin confirmation -> absent; discovery and every index advance (was RANGE_LIMIT_AT_FLOOR)", async () => {
    const { first, second } = await twoCyclesWithThird((m) => { m.tooLarge = CAP; m.refuseConfirm = true; });
    assert.equal(first.summary.discovery.status, "OK", first.summary.discovery.error);
    assert.ok(indexStatuses(second).length > 0 && indexStatuses(second).every((s) => s === "OK"), show(second.summary.index));
    assert.ok(second.candidates.length > 0);
  });
  it("control: the third provider down at the network -> discovery and every index advance", async () => {
    const { first, second } = await twoCyclesWithThird((m) => { m.down = true; });
    assert.equal(first.summary.discovery.status, "OK", first.summary.discovery.error);
    assert.ok(indexStatuses(second).every((s) => s === "OK"), show(second.summary.index));
  });
  it("a confirmed third provider's HTTP 503 JSON-RPC error on the CreateMarket read still holds discovery (an answer is never outvoted)", async () => {
    const nodes = [node(), node(), node()];
    const fetchImpl = async (url, init) => {
      const i = HOSTS.findIndex((h) => new URL(h).host === new URL(url).host);
      const req = JSON.parse(init.body);
      if (i === 2 && req.method === "eth_getLogs") return json(503, { jsonrpc: "2.0", id: req.id, error: DIAG });
      return httpProvider((m, p) => nodes[i].call(m, p), {})(url, init);
    };
    const rpc = makeFailoverRpc(HOSTS, { expectChainId: CID, retries: 0, fetchImpl });
    const first = await B.scanMorphoBlueLiq({ cfg: cfgFor(), rpc, nowMs: NOW_MS, cycle: 1, morphoState: {} });
    assert.equal(first.summary.discovery.status, "DISCOVERY_BEHIND");
    assert.equal(first.summary.discovery.cursor ?? null, null, "the cursor did not move");
  });
});
